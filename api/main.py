"""Booking API: routes, lifespan, worker startup.

Run with a single worker process:
    uvicorn api.main:app --host 127.0.0.1 --port 3000 --workers 1
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi import Path as PathParam
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from .codes import CodeAllocationError, is_valid_code
from .config import Config, load_config
from .errors import Conflict, NotFound
from .logsetup import setup_logging
from .offline_docs import offline_swagger_ui_available, register_offline_swagger_ui
from .models import (
    AckRequest,
    AckResponse,
    BookingAccepted,
    BookingDetails,
    BookingListResponse,
    BookingRequest,
    BookingSummary,
    HealthResponse,
    OperatorBookingDetail,
)
from .service import (
    acknowledge,
    booking_operator_view,
    booking_summary,
    create_booking,
    ensure_state_shape,
    parse_iso,
    summarize,
    to_iso,
    utcnow,
)
from .store import JsonFileStore
from .worker import delivery_loop

log = logging.getLogger("pentice.api")

UI_DIR = Path(__file__).resolve().parent.parent / "ui"

OPENAPI_TAGS = [
    {
        "name": "Bookings",
        "description": "Create a booking and read bookings back by confirmation code or reservation id.",
    },
    {
        "name": "Delivery",
        "description": "The guest's acknowledgement: the only event that ends retries and marks a delivery DELIVERED.",
    },
    {
        "name": "Ops",
        "description": "Liveness and counters for demos and tests.",
    },
]

API_DESCRIPTION = (
    "A booking creates a random 5-character confirmation code that is persisted with the booking "
    "and delivered out-of-band to a simulated guest device. The guest acknowledges receipt; until it "
    "does, a background worker retries the same stable messageId. No database: one JSON file, atomic "
    "replace, async reads/writes."
)


def initial_state() -> dict:
    return {"version": 1, "bookings": {}, "codes": {}}


def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or load_config()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        setup_logging(cfg.log_level)
        store = await JsonFileStore.load(cfg.data_file, initial_state(), 1, ensure_state_shape)
        stop_event = asyncio.Event()
        status = {"workerId": None, "lastTickAt": None, "running": False}
        client = httpx.AsyncClient()
        worker_task: asyncio.Task | None = None
        if cfg.worker_enabled:
            worker_task = asyncio.create_task(
                delivery_loop(store, client, cfg, stop_event, status)
            )
            status["running"] = True
        else:
            log.info("worker_disabled_by_config")
        app.state.store = store
        app.state.config = cfg
        app.state.worker_status = status
        log.info(
            "api_started data_file=%s guest_url=%s worker_enabled=%s",
            cfg.data_file,
            cfg.guest_url,
            cfg.worker_enabled,
        )
        try:
            yield
        finally:
            stop_event.set()
            if worker_task is not None:
                try:
                    await asyncio.wait_for(worker_task, timeout=5)
                except asyncio.TimeoutError:
                    worker_task.cancel()
            status["running"] = False
            await client.aclose()
            log.info("api_stopped")

    # /docs is served from vendored swagger-ui assets when present (works offline);
    # otherwise FastAPI's default CDN-backed docs page is kept. /redoc is disabled so no
    # page depends on a CDN.
    local_docs = offline_swagger_ui_available(UI_DIR)
    app = FastAPI(
        title="Pentice Booking Confirmation Delivery",
        version="1.0.0",
        description=API_DESCRIPTION,
        openapi_tags=OPENAPI_TAGS,
        docs_url=None if local_docs else "/docs",
        redoc_url=None,
        lifespan=lifespan,
    )
    if local_docs:
        # Registered before GET /{code}: the catch-all would otherwise answer /docs with 404.
        register_offline_swagger_ui(app)

    @app.post(
        "/bookings",
        response_model=BookingAccepted,
        response_model_exclude_none=True,
        status_code=202,
        tags=["Bookings"],
        summary="Create a booking",
        description=(
            "Validate the request, generate a unique 5-character code and persist the booking, the "
            "code index entry and a PENDING delivery in one atomic write. The confirmation code is "
            "never returned here — the worker delivers it to the guest out of band. A repeated POST "
            "with the same reservationId and guest returns the existing booking (200, "
            "idempotentReplay=true); the same id with a different guest returns 409."
        ),
        response_description="Booking accepted; delivery is pending out-of-band.",
        responses={
            200: {
                "model": BookingAccepted,
                "description": "Idempotent replay: same reservationId and guest, no new code or delivery.",
            },
            409: {"description": "reservationId already exists with a different guest."},
            503: {"description": "Could not allocate a unique confirmation code."},
        },
    )
    async def create_booking_route(
        body: BookingRequest, request: Request, response: Response
    ) -> BookingAccepted:
        store = request.app.state.store
        now = utcnow()

        def mutate(state: dict):
            return create_booking(state, body.reservationId, body.guest, now)

        try:
            booking, replay = await store.mutate(mutate)
        except Conflict as exc:
            log.info("booking_conflict reservationId=%s reason=%s", body.reservationId, exc)
            raise HTTPException(status_code=409, detail=str(exc))
        except CodeAllocationError as exc:
            log.error("code_allocation_failed reservationId=%s error=%s", body.reservationId, exc)
            raise HTTPException(status_code=503, detail="Could not allocate a unique confirmation code")

        delivery = booking["delivery"]
        log.info(
            "booking_%s reservationId=%s confirmationCode=%s deliveryId=%s messageId=%s",
            "replayed" if replay else "created",
            booking["reservationId"],
            booking["confirmationCode"],
            delivery["deliveryId"],
            delivery["messageId"],
        )
        response.status_code = 200 if replay else 202
        return BookingAccepted(
            reservationId=booking["reservationId"],
            status="delivered" if delivery["status"] == "DELIVERED" else "pending_delivery",
            deliveryId=delivery["deliveryId"],
            idempotentReplay=True if replay else None,
        )

    @app.get(
        "/bookings",
        response_model=BookingListResponse,
        tags=["Bookings"],
        summary="List bookings (operator view)",
        description=(
            "Every persisted booking with its current delivery status, attempt count and last "
            "transport error. This is what the simulator UI polls; it is an operator view, not "
            "part of the guest-facing contract."
        ),
    )
    async def list_bookings(request: Request) -> BookingListResponse:
        state = await request.app.state.store.read()
        summaries = sorted(
            (booking_summary(booking) for booking in state["bookings"].values()),
            key=lambda item: item["createdAt"],
        )
        return BookingListResponse(
            count=len(summaries), bookings=[BookingSummary(**item) for item in summaries]
        )

    @app.get(
        "/bookings/{reservationId}",
        response_model=OperatorBookingDetail,
        tags=["Bookings"],
        summary="Booking + delivery record (operator view)",
        description=(
            "One booking with its complete durable delivery record: messageId, lease, attempts, "
            "nextAttemptAt, ackedAt and lastError. Useful for explaining retries and crash recovery."
        ),
        responses={404: {"description": "reservationId not found."}},
    )
    async def get_booking_by_reservation(
        request: Request,
        reservationId: str = PathParam(
            description="Reservation identifier supplied at creation", examples=["R123"]
        ),
    ) -> OperatorBookingDetail:
        state = await request.app.state.store.read()
        booking = state["bookings"].get(reservationId)
        if booking is None:
            raise HTTPException(status_code=404, detail="Booking not found")
        return OperatorBookingDetail(**booking_operator_view(booking))

    @app.get(
        "/health",
        response_model=HealthResponse,
        tags=["Ops"],
        summary="Health and counters",
        description="Liveness plus booking/delivery counters, oldest pending age and the worker's last poll tick.",
    )
    async def health(request: Request) -> HealthResponse:
        state = await request.app.state.store.read()
        summary = summarize(state)
        oldest = summary["oldestUndeliveredCreatedAt"]
        age_ms = None
        if oldest is not None:
            age_ms = max(0, int((utcnow() - parse_iso(oldest)).total_seconds() * 1000))
        status = request.app.state.worker_status
        return HealthResponse(
            status="ok",
            bookings=summary["bookings"],
            pending=summary["pending"],
            inFlight=summary["inFlight"],
            delivered=summary["delivered"],
            oldestPendingAgeMs=age_ms,
            workerRunning=bool(status["running"]),
            workerLastTickAt=status["lastTickAt"],
        )

    @app.post(
        "/confirmations/{code}/ack",
        response_model=AckResponse,
        tags=["Delivery"],
        summary="Guest acknowledges a confirmation",
        description=(
            "Called by the guest device after it stored the confirmation. Only an ACK whose "
            "messageId matches the delivery's messageId marks it DELIVERED; a duplicate ACK is an "
            "idempotent 200 with alreadyDelivered=true. A mismatched messageId or reservationId "
            "returns 409."
        ),
        responses={
            404: {"description": "Unknown or malformed confirmation code."},
            409: {"description": "ACK does not match this confirmation (messageId / reservationId)."},
        },
    )
    async def acknowledge_route(
        body: AckRequest,
        request: Request,
        code: str = PathParam(
            description="5-character confirmation code, uppercase [A-Z0-9]{5}", examples=["K7M2Q"]
        ),
    ) -> AckResponse:
        if not is_valid_code(code):
            raise HTTPException(status_code=404, detail="Confirmation code not found")
        now = utcnow()

        def mutate(state: dict):
            return acknowledge(state, code, body.messageId, body.reservationId, body.ackId, now)

        try:
            result = await request.app.state.store.mutate(mutate)
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except Conflict as exc:
            log.info(
                "ack_conflict confirmationCode=%s messageId=%s reason=%s", code, body.messageId, exc
            )
            raise HTTPException(status_code=409, detail=str(exc))
        log.info(
            "ack_%s confirmationCode=%s reservationId=%s messageId=%s ackId=%s",
            "duplicate" if result["alreadyDelivered"] else "accepted",
            code,
            body.reservationId,
            body.messageId,
            body.ackId,
        )
        return AckResponse(
            confirmationCode=code,
            deliveryStatus="DELIVERED",
            alreadyDelivered=result["alreadyDelivered"],
        )

    # Declared last so /health, /bookings and /confirmations/... are never captured by /{code}.
    @app.get(
        "/{code}",
        response_model=BookingDetails,
        tags=["Bookings"],
        summary="Resolve a confirmation code",
        description=(
            "Resolve the 5-character confirmation code to the booking it belongs to. Codes are "
            "case-sensitive [A-Z0-9]{5}; unknown or malformed codes return 404."
        ),
        responses={404: {"description": "Confirmation code not found."}},
    )
    async def get_booking(
        request: Request,
        code: str = PathParam(
            description="5-character confirmation code, uppercase [A-Z0-9]{5}", examples=["K7M2Q"]
        ),
    ) -> BookingDetails:
        if not is_valid_code(code):
            raise HTTPException(status_code=404, detail="Confirmation code not found")
        state = await request.app.state.store.read()
        reservation_id = state["codes"].get(code)
        if reservation_id is None:
            raise HTTPException(status_code=404, detail="Confirmation code not found")
        booking = state["bookings"][reservation_id]
        return BookingDetails(
            reservationId=booking["reservationId"],
            guest=booking["guest"],
            confirmationCode=booking["confirmationCode"],
            createdAt=booking["createdAt"],
            deliveryStatus=booking["delivery"]["status"],
        )

    if UI_DIR.is_dir():
        app.mount("/ui", StaticFiles(directory=UI_DIR, html=True), name="ui")

        @app.get("/", include_in_schema=False)
        async def root() -> RedirectResponse:
            return RedirectResponse(url="/ui/")

    return app


app = create_app()


if __name__ == "__main__":
    settings = load_config()
    uvicorn.run("api.main:app", host="127.0.0.1", port=settings.port, workers=1, log_level="info")
