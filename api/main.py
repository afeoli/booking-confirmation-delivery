"""Booking API: routes, lifespan, worker startup.

Run with a single worker process:
    uvicorn api.main:app --host 127.0.0.1 --port 3000 --workers 1
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response

from .codes import CodeAllocationError, is_valid_code
from .config import Config, load_config
from .errors import Conflict, NotFound
from .logsetup import setup_logging
from .models import (
    AckRequest,
    AckResponse,
    BookingAccepted,
    BookingDetails,
    BookingRequest,
    HealthResponse,
)
from .service import (
    acknowledge,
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

    app = FastAPI(
        title="Pentice Booking Confirmation Delivery",
        version="1.0.0",
        lifespan=lifespan,
    )

    @app.post("/bookings", response_model=BookingAccepted, response_model_exclude_none=True)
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

    @app.get("/health", response_model=HealthResponse)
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

    @app.post("/confirmations/{code}/ack", response_model=AckResponse)
    async def acknowledge_route(code: str, body: AckRequest, request: Request) -> AckResponse:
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

    # Declared last so /health and /confirmations/... are never captured by /{code}.
    @app.get("/{code}", response_model=BookingDetails)
    async def get_booking(code: str, request: Request) -> BookingDetails:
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

    return app


app = create_app()


if __name__ == "__main__":
    settings = load_config()
    uvicorn.run("api.main:app", host="127.0.0.1", port=settings.port, workers=1, log_level="info")
