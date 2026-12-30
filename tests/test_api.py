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


def ack_payload(reservation_id, message_id, ack_id="ack-1", ack_secret=None):
    payload = {"messageId": message_id, "reservationId": reservation_id, "ackId": ack_id}
    if ack_secret is not None:
        payload["ackSecret"] = ack_secret
    return payload


def ack_secret_for(tmp_path, reservation_id):
    return store_json(tmp_path)["bookings"][reservation_id]["delivery"]["ackSecret"]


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


def test_unknown_and_malformed_codes_are_404_and_case_is_ignored(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            await create(client)
            code = store_json(tmp_path)["bookings"]["R1"]["confirmationCode"]
            assert (await client.get("/ZZZZZ")).status_code == 404
            assert (await client.get("/tools")).status_code == 404  # wrong shape, not /health
            assert (await client.get("/ab")).status_code == 404  # too short
            lower = await client.get(f"/{code.lower()}")
            assert lower.status_code == 200 and lower.json()["confirmationCode"] == code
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
            secret = stored["delivery"]["ackSecret"]

            response = await client.post(
                f"/confirmations/{code}/ack", json=ack_payload("R123", message_id, ack_secret=secret)
            )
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
                f"/confirmations/{code}/ack",
                json=ack_payload("R123", message_id, ack_id="ack-2", ack_secret=secret),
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
            secret = stored["delivery"]["ackSecret"]

            assert (await client.post("/confirmations/ZZZZZ/ack", json=ack_payload("R123", message_id, ack_secret=secret))).status_code == 404
            assert (await client.post("/confirmations/tools/ack", json=ack_payload("R123", message_id, ack_secret=secret))).status_code == 404
            wrong_secret = await client.post(
                f"/confirmations/{code}/ack", json=ack_payload("R123", message_id, ack_secret="0" * 64)
            )
            assert wrong_secret.status_code == 401
            assert wrong_secret.json() == {"detail": "Missing or invalid acknowledgement secret"}
            missing_secret = await client.post(f"/confirmations/{code}/ack", json=ack_payload("R123", message_id))
            assert missing_secret.status_code == 401
            wrong_message = await client.post(
                f"/confirmations/{code}/ack", json=ack_payload("R123", "other-id", ack_secret=secret)
            )
            assert wrong_message.status_code == 409
            wrong_message_lower = await client.post(
                f"/confirmations/{code.lower()}/ack", json=ack_payload("R123", "other-id", ack_secret=secret)
            )
            assert wrong_message_lower.status_code == 409  # lowercase path normalised, still mismatched messageId
            wrong_reservation = await client.post(
                f"/confirmations/{code}/ack", json=ack_payload("R999", message_id, ack_secret=secret)
            )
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
                json=ack_payload("R1", stored["delivery"]["messageId"], ack_secret=stored["delivery"]["ackSecret"]),
            )
            health = (await client.get("/health")).json()
            assert health["pending"] == 1 and health["delivered"] == 1 and health["inFlight"] == 0
            assert health["needsAttention"] == 0
            assert health["storeReadable"] is True and health["storeWritable"] is True
            assert health["workerHealthy"] is True  # worker disabled -> not unhealthy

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
                "deliveryStatus", "attempts", "lastError", "needsAttention",
            }
            assert item["deliveryStatus"] == "PENDING" and item["attempts"] == 0 and item["lastError"] is None
            assert item["needsAttention"] is False

            detail = await client.get("/bookings/R1")
            assert detail.status_code == 200
            payload = detail.json()
            stored = store_json(tmp_path)["bookings"]["R1"]
            assert payload["reservationId"] == "R1"
            assert payload["confirmationCode"] == stored["confirmationCode"]
            visible = {k: v for k, v in stored["delivery"].items() if k != "ackSecret"}
            assert payload["delivery"] == visible
            assert "ackSecret" not in payload["delivery"]  # the guest's secret stays out of the operator view
            assert set(payload["delivery"]) == {
                "deliveryId", "messageId", "status", "attempts", "attemptLog", "nextAttemptAt",
                "leaseUntil", "leaseOwner", "ackedAt", "ackId", "lastError",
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
            assert set(paths) == {
                "/bookings",
                "/bookings/{reservationId}",
                "/bookings/{reservationId}/retry",
                "/confirmations/{code}/ack",
                "/health",
                "/metrics",
                "/{code}",
            }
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
            for name in (
                "BookingRequest", "BookingAccepted", "BookingDetails", "AckRequest", "AckResponse",
                "BookingListResponse", "OperatorBookingDetail", "DeliveryRecord", "AttemptLogEntry",
                "RetryResponse", "MetricsResponse", "HealthResponse",
            ):
                assert name in schemas, name
            assert "ackSecret" in schemas["AckRequest"]["properties"]
            assert "attemptLog" in schemas["DeliveryRecord"]["properties"]
            # strict body validation is visible in the schema, not only in code
            assert schemas["BookingRequest"]["additionalProperties"] is False
            assert schemas["AckRequest"]["additionalProperties"] is False
            assert spec["paths"]["/bookings"]["get"].get("parameters") is None  # plain list, no filters
            assert schemas["BookingRequest"]["examples"] == [{"reservationId": "R123", "guest": "ana@example.com"}]
            code_param = paths["/{code}"]["get"]["parameters"][0]
            assert code_param["name"] == "code" and code_param["in"] == "path" and code_param["required"] is True

    asyncio.run(scenario())


def test_rate_limit_returns_429_with_retry_after(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path, rate_limit_per_minute=2))) as client:
            assert (await create(client, "R1")).status_code == 202
            assert (await create(client, "R2")).status_code == 202
            limited = await create(client, "R3")
            assert limited.status_code == 429
            assert limited.json() == {"detail": "Too many requests, slow down"}
            assert int(limited.headers["retry-after"]) >= 1
            # code lookups have their own bucket, so they still work
            code = store_json(tmp_path)["bookings"]["R1"]["confirmationCode"]
            assert (await client.get(f"/{code}")).status_code == 200

    asyncio.run(scenario())


def test_ops_key_guards_operator_routes(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path, ops_key="s3cret-ops"))) as client:
            await create(client, "R1")
            for path in ("/bookings", "/bookings/R1", "/metrics"):
                assert (await client.get(path)).status_code == 401
                assert (await client.get(path, headers={"x-ops-key": "wrong"})).status_code == 401
                assert (await client.get(path, headers={"x-ops-key": "s3cret-ops"})).status_code == 200
            assert (await client.post("/bookings/R1/retry")).status_code == 401
            allowed = {"x-ops-key": "s3cret-ops"}
            assert (await client.post("/bookings/R1/retry", headers=allowed)).status_code == 200
            # guest-facing routes and /health stay open
            code = store_json(tmp_path)["bookings"]["R1"]["confirmationCode"]
            assert (await client.get("/health")).status_code == 200
            assert (await client.get(f"/{code}")).status_code == 200

    asyncio.run(scenario())


def test_request_id_is_generated_or_echoed(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            first = await client.get("/health")
            second = await client.get("/health")
            assert first.headers.get("x-request-id")
            assert second.headers["x-request-id"] != first.headers["x-request-id"]
            echoed = await client.get("/health", headers={"x-request-id": "trace-abc-123"})
            assert echoed.headers["x-request-id"] == "trace-abc-123"

    asyncio.run(scenario())


def test_retry_endpoint_schedules_pending_delivery(tmp_path):
    async def scenario():
        app = create_app(make_cfg(tmp_path))
        async with asgi_client(app) as client:
            await create(client, "R1")
            far = "2999-01-01T00:00:00.000000Z"

            def move_to_future(state):
                delivery = state["bookings"]["R1"]["delivery"]
                delivery["nextAttemptAt"] = far
                delivery["leaseUntil"] = far
                delivery["leaseOwner"] = "worker-live"

            await app.state.store.mutate(move_to_future)
            response = await client.post("/bookings/R1/retry")
            assert response.status_code == 200
            body = response.json()
            assert body["scheduled"] is True and body["reservationId"] == "R1"
            assert body["nextAttemptAt"] != far
            delivery = store_json(tmp_path)["bookings"]["R1"]["delivery"]
            assert delivery["nextAttemptAt"] != far
            # a live lease is kept: a send is already in flight
            assert delivery["leaseUntil"] == far and delivery["leaseOwner"] == "worker-live"

            def expire_lease(state):
                record = state["bookings"]["R1"]["delivery"]
                record["nextAttemptAt"] = far
                record["leaseUntil"] = "2000-01-01T00:00:00.000000Z"
                record["leaseOwner"] = "worker-dead"

            await app.state.store.mutate(expire_lease)
            await client.post("/bookings/R1/retry")
            delivery = store_json(tmp_path)["bookings"]["R1"]["delivery"]
            assert delivery["leaseUntil"] is None and delivery["leaseOwner"] is None

            stored = store_json(tmp_path)["bookings"]["R1"]
            await client.post(
                f"/confirmations/{stored['confirmationCode']}/ack",
                json=ack_payload("R1", stored["delivery"]["messageId"], ack_secret=stored["delivery"]["ackSecret"]),
            )
            assert (await client.post("/bookings/R1/retry")).status_code == 409
            assert (await client.post("/bookings/NOPE/retry")).status_code == 404

    asyncio.run(scenario())


def test_metrics_snapshot_counts_and_percentiles(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            await create(client, "R1")
            await create(client, "R2")
            stored = store_json(tmp_path)["bookings"]["R1"]
            await client.post(
                f"/confirmations/{stored['confirmationCode']}/ack",
                json=ack_payload("R1", stored["delivery"]["messageId"], ack_secret=stored["delivery"]["ackSecret"]),
            )
            metrics = (await client.get("/metrics")).json()
            assert metrics["pending"] == 1 and metrics["delivered"] == 1 and metrics["inFlight"] == 0
            assert metrics["needsAttention"] == 0
            assert metrics["attempts"] == {"1": 2, "2-5": 0, "6-20": 0, "21+": 0}
            assert set(metrics["timeToAckMs"]) == {"p50", "p95", "p99"}
            assert metrics["timeToAckMs"]["p50"] is not None
            assert metrics["timeToAckMs"]["p50"] <= metrics["timeToAckMs"]["p95"] <= metrics["timeToAckMs"]["p99"]
            assert metrics["attemptLogEntries"] == 0
            assert metrics["workerTicks"] == 0 and metrics["transportFailures"] == 0

    asyncio.run(scenario())


def test_needs_attention_is_computed_from_attempts(tmp_path):
    async def scenario():
        app = create_app(make_cfg(tmp_path, attention_after_attempts=2))
        async with asgi_client(app) as client:
            await create(client, "R1")
            await create(client, "R2")

            def bump(state):
                state["bookings"]["R1"]["delivery"]["attempts"] = 2  # undelivered, at threshold
                state["bookings"]["R2"]["delivery"]["attempts"] = 9
                state["bookings"]["R2"]["delivery"]["status"] = "DELIVERED"

            await app.state.store.mutate(bump)
            listing = {
                item["reservationId"]: item
                for item in (await client.get("/bookings")).json()["bookings"]
            }
            assert listing["R1"]["needsAttention"] is True
            assert listing["R2"]["needsAttention"] is False  # delivered is never flagged
            assert (await client.get("/health")).json()["needsAttention"] == 1
            assert (await client.get("/metrics")).json()["needsAttention"] == 1

    asyncio.run(scenario())


def test_unknown_json_fields_are_rejected(tmp_path):
    async def scenario():
        async with asgi_client(create_app(make_cfg(tmp_path))) as client:
            posted = await client.post(
                "/bookings", json={"reservationId": "R1", "guest": "ana@example.com", "extra": 1}
            )
            assert posted.status_code == 422
            detail = posted.json()["detail"]
            assert any(err["type"] == "extra_forbidden" and err["loc"][-1] == "extra" for err in detail)
            assert store_json(tmp_path)["bookings"] == {}  # nothing persisted

            assert (await create(client, "R1")).status_code == 202
            stored = store_json(tmp_path)["bookings"]["R1"]
            acked = await client.post(
                f"/confirmations/{stored['confirmationCode']}/ack",
                json={
                    **ack_payload("R1", stored["delivery"]["messageId"], ack_secret=stored["delivery"]["ackSecret"]),
                    "extra": True,
                },
            )
            assert acked.status_code == 422

    asyncio.run(scenario())


def test_require_ops_key_fails_fast_and_locks_routes(tmp_path):
    import pytest

    with pytest.raises(RuntimeError, match="REQUIRE_OPS_KEY=1 requires OPS_API_KEY"):
        create_app(make_cfg(tmp_path, require_ops_key=True))

    async def scenario():
        cfg = make_cfg(tmp_path, require_ops_key=True, ops_key="k1")
        async with asgi_client(create_app(cfg)) as client:
            assert (await client.get("/bookings")).status_code == 401
            assert (await client.get("/bookings", headers={"x-ops-key": "k1"})).status_code == 200
            assert (await client.get("/health")).status_code == 200

    asyncio.run(scenario())
