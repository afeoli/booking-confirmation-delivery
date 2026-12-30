"""HTTP contract tests for the booking API (worker disabled, ASGI transport)."""
import asyncio
import json
from dataclasses import replace

from api.config import Config
from api.main import create_app
from helpers import asgi_client


def make_cfg(tmp_path, **overrides):
    base = Config(
        data_file=tmp_path / "api_store.json",
        worker_enabled=False,
        guest_url="http://127.0.0.1:9",
        poll_ms=10,
        base_backoff_ms=10,
        max_backoff_ms=20,
        jitter_ms=0,
        ack_timeout_ms=20,
        lease_ms=200,
        log_level="WARNING",
    )
    return replace(base, **overrides)


def store_json(tmp_path):
    return json.loads((tmp_path / "api_store.json").read_text())


def booking(reservation_id="R1", guest="ana@example.com"):
    return {"reservationId": reservation_id, "guest": guest}


async def create(client, reservation_id="R1", guest="ana@example.com"):
    response = await client.post("/bookings", json=booking(reservation_id, guest))
    return response


def ack_payload(reservation_id, message_id, ack_id="ack-1"):
    return {"messageId": message_id, "reservationId": reservation_id, "ackId": ack_id}


def test_create_booking_returns_202_without_code(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            response = await create(client)
            assert response.status_code == 202
            body = response.json()
            assert set(body) == {"reservationId", "status", "deliveryId"}
            assert body["status"] == "pending_delivery"
            assert "confirmationCode" not in response.text

    asyncio.run(scenario())


def test_booking_is_persisted_with_code_and_pending_delivery(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            await create(client, "R123", "ana@example.com")
            state = store_json(tmp_path)
            assert list(state["bookings"]) == ["R123"]
            stored = state["bookings"]["R123"]
            code = stored["confirmationCode"]
            assert len(code) == 5 and code.isalnum()
            assert state["codes"] == {code: "R123"}
            assert stored["guest"] == "ana@example.com"
            assert stored["delivery"]["status"] == "PENDING"
            assert stored["delivery"]["attempts"] == 0
            assert stored["delivery"]["messageId"] != stored["delivery"]["deliveryId"]

    asyncio.run(scenario())


def test_get_by_code_returns_booking_details(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            await create(client, "R123", "ana@example.com")
            code = store_json(tmp_path)["bookings"]["R123"]["confirmationCode"]
            response = await client.get(f"/{code}")
            assert response.status_code == 200
            body = response.json()
            assert body == {
                "reservationId": "R123",
                "guest": "ana@example.com",
                "confirmationCode": code,
                "createdAt": store_json(tmp_path)["bookings"]["R123"]["createdAt"],
                "deliveryStatus": "PENDING",
            }

    asyncio.run(scenario())


def test_unknown_malformed_and_lowercase_codes_are_404(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            await create(client)
            code = store_json(tmp_path)["bookings"]["R1"]["confirmationCode"]
            assert (await client.get("/ZZZZZ")).status_code == 404
            assert (await client.get("/tools")).status_code == 404  # wrong shape, not /health
            assert (await client.get(code.lower())).status_code == 404  # case-sensitive
            body = (await client.get("/ZZZZZ")).json()
            assert body == {"detail": "Confirmation code not found"}

    asyncio.run(scenario())


def test_health_is_not_captured_by_code_route(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            response = await client.get("/health")
            assert response.status_code == 200
            body = response.json()
            assert body["status"] == "ok"
            assert body["bookings"] == 0 and body["workerRunning"] is False
            assert body["workerLastTickAt"] is None

    asyncio.run(scenario())


def test_validation_errors_are_422(tmp_path):
    bad_bodies = [
        {},
        {"reservationId": "R1"},
        {"guest": "ana@example.com"},
        {"reservationId": "", "guest": "ana@example.com"},
        {"reservationId": "   ", "guest": "ana@example.com"},
        {"reservationId": "R1", "guest": "  "},
        {"reservationId": "R" * 101, "guest": "ana@example.com"},
        {"reservationId": "R1", "guest": "g" * 255},
        {"reservationId": 12, "guest": "ana@example.com"},
    ]

    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            for body in bad_bodies:
                response = await client.post("/bookings", json=body)
                assert response.status_code == 422, body

    asyncio.run(scenario())


def test_inputs_are_trimmed(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            response = await create(client, "  R9  ", "  ana@example.com ")
            assert response.status_code == 202
            assert response.json()["reservationId"] == "R9"
            assert store_json(tmp_path)["bookings"]["R9"]["guest"] == "ana@example.com"

    asyncio.run(scenario())


def test_repeated_reservation_same_guest_is_200_replay_without_new_code(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            first = await create(client, "R123", "ana@example.com")
            state_before = store_json(tmp_path)
            second = await create(client, "R123", "ana@example.com")
            assert first.status_code == 202
            assert second.status_code == 200
            body = second.json()
            assert body["idempotentReplay"] is True
            assert body["deliveryId"] == first.json()["deliveryId"]
            state_after = store_json(tmp_path)
            assert state_after == state_before
            assert len(state_after["bookings"]) == 1
            assert len(state_after["codes"]) == 1

    asyncio.run(scenario())


def test_same_reservation_different_guest_is_409_and_untouched(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            await create(client, "R123", "ana@example.com")
            before = store_json(tmp_path)
            response = await create(client, "R123", "other@example.com")
            assert response.status_code == 409
            assert "different guest" in response.json()["detail"]
            assert store_json(tmp_path) == before

    asyncio.run(scenario())


def test_ack_marks_delivered_and_is_idempotent(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            await create(client, "R123", "ana@example.com")
            stored = store_json(tmp_path)["bookings"]["R123"]
            code = stored["confirmationCode"]
            message_id = stored["delivery"]["messageId"]

            response = await client.post(f"/confirmations/{code}/ack", json=ack_payload("R123", message_id))
            assert response.status_code == 200
            assert response.json() == {
                "confirmationCode": code,
                "deliveryStatus": "DELIVERED",
                "alreadyDelivered": False,
            }
            delivered = store_json(tmp_path)["bookings"]["R123"]["delivery"]
            assert delivered["status"] == "DELIVERED"
            assert delivered["ackedAt"] is not None
            assert delivered["ackId"] == "ack-1"
            assert delivered["leaseUntil"] is None and delivered["leaseOwner"] is None
            assert (await client.get(f"/{code}")).json()["deliveryStatus"] == "DELIVERED"

            # Duplicate ACK: 200, idempotent, ackedAt and ackId not overwritten.
            again = await client.post(
                f"/confirmations/{code}/ack", json=ack_payload("R123", message_id, ack_id="ack-2")
            )
            assert again.status_code == 200
            assert again.json()["alreadyDelivered"] is True
            after = store_json(tmp_path)["bookings"]["R123"]["delivery"]
            assert after["ackedAt"] == delivered["ackedAt"]
            assert after["ackId"] == "ack-1"

    asyncio.run(scenario())


def test_ack_rejections(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            await create(client, "R123", "ana@example.com")
            stored = store_json(tmp_path)["bookings"]["R123"]
            code = stored["confirmationCode"]
            message_id = stored["delivery"]["messageId"]

            assert (await client.post("/confirmations/ZZZZZ/ack", json=ack_payload("R123", message_id))).status_code == 404
            assert (await client.post("/confirmations/tools/ack", json=ack_payload("R123", message_id))).status_code == 404
            wrong_message = await client.post(f"/confirmations/{code}/ack", json=ack_payload("R123", "other-id"))
            assert wrong_message.status_code == 409
            wrong_reservation = await client.post(f"/confirmations/{code}/ack", json=ack_payload("R999", message_id))
            assert wrong_reservation.status_code == 409
            invalid_body = await client.post(f"/confirmations/{code}/ack", json={"messageId": message_id})
            assert invalid_body.status_code == 422
            assert store_json(tmp_path)["bookings"]["R123"]["delivery"]["status"] == "PENDING"

    asyncio.run(scenario())


def test_health_counts_reflect_delivery_state(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            await create(client, "R1")
            await create(client, "R2")
            health = (await client.get("/health")).json()
            assert health["bookings"] == 2 and health["pending"] == 2 and health["delivered"] == 0
            assert health["oldestPendingAgeMs"] is not None
            stored = store_json(tmp_path)["bookings"]["R1"]
            await client.post(
                f"/confirmations/{stored['confirmationCode']}/ack",
                json=ack_payload("R1", stored["delivery"]["messageId"]),
            )
            health = (await client.get("/health")).json()
            assert health["pending"] == 1 and health["delivered"] == 1 and health["inFlight"] == 0

    asyncio.run(scenario())


def test_concurrent_distinct_bookings_get_distinct_codes(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            responses = await asyncio.gather(
                *[create(client, f"R{i}", f"g{i}@example.com") for i in range(25)]
            )
            assert all(r.status_code == 202 for r in responses)
            state = store_json(tmp_path)
            assert len(state["bookings"]) == 25
            codes = {b["confirmationCode"] for b in state["bookings"].values()}
            assert len(codes) == 25
            assert all(state["codes"][code] == rid for rid, booking in state["bookings"].items() for code in [booking["confirmationCode"]])
            assert len(state["codes"]) == 25

    asyncio.run(scenario())


def test_concurrent_same_reservation_creates_one_booking(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            responses = await asyncio.gather(*[create(client, "R1", "ana@example.com") for _ in range(10)])
            statuses = sorted(r.status_code for r in responses)
            assert statuses == [200] * 9 + [202]
            delivery_ids = {r.json()["deliveryId"] for r in responses}
            assert len(delivery_ids) == 1
            state = store_json(tmp_path)
            assert len(state["bookings"]) == 1 and len(state["codes"]) == 1
            assert state["bookings"]["R1"]["delivery"]["attempts"] == 0

    asyncio.run(scenario())


def test_corrupt_store_file_fails_startup(tmp_path):
    (tmp_path / "api_store.json").write_text("{broken")
    app = create_app(make_cfg(tmp_path))
    try:
        asyncio.run(create_and_hit(app))
    except Exception as exc:  # noqa: BLE001
        assert "not valid JSON" in str(exc)
    else:
        raise AssertionError("startup should have failed on a corrupt store file")


async def create_and_hit(app):
    async with asgi_client(app) as client:
        await client.get("/health")


def test_list_bookings_and_operator_detail(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            await create(client, "R1", "ana@example.com")
            await create(client, "R2", "bob@example.com")
            listing = await client.get("/bookings")
            assert listing.status_code == 200
            body = listing.json()
            assert body["count"] == 2
            assert [item["reservationId"] for item in body["bookings"]] == ["R1", "R2"]
            item = body["bookings"][0]
            assert set(item) == {
                "reservationId", "guest", "confirmationCode", "createdAt",
                "deliveryStatus", "attempts", "lastError",
            }
            assert item["deliveryStatus"] == "PENDING" and item["attempts"] == 0 and item["lastError"] is None

            detail = await client.get("/bookings/R1")
            assert detail.status_code == 200
            payload = detail.json()
            stored = store_json(tmp_path)["bookings"]["R1"]
            assert payload["reservationId"] == "R1"
            assert payload["confirmationCode"] == stored["confirmationCode"]
            assert payload["delivery"] == stored["delivery"]
            assert set(payload["delivery"]) == {
                "deliveryId", "messageId", "status", "attempts", "nextAttemptAt", "leaseUntil",
                "leaseOwner", "ackedAt", "ackId", "lastError",
            }
            missing = await client.get("/bookings/NOPE")
            assert missing.status_code == 404
            assert missing.json() == {"detail": "Booking not found"}

    asyncio.run(scenario())


def test_ui_pages_are_served_by_the_api(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            root = await client.get("/")
            assert root.status_code in (302, 307)
            assert root.headers["location"] == "/ui/"
            index = await client.get("/ui/")
            assert index.status_code == 200
            assert "Create booking" in index.text and "/docs" in index.text
            for asset in (
                "dom.js",
                "app.js",
                "style.css",
                "vendor/swagger-ui/swagger-ui-bundle.js",
                "vendor/swagger-ui/swagger-ui.css",
            ):
                response = await client.get(f"/ui/{asset}")
                assert response.status_code == 200, asset

    asyncio.run(scenario())


def test_docs_is_swagger_ui_served_from_local_assets(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            docs = await client.get("/docs")
            assert docs.status_code == 200
            html = docs.text
            assert "/ui/vendor/swagger-ui/swagger-ui-bundle.js" in html
            assert "/ui/vendor/swagger-ui/swagger-ui.css" in html
            assert "/openapi.json" in html
            assert "cdn.jsdelivr.net" not in html and "fastapi.tiangolo.com" not in html
            assert (await client.get("/redoc")).status_code == 404
            bundle = await client.get("/ui/vendor/swagger-ui/swagger-ui-bundle.js")
            assert bundle.status_code == 200 and len(bundle.content) > 100_000
            spec = (await client.get("/openapi.json")).json()
            assert "/docs" not in spec["paths"]  # docs route excluded from the document

    asyncio.run(scenario())


def test_offline_docs_helper_requires_both_assets(tmp_path):
    from api.offline_docs import offline_swagger_ui_available, swagger_asset_dir

    assert offline_swagger_ui_available(tmp_path) is False
    directory = swagger_asset_dir(tmp_path)
    directory.mkdir(parents=True)
    (directory / "swagger-ui-bundle.js").write_text("x")
    assert offline_swagger_ui_available(tmp_path) is False  # css still missing
    (directory / "swagger-ui.css").write_text("x")
    assert offline_swagger_ui_available(tmp_path) is True


def test_openapi_document_is_complete_and_tagged(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            spec = (await client.get("/openapi.json")).json()
            assert spec["openapi"].startswith("3.")
            paths = spec["paths"]
            assert set(paths) == {"/bookings", "/bookings/{reservationId}", "/confirmations/{code}/ack", "/health", "/{code}"}
            assert set(paths["/bookings"]) == {"post", "get"}
            assert [tag["name"] for tag in spec["tags"]] == ["Bookings", "Delivery", "Ops"]
            for path, item in paths.items():
                for method, op in item.items():
                    assert op.get("summary"), (method, path)
                    assert isinstance(op.get("description", ""), str)
                    assert op.get("tags"), (method, path)
            post = paths["/bookings"]["post"]
            assert "202" in post["responses"] and "200" in post["responses"] and "409" in post["responses"]
            assert post["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith("/BookingRequest")
            schemas = spec["components"]["schemas"]
            for name in ("BookingRequest", "BookingAccepted", "BookingDetails", "AckRequest", "AckResponse", "BookingListResponse", "OperatorBookingDetail", "DeliveryRecord", "HealthResponse"):
                assert name in schemas, name
            assert schemas["BookingRequest"]["examples"] == [{"reservationId": "R123", "guest": "ana@example.com"}]
            code_param = paths["/{code}"]["get"]["parameters"][0]
            assert code_param["name"] == "code" and code_param["in"] == "path" and code_param["required"] is True

    asyncio.run(scenario())
