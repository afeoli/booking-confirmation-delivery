"""Unit tests for the delivery worker: backoff, leases, state-aware updates."""
import asyncio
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
        await store.mutate(lambda s: acknowledge(s, "AAAAA", s["bookings"]["R1"]["delivery"]["messageId"], "R1", "ack", now))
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
                lambda state: acknowledge(state, "AAAAA", message_id, "R1", "ack-1", now)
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
                lambda state: acknowledge(state, "AAAAA", message_id, "R1", "ack-1", now)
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
                        lambda state: acknowledge(state, "AAAAA", json["messageId"], "R1", "ack", utcnow())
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
