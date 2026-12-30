"""Delivery worker: polls the durable outbox, claims under a lease, sends, retries.

The worker never runs inside a request handler. It claims one due delivery at a
time under the store lock, releases the lock, performs the HTTP send to the
guest simulator, then re-opens the state and applies a state-aware update (an
ACK that arrived mid-send must never be overwritten).
"""
from __future__ import annotations

import asyncio
import copy
import logging
import os
import random
from datetime import datetime, timedelta
from typing import Any, Callable

import httpx

from .service import parse_iso, to_iso, utcnow

log = logging.getLogger("pentice.worker")


def compute_backoff(attempt: int, cfg, rng: Callable[[float, float], float] = random.uniform) -> float:
    """Capped exponential backoff in seconds with additive jitter. ``attempt`` is >= 1."""
    base = (cfg.base_backoff_ms / 1000.0) * (2 ** max(attempt - 1, 0))
    capped = min(base, cfg.max_backoff_ms / 1000.0)
    return capped + rng(0.0, cfg.jitter_ms / 1000.0)


async def claim_one_due(store, worker_id: str, cfg, now: datetime | None = None) -> dict | None:
    """Persist a claim (IN_FLIGHT + lease + attempts+1) on the earliest due delivery."""
    now = now or utcnow()

    def mutate(state: dict) -> dict | None:
        due: list[tuple[datetime, dict]] = []
        for booking in state["bookings"].values():
            delivery = booking["delivery"]
            if delivery["status"] == "DELIVERED":
                continue
            lease_until = delivery["leaseUntil"]
            if lease_until is not None and parse_iso(lease_until) > now:
                continue  # another claim is live (or a crashed worker's lease has not expired)
            next_attempt = parse_iso(delivery["nextAttemptAt"])
            if next_attempt > now:
                continue
            due.append((next_attempt, booking))
        if not due:
            return None
        _, booking = min(due, key=lambda item: item[0])
        delivery = booking["delivery"]
        delivery["status"] = "IN_FLIGHT"
        delivery["attempts"] += 1
        delivery["leaseUntil"] = to_iso(now + timedelta(milliseconds=cfg.lease_ms))
        delivery["leaseOwner"] = worker_id
        return {
            "reservationId": booking["reservationId"],
            "confirmationCode": booking["confirmationCode"],
            "delivery": copy.deepcopy(delivery),
        }

    claimed = await store.mutate(mutate)
    if claimed is not None:
        delivery = claimed["delivery"]
        log.info(
            "delivery_claimed reservationId=%s confirmationCode=%s deliveryId=%s messageId=%s attempt=%s",
            claimed["reservationId"],
            claimed["confirmationCode"],
            delivery["deliveryId"],
            delivery["messageId"],
            delivery["attempts"],
        )
    return claimed


async def deliver_once(
    store,
    client: httpx.AsyncClient,
    cfg,
    claimed: dict,
    now_fn: Callable[[], datetime] = utcnow,
) -> str:
    """Send one claimed delivery, then apply a state-aware post-send update.

    Returns the outcome label: awaiting_ack | retry_scheduled | already_delivered | booking_missing.
    """
    delivery = claimed["delivery"]
    claimed_attempt = delivery["attempts"]  # fence: the attempt this send belongs to
    message = {
        "messageId": delivery["messageId"],
        "deliveryId": delivery["deliveryId"],
        "confirmationCode": claimed["confirmationCode"],
        "reservationId": claimed["reservationId"],
        "attempt": delivery["attempts"],
        "ackSecret": delivery.get("ackSecret"),
    }
    ok = False
    last_error: str | None = None
    try:
        response = await client.post(
            cfg.guest_url.rstrip("/") + "/messages",
            json=message,
            timeout=cfg.send_timeout_s,
        )
        ok = 200 <= response.status_code < 300
        if not ok:
            last_error = f"guest returned HTTP {response.status_code}"
    except httpx.HTTPError as exc:
        last_error = f"{type(exc).__name__}: {exc}"

    now = now_fn()
    threshold = getattr(cfg, "attention_after_attempts", 0)
    limit = getattr(cfg, "attempt_log_limit", 25)
    crossed_attention = False

    def append_attempt(record: dict, outcome: str, error: str | None) -> None:
        log_entries = record.setdefault("attemptLog", [])
        log_entries.append(
            {"attempt": claimed_attempt, "outcome": outcome, "at": to_iso(now), "error": error}
        )
        if limit > 0 and len(log_entries) > limit:
            del log_entries[:-limit]

    def mutate(state: dict) -> str:
        nonlocal crossed_attention
        booking = state["bookings"].get(claimed["reservationId"])
        if booking is None:
            return "booking_missing"
        record = booking["delivery"]
        if record["status"] == "DELIVERED":
            return "already_delivered"  # ACK won the race; never overwrite it
        if record["attempts"] != claimed_attempt:
            # A newer claim owns this delivery (our send outlived its lease):
            # leave its lease and state alone.
            return "stale_attempt"
        record["status"] = "PENDING"
        record["leaseUntil"] = None
        record["leaseOwner"] = None
        if ok:
            # Guest stored it; only its explicit ACK ends retries. Until then, retry.
            record["lastError"] = None
            record["nextAttemptAt"] = to_iso(now + timedelta(milliseconds=cfg.ack_timeout_ms))
            append_attempt(record, "awaiting_ack", None)
            return "awaiting_ack"
        record["lastError"] = last_error
        record["nextAttemptAt"] = to_iso(
            now + timedelta(seconds=compute_backoff(record["attempts"], cfg))
        )
        append_attempt(record, "retry_scheduled", last_error)
        if threshold > 0 and record["attempts"] == threshold:
            crossed_attention = True
        return "retry_scheduled"

    outcome = await store.mutate(mutate)
    log.info(
        "delivery_attempt reservationId=%s messageId=%s attempt=%s outcome=%s error=%s",
        claimed["reservationId"],
        delivery["messageId"],
        delivery["attempts"],
        outcome,
        last_error or "-",
    )
    if crossed_attention:
        log.error(
            "delivery_needs_attention reservationId=%s attempts=%s lastError=%s",
            claimed["reservationId"],
            claimed_attempt,
            last_error or "-",
        )
    return outcome


async def _wait(stop_event: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


async def delivery_loop(
    store,
    client: httpx.AsyncClient,
    cfg,
    stop_event: asyncio.Event,
    status: dict | None = None,
    worker_id: str | None = None,
) -> None:
    worker_id = worker_id or f"worker-{os.getpid()}-{os.urandom(4).hex()}"
    semaphore = asyncio.Semaphore(max(1, cfg.max_concurrent_sends))
    in_flight: set[asyncio.Task] = set()
    log.info(
        "worker_started worker=%s guest_url=%s max_concurrent_sends=%s",
        worker_id,
        cfg.guest_url,
        cfg.max_concurrent_sends,
    )
    if status is not None:
        status["workerId"] = worker_id

    async def send(claimed: dict) -> None:
        try:
            outcome = await deliver_once(store, client, cfg, claimed)
            if status is not None and outcome == "retry_scheduled":
                status["transportFailures"] = int(status.get("transportFailures", 0)) + 1
        finally:
            semaphore.release()

    def send_done(task: asyncio.Task) -> None:
        in_flight.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("send_task_failed worker=%s error=%r", worker_id, task.exception())

    while not stop_event.is_set():
        if status is not None:
            status["lastTickAt"] = to_iso(utcnow())
            status["ticks"] = int(status.get("ticks", 0)) + 1
        try:
            if semaphore.locked():
                # Every send slot is busy: wait for one to free up instead of claiming more.
                await _wait(stop_event, cfg.poll_ms / 1000.0)
                continue
            claimed = await claim_one_due(store, worker_id, cfg)
            if claimed is None:
                await _wait(stop_event, cfg.poll_ms / 1000.0)
                continue
            await semaphore.acquire()
            task = asyncio.create_task(send(claimed))
            in_flight.add(task)
            task.add_done_callback(send_done)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("worker_iteration_failed")
            await _wait(stop_event, max(cfg.poll_ms, 250) / 1000.0)

    if in_flight:  # drain sends that are still in flight on shutdown
        await asyncio.gather(*list(in_flight), return_exceptions=True)
    log.info("worker_stopped worker=%s", worker_id)
