"""Async JSON-file store: one lock, copy-on-write mutations, atomic replace.

The whole document lives in memory and on disk as one JSON file. Every mutation
runs under a single asyncio.Lock on a deep copy; the copy is written to a temp
file, fsynced, and os.replace()d over the live file before the in-memory state
is swapped. A crash therefore leaves either the old complete file or the new
complete file, never a half-written mix.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Callable


class StoreCorruptError(RuntimeError):
    """The store file exists but cannot be trusted; startup must fail fast."""


def write_atomic(path: Path, payload: str) -> None:
    """Write ``payload`` to a temp file in the same directory, fsync, replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp_path, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass
        raise


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class JsonFileStore:
    def __init__(self, path: Path, state: dict, version: int = 1) -> None:
        self.path = Path(path)
        self._state = state
        self._version = version
        self._lock = asyncio.Lock()

    @classmethod
    async def load(
        cls,
        path: str | Path,
        initial_state: dict,
        version: int = 1,
        validator: Callable[[dict], None] | None = None,
    ) -> "JsonFileStore":
        path = Path(path)
        if path.exists():
            raw = await asyncio.to_thread(_read_text, path)
            try:
                state = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise StoreCorruptError(
                    f"store file {path} is not valid JSON ({exc}); fix or remove it before starting"
                ) from exc
            if not isinstance(state, dict):
                raise StoreCorruptError(f"store file {path} must contain a JSON object")
            found = state.get("version")
            if found != version:
                raise StoreCorruptError(
                    f"store file {path} has schema version {found!r}, expected {version}"
                )
            if validator is not None:
                try:
                    validator(state)
                except StoreCorruptError as exc:
                    raise StoreCorruptError(
                        f"store file {path} has an unexpected shape: {exc}"
                    ) from exc
                except (KeyError, TypeError, AttributeError) as exc:
                    raise StoreCorruptError(f"store file {path} has an unexpected shape: {exc}") from exc
            return cls(path, state, version)

        store = cls(path, initial_state, version)
        await store.flush()
        return store

    async def read(self) -> dict:
        """Return a deep copy so callers cannot mutate the live state."""
        async with self._lock:
            return copy.deepcopy(self._state)

    async def mutate(self, fn: Callable[[dict], Any]) -> Any:
        """Run ``fn(candidate)`` under the lock and persist if the candidate changed.

        If ``fn`` raises, nothing is written and nothing changes in memory. If the
        candidate equals the current state (for example a claim that found nothing
        due, or an idempotent replay), the disk write is skipped.
        """
        async with self._lock:
            candidate = copy.deepcopy(self._state)
            result = fn(candidate)
            if candidate == self._state:
                return result
            await self._write(candidate)
            self._state = candidate
            return result

    async def flush(self) -> None:
        async with self._lock:
            await self._write(self._state)

    async def _write(self, state: dict) -> None:
        payload = json.dumps(state, ensure_ascii=False, indent=2)
        await asyncio.to_thread(write_atomic, self.path, payload)
