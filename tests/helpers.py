"""Shared test helpers: ASGI client, real uvicorn servers, polling waits."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import socket
import time

import httpx
import uvicorn


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.asynccontextmanager
async def asgi_client(app, base_url: str = "http://test"):
    """Run the app's lifespan and talk to it over ASGI transport (no sockets)."""
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
            yield client


async def start_uvicorn(app, port: int):
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", access_log=False, lifespan="on"
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(1000):
        if server.started:
            return server, task
        if task.done():
            break
        await asyncio.sleep(0.01)
    raise RuntimeError(f"uvicorn did not start on port {port}")


async def stop_uvicorn(server, task) -> None:
    server.should_exit = True
    await task


async def wait_until(predicate, timeout: float = 5.0, interval: float = 0.02, what: str = "condition"):
    """Poll ``predicate`` (sync or async) until truthy, else fail with context."""
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            result = predicate()
            if inspect.isawaitable(result):
                result = await result
            if result:
                return result
        except Exception as exc:  # noqa: BLE001 - reported on timeout
            last_error = exc
        await asyncio.sleep(interval)
    detail = f" (last error: {last_error!r})" if last_error is not None else ""
    raise AssertionError(f"timed out after {timeout}s waiting for {what}{detail}")
