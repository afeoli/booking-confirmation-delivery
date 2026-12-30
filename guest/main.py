"""Guest simulator: the guest's device.

It receives the out-of-band confirmation over HTTP, stores each confirmation
once, and sends an explicit ACK back to the booking API. Fault switches
(offline, dropAck, ackDelayMs) make network failures reproducible on demand.

Run: uvicorn guest.main:app --host 127.0.0.1 --port 3001
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from api.logsetup import setup_logging
from api.offline_docs import offline_swagger_ui_available, register_offline_swagger_ui
from api.service import now_iso
from guest.config import GuestConfig, load_guest_config
from guest.models import (
    GuestHealthResponse,
    InboxResponse,
    Message,
    MessageReceipt,
    ResetResponse,
    SimulateRequest,
    SimulateResponse,
    SimulateState,
)
from guest.store import apply_simulate, load_guest_store, receive_message, reset_state

log = logging.getLogger("pentice.guest")

UI_DIR = Path(__file__).resolve().parent.parent / "ui"

GUEST_DESCRIPTION = (
    "The guest's device: it receives the confirmation out of band, stores each confirmation once "
    "(dedupe by messageId, guard by confirmationCode) and sends an explicit ACK, carrying the "
    "ackSecret it was given, back to the booking API. Fault switches make offline / lost-ACK / "
    "lost-message / slow-ACK reproducible on demand."
)


async def send_ack(
    client: httpx.AsyncClient, cfg: GuestConfig, message: Message, delay_ms: int
) -> bool:
    """Best-effort ACK to the booking API. Failure is logged; the next retry re-ACKs."""
    if delay_ms:
        await asyncio.sleep(delay_ms / 1000.0)
    url = f"{cfg.api_url.rstrip('/')}/confirmations/{message.confirmationCode}/ack"
    payload = {
        "messageId": message.messageId,
        "reservationId": message.reservationId,
        "ackId": f"ack-{message.messageId}",
        "ackSecret": message.ackSecret,
    }
    try:
        response = await client.post(url, json=payload, timeout=cfg.ack_timeout_s)
        log.info(
            "ack_sent confirmationCode=%s messageId=%s status=%s",
            message.confirmationCode,
            message.messageId,
            response.status_code,
        )
        return response.status_code < 300
    except httpx.HTTPError as exc:
        log.warning(
            "ack_failed confirmationCode=%s messageId=%s error=%s",
            message.confirmationCode,
            message.messageId,
            f"{type(exc).__name__}: {exc}",
        )
        return False


def create_guest_app(cfg: GuestConfig | None = None) -> FastAPI:
    cfg = cfg or load_guest_config()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        setup_logging(cfg.log_level)
        store = await load_guest_store(cfg.data_file)
        client = httpx.AsyncClient()
        app.state.store = store
        app.state.config = cfg
        app.state.client = client
        app.state.ack_tasks = set()
        log.info("guest_started data_file=%s api_url=%s", cfg.data_file, cfg.api_url)
        try:
            yield
        finally:
            pending = list(app.state.ack_tasks)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            await client.aclose()
            log.info("guest_stopped")

    local_docs = offline_swagger_ui_available(UI_DIR)
    app = FastAPI(
        title="Pentice Guest Device Simulator",
        version="1.0.0",
        description=GUEST_DESCRIPTION,
        openapi_tags=[
            {"name": "Guest device", "description": "Delivery inbox, ACK behaviour and fault switches."},
        ],
        docs_url=None if local_docs else "/docs",
        redoc_url=None,
        lifespan=lifespan,
    )
    if local_docs:
        register_offline_swagger_ui(app)
        # The guest process serves the vendored swagger assets itself (only the vendor dir).
        app.mount("/ui/vendor", StaticFiles(directory=UI_DIR / "vendor"), name="swagger-ui-vendor")
    # The simulator UI and the API docs page (served from the API origin) call this service
    # directly, so allow localhost origins.
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^http://(127\.0\.0\.1|localhost)(:\d+)?$",
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.post(
        "/messages",
        response_model=MessageReceipt,
        tags=["Guest device"],
        summary="Receive a confirmation delivery",
        description=(
            "Store the confirmation once and return 200 immediately; the ACK is sent afterwards from "
            "a background task (never awaited here). While offline=true the guest returns 503 and "
            "stores nothing; while dropMessage=true it answers 200 with dropped=true and stores "
            "nothing (a message lost after a 200). A 200 is not the ACK: only the separate ACK call "
            "ends retries."
        ),
        responses={503: {"description": "Guest device offline; nothing stored."}},
    )
    async def receive(message: Message, request: Request) -> MessageReceipt:
        store = request.app.state.store
        settings = (await store.read())["simulate"]
        if settings["offline"]:
            log.info(
                "message_rejected_offline confirmationCode=%s messageId=%s",
                message.confirmationCode,
                message.messageId,
            )
            raise HTTPException(status_code=503, detail="Guest device offline")
        if settings["dropMessage"]:
            log.info(
                "message_dropped_by_fault_switch confirmationCode=%s messageId=%s",
                message.confirmationCode,
                message.messageId,
            )
            return MessageReceipt(received=True, duplicate=False, dropped=True)
        result = await store.mutate(lambda state: receive_message(state, message.model_dump()))
        log.info(
            "message_received confirmationCode=%s messageId=%s attempt=%s duplicate=%s inboxCount=%s",
            message.confirmationCode,
            message.messageId,
            message.attempt,
            result["duplicate"],
            result["inboxCount"],
        )
        if settings["dropAck"]:
            log.info("ack_dropped_by_fault_switch messageId=%s", message.messageId)
        else:
            # Send the ACK after the 200: never await it here. An awaited ACK makes the
            # /messages latency include the guest's own callback, so ackDelayMs would
            # delay the delivery response and look like a send timeout to the worker.
            task = asyncio.create_task(
                send_ack(
                    request.app.state.client,
                    request.app.state.config,
                    message,
                    settings["ackDelayMs"],
                )
            )
            tasks = request.app.state.ack_tasks
            tasks.add(task)

            def ack_done(done: asyncio.Task, _tasks=tasks) -> None:
                _tasks.discard(done)
                if not done.cancelled() and done.exception() is not None:
                    log.error("ack_task_failed error=%r", done.exception())

            task.add_done_callback(ack_done)
        return MessageReceipt(received=True, duplicate=result["duplicate"], dropped=False)

    @app.get(
        "/inbox",
        response_model=InboxResponse,
        tags=["Guest device"],
        summary="What the guest has received",
        description=(
            "One entry per confirmation, sorted by receipt time. duplicateDeliveries counts retries "
            "that arrived with the same messageId and were acknowledged without being stored again."
        ),
    )
    async def inbox(request: Request) -> InboxResponse:
        state = await request.app.state.store.read()
        messages = sorted(state["inbox"], key=lambda entry: entry["receivedAt"])
        return InboxResponse(count=len(messages), messages=messages)

    @app.post(
        "/simulate",
        response_model=SimulateResponse,
        tags=["Guest device"],
        summary="Set fault switches",
        description=(
            "Partial update of the fault switches (offline, dropAck, dropMessage, ackDelayMs). Switches persist "
            "in the guest JSON file and survive a restart."
        ),
    )
    async def simulate(body: SimulateRequest, request: Request) -> SimulateResponse:
        patch = body.model_dump()
        settings = await request.app.state.store.mutate(lambda state: apply_simulate(state, patch))
        log.info("simulate_updated %s", settings)
        return SimulateResponse(simulate=SimulateState(**settings))

    @app.post(
        "/reset",
        response_model=ResetResponse,
        tags=["Guest device"],
        summary="Clear inbox, dedupe map and fault switches",
        description="Useful between demo scenarios.",
    )
    async def reset(request: Request) -> ResetResponse:
        result = await request.app.state.store.mutate(reset_state)
        log.info("guest_reset %s", result)
        return ResetResponse(reset=True, inboxCount=result["inboxCount"], simulate=SimulateState(**result["simulate"]))

    @app.get(
        "/health",
        response_model=GuestHealthResponse,
        tags=["Guest device"],
        summary="Health, inbox count and current switches",
    )
    async def health(request: Request) -> GuestHealthResponse:
        state = await request.app.state.store.read()
        return GuestHealthResponse(
            status="ok",
            service="guest-simulator",
            inboxCount=len(state["inbox"]),
            simulate=SimulateState(**state["simulate"]),
            time=now_iso(),
        )

    return app


app = create_guest_app()


if __name__ == "__main__":
    settings = load_guest_config()
    uvicorn.run("guest.main:app", host="127.0.0.1", port=settings.port, log_level="info")
