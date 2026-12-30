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

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request

from api.logsetup import setup_logging
from api.service import now_iso
from guest.config import GuestConfig, load_guest_config
from guest.models import Message, MessageReceipt, SimulateRequest
from guest.store import apply_simulate, load_guest_store, receive_message, reset_state

log = logging.getLogger("pentice.guest")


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

    app = FastAPI(
        title="Pentice Guest Device Simulator",
        version="1.0.0",
        lifespan=lifespan,
    )

    @app.post("/messages", response_model=MessageReceipt)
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
        return MessageReceipt(received=True, duplicate=result["duplicate"])

    @app.get("/inbox")
    async def inbox(request: Request) -> dict:
        state = await request.app.state.store.read()
        messages = sorted(state["inbox"], key=lambda entry: entry["receivedAt"])
        return {"count": len(messages), "messages": messages}

    @app.post("/simulate")
    async def simulate(body: SimulateRequest, request: Request) -> dict:
        patch = body.model_dump()
        settings = await request.app.state.store.mutate(lambda state: apply_simulate(state, patch))
        log.info("simulate_updated %s", settings)
        return {"simulate": settings}

    @app.post("/reset")
    async def reset(request: Request) -> dict:
        result = await request.app.state.store.mutate(reset_state)
        log.info("guest_reset %s", result)
        return {"reset": True, **result}

    @app.get("/health")
    async def health(request: Request) -> dict:
        state = await request.app.state.store.read()
        return {
            "status": "ok",
            "service": "guest-simulator",
            "inboxCount": len(state["inbox"]),
            "simulate": state["simulate"],
            "time": now_iso(),
        }

    return app


app = create_guest_app()


if __name__ == "__main__":
    settings = load_guest_config()
    uvicorn.run("guest.main:app", host="127.0.0.1", port=settings.port, log_level="info")
