"""Unit tests for the delivery worker: backoff, leases, state-aware updates."""
import asyncio
import logging
from dataclasses import replace
from datetime import timedelta

import httpx

from api.config import Config
from api.service import acknowledge, ensure_state_shape, new_booking, parse_iso, to_iso, utcnow
from api.store import JsonFileStore
from api.worker import claim_one_due, compute_backoff, deliver_once, delivery_loop
from helpers import wait_until

BASE_CFG = Config(
    base_backoff_ms=500,
    max_backoff_ms=5000,
    jitter_ms=250,
    ack_timeout_ms=1000,
    lease_ms=5000,
    poll_ms=10,
    send_timeout_s=1.0,
    guest_url="http://guest.test",
    log_level="CRITICAL",
)


def guest_ack(state, code, message_id, reservation_id, now, ack_id="ack"):
    """Acknowledge as the guest would, echoing the delivery's ackSecret."""
    return acknowledge(
        state,
        code,
        message_id,
        reservation_id,
        ack_id,
        now,
        ack_secret=state["bookings"][reservation_id]["delivery"]["ackSecret"],
    )


class FakeResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class FakeClient:
    """Stands in for httpx.AsyncClient; records every POST and can run a hook."""

    def __init__(self, status_code: int = 200, exc: Exception | None = None, on_post=None):
        self.status_code = status_code
        self.exc = exc
        self.on_post = on_post
        self.calls: list[dict] = []

    async def post(self, url, json=None, timeout=None):
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        if self.on_post is not None:
            await self.on_post(json)
        if self.exc is not None:
            raise self.exc
        return FakeResponse(self.status_code)


async def make_store(tmp_path, specs):
    """specs: list of (reservationId, guest, code, nextAttemptDeltaMs)."""
    store = await JsonFileStore.load(
        tmp_path / "api_store.json",
        {"version": 1, "bookings": {}, "codes": {}},
        1,
        ensure_state_shape,
    )
    now = utcnow()

    def mutate(state):
        for reservation_id, guest, code, delta_ms in specs:
            booking = new_booking(reservation_id, guest, code, now)
            booking["delivery"]["nextAttemptAt"] = to_iso(now + timedelta(milliseconds=delta_ms))
            state["bookings"][reservation_id] = booking
            state["codes"][code] = reservation_id

    await store.mutate(mutate)
    return store, now


def test_backoff_grows_exponentially_and_caps():
    cfg = BASE_CFG
    zero = lambda low, high: 0.0  # noqa: E731
    assert compute_backoff(1, cfg, rng=zero) == 0.5
    assert compute_backoff(2, cfg, rng=zero) == 1.0
    assert compute_backoff(3, cfg, rng=zero) == 2.0
    assert compute_backoff(4, cfg, rng=zero) == 4.0
    assert compute_backoff(5, cfg, rng=zero) == 5.0  # capped at max_backoff_ms
    assert compute_backoff(50, cfg, rng=zero) == 5.0


def test_backoff_adds_bounded_jitter():
    cfg = BASE_CFG
    assert compute_backoff(1, cfg, rng=lambda low, high: high) == 0.75
    for _ in range(50):
        value = compute_backoff(3, cfg)
        assert 2.0 <= value <= 2.25


def test_claim_marks_in_flight_with_attempt_and_lease(tmp_path):
    async def scenario():
        store, now = await make_store(tmp_path, [("R1", "a@example.com", "AAAAA", 0)])
        claimed = await claim_one_due(store, "w1", BASE_CFG, now=now)
        assert claimed is not None
        assert claimed["reservationId"] == "R1"
        assert claimed["confirmationCode"] == "AAAAA"
        delivery = claimed["delivery"]
        assert delivery["status"] == "IN_FLIGHT"
        assert delivery["attempts"] == 1
        assert delivery["leaseOwner"] == "w1"
        assert parse_iso(delivery["leaseUntil"]) == now + timedelta(milliseconds=5000)
        stored = (await store.read())["bookings"]["R1"]["delivery"]
        assert stored["status"] == "IN_FLIGHT" and stored["attempts"] == 1
        # Nothing else due: the claim returns None and does not rewrite state.
        assert await claim_one_due(store, "w1", BASE_CFG, now=now) is None

    asyncio.run(scenario())


def test_claim_skips_future_next_attempt_and_live_lease(tmp_path):
    async def scenario():
        store, now = await make_store(
            tmp_path,
            [("R1", "a@example.com", "AAAAA", 60_000), ("R2", "b@example.com", "BBBBB", 0)],
        )
        first = await claim_one_due(store, "w1", BASE_CFG, now=now)
        assert first["reservationId"] == "R2"
        # R2 is IN_FLIGHT under a live lease; R1 is not due yet.
        assert await claim_one_due(store, "w1", BASE_CFG, now=now) is None

        # Lease expires: R2 is claimable again even though it is still IN_FLIGHT.
        later = now + timedelta(milliseconds=5001)
        reclaimed = await claim_one_due(store, "w2", BASE_CFG, now=later)
        assert reclaimed["reservationId"] == "R2"
        assert reclaimed["delivery"]["attempts"] == 2
        assert reclaimed["delivery"]["leaseOwner"] == "w2"

    asyncio.run(scenario())


def test_claim_skips_delivered_forever(tmp_path):
    async def scenario():
        store, now = await make_store(tmp_path, [("R1", "a@example.com", "AAAAA", 0)])
        await store.mutate(lambda s: guest_ack(s, "AAAAA", s["bookings"]["R1"]["delivery"]["messageId"], "R1", now))
        future = now + timedelta(days=1)
        assert await claim_one_due(store, "w1", BASE_CFG, now=future) is None

    asyncio.run(scenario())


def test_claim_picks_earliest_due_delivery(tmp_path):
    async def scenario():
        store, now = await make_store(
            tmp_path,
            [("R1", "a@example.com", "AAAAA", 30_000), ("R2", "b@example.com", "BBBBB", 5_000)],
        )
        later = now + timedelta(seconds=60)
        claimed = await claim_one_due(store, "w1", BASE_CFG, now=later)
        assert claimed["reservationId"] == "R2"

    asyncio.run(scenario())


def test_deliver_once_success_returns_to_pending_and_awaits_ack(tmp_path):
    async def scenario():
        store, now = await make_store(tmp_path, [("R1", "a@example.com", "AAAAA", 0)])
        claimed = await claim_one_due(store, "w1", BASE_CFG, now=now)
        client = FakeClient(status_code=200)
        outcome = await deliver_once(store, client, BASE_CFG, claimed, now_fn=lambda: now)
        assert outcome == "awaiting_ack"
        assert client.calls[0]["url"] == "http://guest.test/messages"
        assert client.calls[0]["json"]["messageId"] == claimed["delivery"]["messageId"]
        assert client.calls[0]["json"]["attempt"] == 1
        assert client.calls[0]["json"]["ackSecret"] == claimed["delivery"]["ackSecret"]
        delivery = (await store.read())["bookings"]["R1"]["delivery"]
        assert delivery["status"] == "PENDING"  # NOT delivered: a 2xx is not an ACK
        assert delivery["leaseUntil"] is None and delivery["leaseOwner"] is None
        assert delivery["lastError"] is None
        assert parse_iso(delivery["nextAttemptAt"]) == now + timedelta(milliseconds=1000)

    asyncio.run(scenario())


def test_deliver_once_failure_schedules_backoff_with_error(tmp_path):
    async def scenario():
        store, now = await make_store(tmp_path, [("R1", "a@example.com", "AAAAA", 0)])
        claimed = await claim_one_due(store, "w1", BASE_CFG, now=now)
        outcome = await deliver_once(store, FakeClient(status_code=503), BASE_CFG, claimed, now_fn=lambda: now)
        assert outcome == "retry_scheduled"
        delivery = (await store.read())["bookings"]["R1"]["delivery"]
        assert delivery["status"] == "PENDING"
        assert delivery["lastError"] == "guest returned HTTP 503"
        assert delivery["attempts"] == 1
        assert parse_iso(delivery["nextAttemptAt"]) >= now + timedelta(milliseconds=500)

    asyncio.run(scenario())


def test_deliver_once_connection_error_is_recorded(tmp_path):
    async def scenario():
        store, now = await make_store(tmp_path, [("R1", "a@example.com", "AAAAA", 0)])
        claimed = await claim_one_due(store, "w1", BASE_CFG, now=now)
        client = FakeClient(exc=httpx.ConnectError("connection refused"))
        outcome = await deliver_once(store, client, BASE_CFG, claimed, now_fn=lambda: now)
        assert outcome == "retry_scheduled"
        delivery = (await store.read())["bookings"]["R1"]["delivery"]
        assert "ConnectError" in delivery["lastError"]

    asyncio.run(scenario())


def test_ack_during_send_is_not_overwritten(tmp_path):
    async def scenario():
        store, now = await make_store(tmp_path, [("R1", "a@example.com", "AAAAA", 0)])
        claimed = await claim_one_due(store, "w1", BASE_CFG, now=now)
        message_id = claimed["delivery"]["messageId"]

        async def ack_arrives(_message):
            await store.mutate(
                lambda state: guest_ack(state, "AAAAA", message_id, "R1", now, ack_id="ack-1")
            )

        client = FakeClient(status_code=200, on_post=ack_arrives)
        outcome = await deliver_once(store, client, BASE_CFG, claimed, now_fn=lambda: now)
        assert outcome == "already_delivered"
        delivery = (await store.read())["bookings"]["R1"]["delivery"]
        assert delivery["status"] == "DELIVERED"
        assert delivery["ackedAt"] == to_iso(now)

    asyncio.run(scenario())


def test_ack_during_failed_send_is_not_overwritten(tmp_path):
    async def scenario():
        store, now = await make_store(tmp_path, [("R1", "a@example.com", "AAAAA", 0)])
        claimed = await claim_one_due(store, "w1", BASE_CFG, now=now)
        message_id = claimed["delivery"]["messageId"]

        async def ack_arrives(_message):
            await store.mutate(
                lambda state: guest_ack(state, "AAAAA", message_id, "R1", now, ack_id="ack-1")
            )

        client = FakeClient(status_code=500, on_post=ack_arrives)
        outcome = await deliver_once(store, client, BASE_CFG, claimed, now_fn=lambda: now)
        assert outcome == "already_delivered"
        assert (await store.read())["bookings"]["R1"]["delivery"]["status"] == "DELIVERED"

    asyncio.run(scenario())


def test_worker_loop_retries_until_ack_with_stable_message_id(tmp_path):
    async def scenario():
        store, _ = await make_store(tmp_path, [("R1", "a@example.com", "AAAAA", 0)])
        cfg = Config(
            base_backoff_ms=10,
            max_backoff_ms=20,
            jitter_ms=0,
            ack_timeout_ms=10,
            lease_ms=200,
            poll_ms=10,
            send_timeout_s=1.0,
            guest_url="http://guest.test",
            log_level="CRITICAL",
        )
        stop_event = asyncio.Event()
        sent: list[dict] = []

        class FlakyClient:
            """Attempt 1: guest offline. Attempt 2: guest stores and ACKs."""

            async def post(self, url, json=None, timeout=None):
                sent.append(json)
                if len(sent) == 1:
                    raise httpx.ConnectError("connection refused")
                if len(sent) == 2:
                    await store.mutate(
                        lambda state: guest_ack(state, "AAAAA", json["messageId"], "R1", utcnow())
                    )
                return FakeResponse(200)

        task = asyncio.create_task(delivery_loop(store, FlakyClient(), cfg, stop_event, worker_id="w-test"))

        async def delivered():
            delivery = (await store.read())["bookings"]["R1"]["delivery"]
            return delivery["status"] == "DELIVERED"

        await wait_until(delivered, timeout=3, what="delivery to be acknowledged")
        stop_event.set()
        await asyncio.wait_for(task, timeout=2)
        delivery = (await store.read())["bookings"]["R1"]["delivery"]
        assert delivery["attempts"] == 2
        assert len(sent) == 2
        assert sent[0]["messageId"] == sent[1]["messageId"] == delivery["messageId"]
        assert [m["attempt"] for m in sent] == [1, 2]

    asyncio.run(scenario())


def _is_delivered(store, reservation_id):
    async def check():
        return (await store.read())["bookings"][reservation_id]["delivery"]["status"] == "DELIVERED"

    return check


def test_stale_attempt_does_not_clear_newer_lease_on_success(tmp_path):
    async def scenario():
        store, now = await make_store(tmp_path, [("R1", "a@example.com", "AAAAA", 0)])
        first = await claim_one_due(store, "w1", BASE_CFG, now=now)
        assert first["delivery"]["attempts"] == 1
        later = now + timedelta(milliseconds=BASE_CFG.lease_ms + 1)
        second = await claim_one_due(store, "w2", BASE_CFG, now=later)
        assert second["delivery"]["attempts"] == 2
        active = (await store.read())["bookings"]["R1"]["delivery"]
        assert active["leaseOwner"] == "w2"

        # w1's slow send finally returns after its lease expired; w2 still owns the claim.
        outcome = await deliver_once(store, FakeClient(status_code=200), BASE_CFG, first, now_fn=lambda: later)
        assert outcome == "stale_attempt"
        delivery = (await store.read())["bookings"]["R1"]["delivery"]
        assert delivery["status"] == "IN_FLIGHT"
        assert delivery["attempts"] == 2
        assert delivery["leaseOwner"] == "w2"
        assert delivery["leaseUntil"] == active["leaseUntil"]
        assert delivery["nextAttemptAt"] == active["nextAttemptAt"]
        assert delivery["lastError"] is None

    asyncio.run(scenario())


def test_stale_attempt_does_not_write_error_on_failure(tmp_path):
    async def scenario():
        store, now = await make_store(tmp_path, [("R1", "a@example.com", "AAAAA", 0)])
        first = await claim_one_due(store, "w1", BASE_CFG, now=now)
        later = now + timedelta(milliseconds=BASE_CFG.lease_ms + 1)
        await claim_one_due(store, "w2", BASE_CFG, now=later)
        active = (await store.read())["bookings"]["R1"]["delivery"]

        outcome = await deliver_once(store, FakeClient(status_code=503), BASE_CFG, first, now_fn=lambda: later)
        assert outcome == "stale_attempt"
        delivery = (await store.read())["bookings"]["R1"]["delivery"]
        assert delivery["status"] == "IN_FLIGHT"
        assert delivery["leaseOwner"] == "w2"
        assert delivery["leaseUntil"] == active["leaseUntil"]
        assert delivery["lastError"] is None  # the new attempt's state is untouched

    asyncio.run(scenario())


def test_slow_guest_does_not_block_other_deliveries(tmp_path):
    async def scenario():
        store, _ = await make_store(
            tmp_path,
            [("R1", "slow@example.com", "AAAAA", -2000), ("R2", "fast@example.com", "BBBBB", 0)],
        )
        cfg = Config(
            base_backoff_ms=10,
            max_backoff_ms=20,
            jitter_ms=0,
            ack_timeout_ms=10,
            lease_ms=2000,
            poll_ms=10,
            send_timeout_s=2.0,
            guest_url="http://guest.test",
            log_level="CRITICAL",
            max_concurrent_sends=8,
        )
        stop_event = asyncio.Event()
        r1_started = asyncio.Event()

        class MixedClient:
            async def post(self, url, json=None, timeout=None):
                if json["reservationId"] == "R1":
                    r1_started.set()
                    await asyncio.sleep(0.5)  # one hanging guest
                    return FakeResponse(503)
                await store.mutate(
                    lambda state: guest_ack(state, "BBBBB", json["messageId"], "R2", utcnow())
                )
                return FakeResponse(200)

        task = asyncio.create_task(delivery_loop(store, MixedClient(), cfg, stop_event, worker_id="w-test"))
        await wait_until(lambda: r1_started.is_set(), timeout=1, what="slow send to start")
        # R2 must complete while R1's send is still hanging.
        await wait_until(_is_delivered(store, "R2"), timeout=0.3, what="R2 delivered while R1 hangs")
        r1 = (await store.read())["bookings"]["R1"]["delivery"]
        assert r1["status"] == "IN_FLIGHT", "R1 should still be sending when R2 is delivered"
        stop_event.set()
        await asyncio.wait_for(task, timeout=3)

    asyncio.run(scenario())


def test_worker_bounds_concurrent_sends(tmp_path):
    async def scenario():
        codes = ["AAAAA", "BBBBB", "CCCCC", "DDDDD", "EEEEE"]
        specs = [(f"R{i}", f"g{i}@example.com", code, 0) for i, code in enumerate(codes)]
        store, _ = await make_store(tmp_path, specs)
        cfg = Config(
            base_backoff_ms=1000,
            max_backoff_ms=2000,
            jitter_ms=0,
            ack_timeout_ms=5000,
            lease_ms=2000,
            poll_ms=5,
            send_timeout_s=2.0,
            guest_url="http://guest.test",
            log_level="CRITICAL",
            max_concurrent_sends=2,
        )
        stop_event = asyncio.Event()
        state = {"active": 0, "peak": 0, "done": 0}

        class CountingClient:
            async def post(self, url, json=None, timeout=None):
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
                await asyncio.sleep(0.05)
                state["active"] -= 1
                state["done"] += 1
                return FakeResponse(200)

        task = asyncio.create_task(delivery_loop(store, CountingClient(), cfg, stop_event, worker_id="w-test"))
        await wait_until(lambda: state["done"] >= 5, timeout=3, what="all five sends to run")
        stop_event.set()
        await asyncio.wait_for(task, timeout=3)
        assert state["peak"] == 2, f"expected the semaphore to hold the peak at 2, saw {state['peak']}"

    asyncio.run(scenario())


def test_attempt_log_records_outcomes_and_is_capped(tmp_path):
    async def scenario():
        store, now = await make_store(tmp_path, [("R1", "a@example.com", "AAAAA", 0)])
        cfg = replace(BASE_CFG, attempt_log_limit=2)
        clock = [now]
        for _ in range(3):
            claimed = await claim_one_due(store, "w1", cfg, now=clock[0])
            assert claimed is not None
            outcome = await deliver_once(
                store, FakeClient(status_code=503), cfg, claimed, now_fn=lambda: clock[0]
            )
            assert outcome == "retry_scheduled"
            delivery = (await store.read())["bookings"]["R1"]["delivery"]
            clock[0] = parse_iso(delivery["nextAttemptAt"]) + timedelta(milliseconds=1)
        log_entries = (await store.read())["bookings"]["R1"]["delivery"]["attemptLog"]
        assert len(log_entries) == 2  # capped at ATTEMPT_LOG_LIMIT
        assert [entry["attempt"] for entry in log_entries] == [2, 3]
        assert all(entry["outcome"] == "retry_scheduled" for entry in log_entries)
        assert all("503" in entry["error"] for entry in log_entries)
        assert all(entry["at"] for entry in log_entries)

        claimed = await claim_one_due(store, "w1", cfg, now=clock[0])
        await deliver_once(store, FakeClient(status_code=200), cfg, claimed, now_fn=lambda: clock[0])
        log_entries = (await store.read())["bookings"]["R1"]["delivery"]["attemptLog"]
        assert [entry["attempt"] for entry in log_entries] == [3, 4]
        assert log_entries[-1]["outcome"] == "awaiting_ack" and log_entries[-1]["error"] is None

    asyncio.run(scenario())


def test_stale_attempt_adds_no_log_entry_and_keeps_new_lease(tmp_path):
    async def scenario():
        store, now = await make_store(tmp_path, [("R1", "a@example.com", "AAAAA", 0)])
        first = await claim_one_due(store, "w1", BASE_CFG, now=now)
        later = now + timedelta(milliseconds=BASE_CFG.lease_ms + 1)
        second = await claim_one_due(store, "w2", BASE_CFG, now=later)
        assert second["delivery"]["attempts"] == 2
        outcome = await deliver_once(store, FakeClient(status_code=200), BASE_CFG, first, now_fn=lambda: later)
        assert outcome == "stale_attempt"
        delivery = (await store.read())["bookings"]["R1"]["delivery"]
        assert delivery["attemptLog"] == []
        assert delivery["leaseOwner"] == "w2" and delivery["attempts"] == 2

    asyncio.run(scenario())


def test_attention_is_logged_once_when_the_threshold_is_crossed(tmp_path, caplog):
    async def scenario():
        store, now = await make_store(tmp_path, [("R1", "a@example.com", "AAAAA", 0)])
        cfg = replace(BASE_CFG, attention_after_attempts=2)
        clock = [now]
        for _ in range(3):
            claimed = await claim_one_due(store, "w1", cfg, now=clock[0])
            await deliver_once(store, FakeClient(status_code=503), cfg, claimed, now_fn=lambda: clock[0])
            delivery = (await store.read())["bookings"]["R1"]["delivery"]
            clock[0] = parse_iso(delivery["nextAttemptAt"]) + timedelta(milliseconds=1)

    with caplog.at_level(logging.ERROR, logger="pentice.worker"):
        asyncio.run(scenario())
    lines = [record.getMessage() for record in caplog.records if "delivery_needs_attention" in record.getMessage()]
    assert len(lines) == 1
    assert "attempts=2" in lines[0] and "503" in lines[0]
