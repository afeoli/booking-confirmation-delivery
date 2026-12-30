"""End-to-end tests: two real processes (uvicorn on localhost) and real HTTP.

Each test boots the booking API and the guest simulator on ephemeral ports,
with millisecond timings, and drives the failure scenarios from the README.
"""
import asyncio
import json
import time

import httpx

from api.config import Config
from api.main import create_app
from guest.config import GuestConfig
from guest.main import create_guest_app
from helpers import free_port, start_uvicorn, stop_uvicorn, wait_until

TIMINGS = dict(
    poll_ms=20,
    base_backoff_ms=20,
    max_backoff_ms=60,
    jitter_ms=0,
    ack_timeout_ms=60,
    lease_ms=200,
    send_timeout_s=0.5,
    log_level="WARNING",
)


class Cluster:
    """Owns two uvicorn servers and HTTP clients for one test."""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.api_port = free_port()
        self.guest_port = free_port()
        self.api_store = tmp_path / "api_store.json"
        self.guest_store = tmp_path / "guest_store.json"
        self.api_server = None
        self.api_task = None
        self.guest_server = None
        self.guest_task = None
        self.api = None
        self.guest = None

    def api_cfg(self):
        return Config(
            port=self.api_port,
            data_file=self.api_store,
            guest_url=f"http://127.0.0.1:{self.guest_port}",
            **TIMINGS,
        )

    def guest_cfg(self):
        return GuestConfig(
            port=self.guest_port,
            data_file=self.guest_store,
            api_url=f"http://127.0.0.1:{self.api_port}",
            ack_timeout_s=1.0,
            log_level="WARNING",
        )

    async def start(self, api=True):
        self.api = httpx.AsyncClient(base_url=f"http://127.0.0.1:{self.api_port}", timeout=5)
        self.guest = httpx.AsyncClient(base_url=f"http://127.0.0.1:{self.guest_port}", timeout=5)
        self.guest_server, self.guest_task = await start_uvicorn(create_guest_app(self.guest_cfg()), self.guest_port)
        if api:
            await self.start_api()

    async def start_api(self):
        self.api_server, self.api_task = await start_uvicorn(create_app(self.api_cfg()), self.api_port)

    async def stop_api(self):
        await stop_uvicorn(self.api_server, self.api_task)
        self.api_server = None

    async def stop(self):
        if self.api_server is not None:
            await self.stop_api()
        if self.guest_server is not None:
            await stop_uvicorn(self.guest_server, self.guest_task)
        if self.api is not None:
            await self.api.aclose()
        if self.guest is not None:
            await self.guest.aclose()

    def read_api_store(self):
        return json.loads(self.api_store.read_text())

    async def create(self, reservation_id="R123", guest="ana@example.com"):
        return await self.api.post(
            "/bookings", json={"reservationId": reservation_id, "guest": guest}
        )

    async def invoice(self):
        response = await self.guest.get("/inbox")
        response.raise_for_status()
        return response.json()

    async def delivery(self, reservation_id):
        return self.read_api_store()["bookings"][reservation_id]["delivery"]

    async def code_for(self, reservation_id):
        return self.read_api_store()["bookings"][reservation_id]["confirmationCode"]

    async def code_from_inbox(self, reservation_id):
        inbox = await self.invoice()
        for message in inbox["messages"]:
            if message["reservationId"] == reservation_id:
                return message["confirmationCode"]
        raise AssertionError(f"{reservation_id} not in guest inbox")

    async def is_delivered(self, reservation_id):
        return (await self.delivery(reservation_id))["status"] == "DELIVERED"

    async def simulate(self, **flags):
        response = await self.guest.post("/simulate", json=flags)
        response.raise_for_status()
        return response.json()


def run(coro):
    return asyncio.run(coro)


def test_happy_path_delivers_once_and_get_resolves(tmp_path):
    async def scenario():
        cluster = Cluster(tmp_path)
        await cluster.start()
        try:
            response = await cluster.create()
            assert response.status_code == 202
            assert "confirmationCode" not in response.text

            await wait_until(
                lambda: _inbox_count(cluster, 1), timeout=5, what="guest inbox to have 1 message"
            )
            inbox = await cluster.invoice()
            message = inbox["messages"][0]
            code = message["confirmationCode"]
            assert message["reservationId"] == "R123"
            assert message["duplicateDeliveries"] == 0

            await wait_until(lambda: cluster.is_delivered("R123"), timeout=5, what="DELIVERED")
            assert (await cluster.invoice())["count"] == 1

            details = await cluster.api.get(f"/{code}")
            assert details.status_code == 200
            body = details.json()
            assert body["reservationId"] == "R123"
            assert body["confirmationCode"] == code
            assert body["deliveryStatus"] == "DELIVERED"
            delivery = await cluster.delivery("R123")
            assert delivery["attempts"] == 1
            assert delivery["ackedAt"] is not None

            health = (await cluster.api.get("/health")).json()
            assert health["delivered"] == 1 and health["pending"] == 0
            assert health["workerRunning"] is True
        finally:
            await cluster.stop()

    run(scenario())


async def _inbox_count(cluster, expected):
    return (await cluster.invoice())["count"] == expected


def test_offline_guest_is_retried_until_online(tmp_path):
    async def scenario():
        cluster = Cluster(tmp_path)
        await cluster.start()
        try:
            await cluster.simulate(offline=True)
            response = await cluster.create("R200", "bob@example.com")
            assert response.status_code == 202

            await wait_until(
                lambda: _attempts_at_least(cluster, "R200", 1), timeout=5, what="first attempt"
            )
            await asyncio.sleep(0.15)
            inbox = await cluster.invoice()
            assert inbox["count"] == 0, "offline guest must not store anything"
            delivery = await cluster.delivery("R200")
            assert delivery["status"] == "PENDING"
            assert "503" in (delivery["lastError"] or "")

            await cluster.simulate(offline=False)
            await wait_until(lambda: cluster.is_delivered("R200"), timeout=5, what="DELIVERED")
            inbox = await cluster.invoice()
            assert inbox["count"] == 1
            delivery = await cluster.delivery("R200")
            assert delivery["attempts"] >= 2
            assert delivery["lastError"] is None
        finally:
            await cluster.stop()

    run(scenario())


async def _attempts_at_least(cluster, reservation_id, minimum):
    delivery = await cluster.delivery(reservation_id)
    return delivery["attempts"] >= minimum


def test_lost_ack_is_retried_and_inbox_stays_at_one(tmp_path):
    async def scenario():
        cluster = Cluster(tmp_path)
        await cluster.start()
        try:
            await cluster.simulate(dropAck=True)
            await cluster.create("R300", "carol@example.com")
            await wait_until(
                lambda: _inbox_count(cluster, 1), timeout=5, what="guest to store the message once"
            )
            await wait_until(
                lambda: _attempts_at_least(cluster, "R300", 2), timeout=5, what="retry after ACK timeout"
            )
            delivery = await cluster.delivery("R300")
            assert delivery["status"] != "DELIVERED"

            await cluster.simulate(dropAck=False)
            await wait_until(lambda: cluster.is_delivered("R300"), timeout=5, what="DELIVERED")
            inbox = await cluster.invoice()
            assert inbox["count"] == 1
            entry = inbox["messages"][0]
            assert entry["duplicateDeliveries"] >= 1, "retries must have reached the guest again"
            delivery = await cluster.delivery("R300")
            assert delivery["attempts"] >= 2
        finally:
            await cluster.stop()

    run(scenario())


def test_api_restart_resumes_pending_delivery(tmp_path):
    async def scenario():
        cluster = Cluster(tmp_path)
        await cluster.start()
        try:
            await cluster.simulate(offline=True)
            await cluster.create("R400", "dave@example.com")
            await wait_until(
                lambda: _attempts_at_least(cluster, "R400", 1), timeout=5, what="first attempt"
            )
            stored_while_down = await cluster.delivery("R400")
            assert stored_while_down["status"] == "PENDING"

            await cluster.stop_api()
            await cluster.simulate(offline=False)
            await cluster.start_api()  # same data file, fresh process state

            await wait_until(lambda: cluster.is_delivered("R400"), timeout=5, what="delivery after restart")
            inbox = await cluster.invoice()
            assert inbox["count"] == 1
            delivery = await cluster.delivery("R400")
            assert delivery["attempts"] >= 2
            assert delivery["ackedAt"] is not None
        finally:
            await cluster.stop()

    run(scenario())


def test_in_flight_lease_expires_after_crash_and_is_reclaimed(tmp_path):
    """Simulates a crash after claiming: the store already holds IN_FLIGHT + lease."""

    async def scenario():
        from api.service import new_booking, to_iso, utcnow
        from datetime import timedelta

        cluster = Cluster(tmp_path)
        # Write a store exactly as a crashed worker would have left it.
        now = utcnow()
        booking = new_booking("R500", "erin@example.com", "K7M2Q", now)
        booking["delivery"].update(
            status="IN_FLIGHT",
            attempts=1,
            leaseOwner="dead-worker",
            leaseUntil=to_iso(now + timedelta(milliseconds=TIMINGS["lease_ms"])),
            nextAttemptAt=to_iso(now),
        )
        cluster.api_store.write_text(
            json.dumps({"version": 1, "bookings": {"R500": booking}, "codes": {"K7M2Q": "R500"}})
        )

        await cluster.start()
        try:
            await wait_until(
                lambda: _attempts_in_flight_reclaimed(cluster), timeout=5, what="expired lease to be reclaimed"
            )
            await wait_until(lambda: cluster.is_delivered("R500"), timeout=5, what="DELIVERED")
            inbox = await cluster.invoice()
            assert inbox["count"] == 1
            assert inbox["messages"][0]["confirmationCode"] == "K7M2Q"
            delivery = await cluster.delivery("R500")
            assert delivery["attempts"] == 2
            assert delivery["leaseOwner"] != "dead-worker"
        finally:
            await cluster.stop()

    run(scenario())


async def _attempts_in_flight_reclaimed(cluster):
    delivery = await cluster.delivery("R500")
    return delivery["leaseOwner"] not in (None, "dead-worker") or delivery["status"] == "DELIVERED"


def test_duplicate_post_and_concurrent_posts_over_http(tmp_path):
    async def scenario():
        cluster = Cluster(tmp_path)
        await cluster.start()
        try:
            first = await cluster.create("R600", "frank@example.com")
            second = await cluster.create("R600", "frank@example.com")
            conflict = await cluster.create("R600", "someone-else@example.com")
            assert first.status_code == 202
            assert second.status_code == 200 and second.json()["idempotentReplay"] is True
            assert second.json()["deliveryId"] == first.json()["deliveryId"]
            assert conflict.status_code == 409

            responses = await asyncio.gather(
                *[cluster.create(f"R7{i}", f"g{i}@example.com") for i in range(10)]
            )
            assert all(response.status_code == 202 for response in responses)
            state = cluster.read_api_store()
            assert len(state["bookings"]) == 11
            assert len(state["codes"]) == 11
            await wait_until(
                lambda: _all_delivered(cluster, 11), timeout=8, what="all 11 deliveries"
            )
            assert (await cluster.invoice())["count"] == 11
        finally:
            await cluster.stop()

    run(scenario())


async def _all_delivered(cluster, expected):
    state = cluster.read_api_store()
    delivered = [b for b in state["bookings"].values() if b["delivery"]["status"] == "DELIVERED"]
    return len(delivered) == expected


def test_slow_ack_retries_without_duplicating_the_inbox(tmp_path):
    async def scenario():
        cluster = Cluster(tmp_path)
        await cluster.start()
        try:
            await cluster.simulate(ackDelayMs=300)
            await cluster.create("R800", "gina@example.com")
            # /messages returns 200 immediately, so the worker retries after ack_timeout
            await wait_until(
                lambda: _attempts_at_least(cluster, "R800", 2),
                timeout=5,
                what="retry while the delayed ACK is still on its way",
            )
            await wait_until(lambda: cluster.is_delivered("R800"), timeout=5, what="late ACK to mark DELIVERED")
            inbox = await cluster.invoice()
            assert inbox["count"] == 1
            assert inbox["messages"][0]["duplicateDeliveries"] >= 1
            delivery = await cluster.delivery("R800")
            assert delivery["attempts"] >= 2
            assert delivery["ackedAt"] is not None
        finally:
            await cluster.stop()

    run(scenario())


def test_guest_messages_returns_before_the_delayed_ack(tmp_path):
    async def scenario():
        cluster = Cluster(tmp_path)
        await cluster.start()
        try:
            await cluster.create("R900", "hugo@example.com")
            await wait_until(lambda: cluster.is_delivered("R900"), timeout=5, what="normal delivery")
            code = await cluster.code_for("R900")
            secret = (await cluster.delivery("R900"))["ackSecret"]
            await cluster.simulate(ackDelayMs=600)

            started = time.monotonic()
            response = await cluster.guest.post(
                "/messages",
                json={
                    "messageId": "manual-duplicate-1",
                    "deliveryId": "manual",
                    "confirmationCode": code,
                    "reservationId": "R900",
                    "attempt": 1,
                    "ackSecret": secret,
                },
            )
            elapsed = time.monotonic() - started
            assert response.status_code == 200
            assert response.json() == {"received": True, "duplicate": True, "dropped": False}
            assert elapsed < 0.3, f"/messages waited {elapsed:.2f}s on the 600 ms ACK callback"
            inbox = await cluster.invoice()
            assert inbox["count"] == 1  # secondary guard: same code is not stored twice
            assert inbox["messages"][0]["duplicateDeliveries"] >= 1
        finally:
            await cluster.stop()

    run(scenario())


def test_ui_and_docs_are_served_over_http(tmp_path):
    async def scenario():
        cluster = Cluster(tmp_path)
        await cluster.start()
        try:
            index = await cluster.api.get("/ui/")
            assert index.status_code == 200 and "Create booking" in index.text
            root = await cluster.api.get("/", follow_redirects=False)
            assert root.status_code in (302, 307) and root.headers["location"] == "/ui/"
            spec = (await cluster.api.get("/openapi.json")).json()
            assert "/bookings" in spec["paths"]

            # /docs is Swagger UI loaded from the vendored bundle, not a CDN
            docs = await cluster.api.get("/docs")
            assert docs.status_code == 200 and "swagger-ui-bundle.js" in docs.text
            assert "cdn.jsdelivr.net" not in docs.text
            bundle = await cluster.api.get("/ui/vendor/swagger-ui/swagger-ui-bundle.js")
            assert bundle.status_code == 200 and len(bundle.content) > 100_000

            # the guest simulator serves its own offline /docs and the vendor assets
            guest_docs = await cluster.guest.get("/docs")
            assert guest_docs.status_code == 200 and "swagger-ui-bundle.js" in guest_docs.text
            assert "cdn.jsdelivr.net" not in guest_docs.text
            assert (await cluster.guest.get("/ui/vendor/swagger-ui/swagger-ui.css")).status_code == 200

            # the simulator UI still calls the guest across origins
            guest_spec = await cluster.guest.get(
                "/openapi.json", headers={"Origin": f"http://127.0.0.1:{cluster.api_port}"}
            )
            assert guest_spec.status_code == 200
            assert guest_spec.headers.get("access-control-allow-origin") == f"http://127.0.0.1:{cluster.api_port}"
        finally:
            await cluster.stop()

    run(scenario())


def test_dropped_message_is_retried_until_the_guest_keeps_it(tmp_path):
    async def scenario():
        cluster = Cluster(tmp_path)
        await cluster.start()
        try:
            await cluster.simulate(dropMessage=True)
            await cluster.create("R950", "iris@example.com")
            # 200s, but the guest kept nothing and sent no ACK -> the worker keeps trying
            async def dropped_at_least_twice():
                return (await cluster.delivery("R950"))["attempts"] >= 2

            await wait_until(
                dropped_at_least_twice, timeout=6, what="retry after a message dropped behind a 200"
            )
            delivery = await cluster.delivery("R950")
            assert delivery["status"] == "PENDING"
            assert all(entry["outcome"] in ("awaiting_ack", "retry_scheduled") for entry in delivery["attemptLog"])
            assert (await cluster.invoice())["count"] == 0  # answered 200, stored nothing

            await cluster.simulate(dropMessage=False)
            await wait_until(
                lambda: cluster.is_delivered("R950"), timeout=6, what="delivery after dropMessage cleared"
            )
            assert (await cluster.invoice())["count"] == 1
            assert (await cluster.delivery("R950"))["attemptLog"], "attemptLog keeps the send history"
        finally:
            await cluster.stop()

    run(scenario())
