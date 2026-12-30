"""Booking business rules: creation, idempotency, ACK transition, summaries.

Every function here takes the store's candidate state dict and mutates it in
place. They are synchronous on purpose: they run inside JsonFileStore.mutate()
under the store lock, and must never await network I/O.
"""
from __future__ import annotations

import copy
import hmac
import math
import secrets
from datetime import datetime, timezone
from typing import Callable
from uuid import uuid4

from .codes import generate_unique_code
from .errors import Conflict, NotFound, Unauthorized
from .store import StoreCorruptError


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def now_iso() -> str:
    return to_iso(utcnow())


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def ensure_state_shape(state: dict) -> None:
    """Validator passed to JsonFileStore.load for the API store."""
    if not isinstance(state.get("bookings"), dict) or not isinstance(state.get("codes"), dict):
        raise StoreCorruptError("api store must have 'bookings' and 'codes' objects")
    for rid, booking in state["bookings"].items():
        if booking.get("reservationId") != rid:
            raise StoreCorruptError(f"booking key {rid!r} does not match its reservationId")
        delivery = booking.get("delivery")
        if not isinstance(delivery, dict) or "messageId" not in delivery or "status" not in delivery:
            raise StoreCorruptError(f"booking {rid!r} is missing its delivery record")
        code = booking.get("confirmationCode")
        if state["codes"].get(code) != rid:
            raise StoreCorruptError(f"booking {rid!r} is not reachable from the code index")


def new_booking(reservation_id: str, guest: str, code: str, now: datetime) -> dict:
    created = to_iso(now)
    return {
        "reservationId": reservation_id,
        "guest": guest,
        "confirmationCode": code,
        "createdAt": created,
        "delivery": {
            "deliveryId": str(uuid4()),
            "messageId": str(uuid4()),  # stable across every retry
            "ackSecret": secrets.token_hex(32),  # sent to the guest; echoed back with the ACK
            "status": "PENDING",
            "attempts": 0,
            "attemptLog": [],
            "nextAttemptAt": created,
            "leaseUntil": None,
            "leaseOwner": None,
            "ackedAt": None,
            "ackId": None,
            "lastError": None,
        },
    }


def create_booking(
    state: dict,
    reservation_id: str,
    guest: str,
    now: datetime,
    rng: Callable[[str], str] = secrets.choice,
) -> tuple[dict, bool]:
    """Idempotent booking creation. Returns (booking, is_replay).

    The code is generated and inserted in the same mutation as the booking and
    its pending delivery, so uniqueness and atomicity come from the store lock.
    """
    existing = state["bookings"].get(reservation_id)
    if existing is not None:
        if existing["guest"] != guest:
            raise Conflict(
                f"reservationId {reservation_id!r} already exists with a different guest"
            )
        return existing, True

    code = generate_unique_code(state["codes"], rng=rng)
    booking = new_booking(reservation_id, guest, code, now)
    state["bookings"][reservation_id] = booking
    state["codes"][code] = reservation_id
    return booking, False


def acknowledge(
    state: dict,
    code: str,
    message_id: str,
    reservation_id: str,
    ack_id: str | None,
    now: datetime,
    ack_secret: str | None = None,
) -> dict:
    """Apply a guest ACK. The ackSecret proves the guest received the message; the
    matching messageId/reservationId tie the ACK to this delivery."""
    rid = state["codes"].get(code)
    if rid is None:
        raise NotFound("Confirmation code not found")
    booking = state["bookings"][rid]
    delivery = booking["delivery"]
    expected_secret = delivery.get("ackSecret")
    if expected_secret is not None:
        provided = ack_secret or ""
        if not hmac.compare_digest(provided.encode("utf-8"), expected_secret.encode("utf-8")):
            raise Unauthorized("Missing or invalid acknowledgement secret")
    if reservation_id != rid or message_id != delivery["messageId"]:
        raise Conflict("ACK does not match this confirmation")
    if delivery["status"] == "DELIVERED":
        return {"alreadyDelivered": True}
    delivery["status"] = "DELIVERED"
    delivery["ackedAt"] = to_iso(now)
    delivery["ackId"] = ack_id
    delivery["leaseUntil"] = None
    delivery["leaseOwner"] = None
    delivery["lastError"] = None
    return {"alreadyDelivered": False}


def needs_attention(booking: dict, attention_after_attempts: int) -> bool:
    """Computed: undelivered and attempts have reached the attention threshold."""
    delivery = booking["delivery"]
    if attention_after_attempts <= 0 or delivery["status"] == "DELIVERED":
        return False
    return delivery["attempts"] >= attention_after_attempts


def booking_summary(booking: dict, attention_after_attempts: int = 8) -> dict:
    """Compact operator summary of one booking (no lease/message internals)."""
    delivery = booking["delivery"]
    return {
        "reservationId": booking["reservationId"],
        "guest": booking["guest"],
        "confirmationCode": booking["confirmationCode"],
        "createdAt": booking["createdAt"],
        "deliveryStatus": delivery["status"],
        "attempts": delivery["attempts"],
        "lastError": delivery["lastError"],
        "needsAttention": needs_attention(booking, attention_after_attempts),
    }


def retry_now(state: dict, reservation_id: str, now: datetime) -> dict:
    """Make a pending delivery due now (operator action).

    A live lease is kept: a send is already in flight, and that attempt will
    schedule the next one. Expired or absent leases are cleared so the claim
    loop picks the record up on its next pass.
    """
    booking = state["bookings"].get(reservation_id)
    if booking is None:
        raise NotFound("Booking not found")
    delivery = booking["delivery"]
    if delivery["status"] == "DELIVERED":
        raise Conflict("Delivery is already acknowledged")
    delivery["nextAttemptAt"] = to_iso(now)
    lease_until = delivery["leaseUntil"]
    if lease_until is None or parse_iso(lease_until) <= now:
        delivery["leaseUntil"] = None
        delivery["leaseOwner"] = None
    return {
        "reservationId": reservation_id,
        "scheduled": True,
        "nextAttemptAt": delivery["nextAttemptAt"],
    }


def booking_operator_view(booking: dict) -> dict:
    """Full operator view: booking fields plus a copy of the delivery record."""
    return {
        "reservationId": booking["reservationId"],
        "guest": booking["guest"],
        "confirmationCode": booking["confirmationCode"],
        "createdAt": booking["createdAt"],
        "delivery": copy.deepcopy(booking["delivery"]),
    }


def summarize(state: dict, attention_after_attempts: int = 8) -> dict:
    bookings = list(state["bookings"].values())
    pending = [b for b in bookings if b["delivery"]["status"] == "PENDING"]
    in_flight = [b for b in bookings if b["delivery"]["status"] == "IN_FLIGHT"]
    delivered = [b for b in bookings if b["delivery"]["status"] == "DELIVERED"]
    undelivered = pending + in_flight
    return {
        "bookings": len(bookings),
        "pending": len(pending),
        "inFlight": len(in_flight),
        "delivered": len(delivered),
        "needsAttention": sum(1 for b in undelivered if needs_attention(b, attention_after_attempts)),
        "oldestUndeliveredCreatedAt": min((b["createdAt"] for b in undelivered), default=None),
    }


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile; None on an empty list."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return ordered[rank - 1]


def attempt_bucket(attempts: int) -> str:
    if attempts <= 1:
        return "1"
    if attempts <= 5:
        return "2-5"
    if attempts <= 20:
        return "6-20"
    return "21+"


def collect_metrics(state: dict, worker_status: dict, attention_after_attempts: int = 8) -> dict:
    """Operator snapshot: store-derived counters and percentiles plus worker counters."""
    bookings = list(state["bookings"].values())
    buckets = {"1": 0, "2-5": 0, "6-20": 0, "21+": 0}
    for booking in bookings:
        buckets[attempt_bucket(booking["delivery"]["attempts"])] += 1
    ack_ms = [
        (parse_iso(b["delivery"]["ackedAt"]) - parse_iso(b["createdAt"])).total_seconds() * 1000.0
        for b in bookings
        if b["delivery"]["ackedAt"] is not None
    ]
    summary = summarize(state, attention_after_attempts)
    log_entries = sum(len(b["delivery"].get("attemptLog", [])) for b in bookings)
    return {
        "pending": summary["pending"],
        "inFlight": summary["inFlight"],
        "delivered": summary["delivered"],
        "needsAttention": summary["needsAttention"],
        "attempts": buckets,
        "attemptLogEntries": log_entries,
        "timeToAckMs": {
            "p50": None if not ack_ms else round(percentile(ack_ms, 50), 1),
            "p95": None if not ack_ms else round(percentile(ack_ms, 95), 1),
            "p99": None if not ack_ms else round(percentile(ack_ms, 99), 1),
        },
        "workerTicks": int(worker_status.get("ticks", 0)),
        "workerLastTickAt": worker_status.get("lastTickAt"),
        "transportFailures": int(worker_status.get("transportFailures", 0)),
    }
