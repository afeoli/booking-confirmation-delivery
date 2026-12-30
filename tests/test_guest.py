"""Tests for the guest simulator app: inbox dedupe, fault switches, CORS and its OpenAPI doc."""
import asyncio

from guest.config import GuestConfig
from guest.main import create_guest_app
from helpers import asgi_client


def make_guest(tmp_path):
    return create_guest_app(GuestConfig(data_file=tmp_path / "guest_store.json", log_level="WARNING"))


def message(message_id="m1", code="K7M2Q", reservation_id="R123", attempt=1):
    return {
        "messageId": message_id,
        "deliveryId": "d1",
        "confirmationCode": code,
        "reservationId": reservation_id,
        "attempt": attempt,
    }


async def _post_message(client, **kwargs):
    return await client.post("/messages", json=message(**kwargs))


def test_inbox_dedupes_by_message_id_and_by_code(tmp_path):
    async def scenario():
        async with asgi_client(make_guest(tmp_path)) as client:
            assert (await client.get("/inbox")).json() == {"count": 0, "messages": []}
            first = await _post_message(client)
            assert first.status_code == 200 and first.json() == {"received": True, "duplicate": False}
            again = await _post_message(client, attempt=2)
            assert again.json() == {"received": True, "duplicate": True}
            new_id_same_code = await _post_message(client, message_id="m2", code="K7M2Q")
            assert new_id_same_code.json() == {"received": True, "duplicate": True}
            inbox = (await client.get("/inbox")).json()
            assert inbox["count"] == 1
            entry = inbox["messages"][0]
            assert set(entry) == {"messageId", "deliveryId", "confirmationCode", "reservationId", "receivedAt", "duplicateDeliveries"}
            assert entry["confirmationCode"] == "K7M2Q"
            assert entry["duplicateDeliveries"] == 2

    asyncio.run(scenario())


def test_fault_switches_offline_persist_and_reset(tmp_path):
    async def scenario():
        async with asgi_client(make_guest(tmp_path)) as client:
            switched = await client.post("/simulate", json={"offline": True})
            assert switched.status_code == 200
            assert switched.json() == {"simulate": {"offline": True, "dropAck": False, "ackDelayMs": 0}}
            offline = await _post_message(client)
            assert offline.status_code == 503 and offline.json() == {"detail": "Guest device offline"}
            assert (await client.get("/inbox")).json()["count"] == 0

            partial = await client.post("/simulate", json={"offline": False, "ackDelayMs": 250})
            assert partial.json()["simulate"] == {"offline": False, "dropAck": False, "ackDelayMs": 250}
            invalid = await client.post("/simulate", json={"ackDelayMs": -1})
            assert invalid.status_code == 422
            await _post_message(client)
            reset = await client.post("/reset")
            assert reset.json() == {"reset": True, "inboxCount": 0, "simulate": {"offline": False, "dropAck": False, "ackDelayMs": 0}}
            assert (await client.get("/inbox")).json()["count"] == 0

    asyncio.run(scenario())


def test_fault_switches_survive_guest_restart(tmp_path):
    async def scenario():
        async with asgi_client(make_guest(tmp_path)) as client:
            await client.post("/simulate", json={"dropAck": True})
            await _post_message(client)
        async with asgi_client(make_guest(tmp_path)) as client:
            health = (await client.get("/health")).json()
            assert health["simulate"]["dropAck"] is True
            assert health["inboxCount"] == 1

    asyncio.run(scenario())


def test_cors_allows_the_local_ui_origin(tmp_path):
    async def scenario():
        async with asgi_client(make_guest(tmp_path)) as client:
            origin = "http://127.0.0.1:3000"
            simple = await client.get("/inbox", headers={"Origin": origin})
            assert simple.headers.get("access-control-allow-origin") == origin
            preflight = await client.options(
                "/simulate",
                headers={"Origin": origin, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"},
            )
            assert preflight.status_code == 200
            assert preflight.headers.get("access-control-allow-origin") == origin
            foreign = await client.get("/inbox", headers={"Origin": "http://evil.example"})
            assert "access-control-allow-origin" not in foreign.headers

    asyncio.run(scenario())


def test_guest_openapi_document(tmp_path):
    async def scenario():
        async with asgi_client(make_guest(tmp_path)) as client:
            spec = (await client.get("/openapi.json")).json()
            assert set(spec["paths"]) == {"/messages", "/inbox", "/simulate", "/reset", "/health"}
            assert spec["paths"]["/messages"]["post"]["summary"]
            assert spec["components"]["schemas"]["Message"]["examples"]
            assert set(spec["components"]["schemas"]["SimulateState"]["properties"]) == {"offline", "dropAck", "ackDelayMs"}

    asyncio.run(scenario())


def test_guest_docs_is_served_from_local_assets(tmp_path):
    async def scenario():
        async with asgi_client(make_guest(tmp_path)) as client:
            docs = await client.get("/docs")
            assert docs.status_code == 200
            assert "/ui/vendor/swagger-ui/swagger-ui-bundle.js" in docs.text
            assert "cdn.jsdelivr.net" not in docs.text
            assert (await client.get("/redoc")).status_code == 404
            css = await client.get("/ui/vendor/swagger-ui/swagger-ui.css")
            assert css.status_code == 200 and len(css.content) > 50_000
            # the venue directory is not exposed on the guest port, only the vendor dir
            assert (await client.get("/ui/index.html")).status_code == 404

    asyncio.run(scenario())
