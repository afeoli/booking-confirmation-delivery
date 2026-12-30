"""Unit tests for the async JSON file store: durability, atomicity, locking."""
import asyncio
import json

import pytest

from api.store import JsonFileStore, StoreCorruptError
from api import store as store_module

INITIAL = {"version": 1, "n": 0}


def bump(state):
    state["n"] += 1


async def load(path, initial=None, **kwargs):
    return await JsonFileStore.load(path, initial if initial is not None else {"version": 1, "n": 0}, 1, **kwargs)


def test_load_missing_file_creates_it(tmp_path):
    path = tmp_path / "store.json"

    async def scenario():
        store = await load(path)
        assert (await store.read()) == INITIAL
        return store

    asyncio.run(scenario())
    assert json.loads(path.read_text()) == INITIAL


def test_mutate_persists_and_reload_restores(tmp_path):
    path = tmp_path / "store.json"

    async def scenario():
        store = await load(path)
        await store.mutate(bump)
        await store.mutate(bump)
        reloaded = await load(path)
        return await store.read(), await reloaded.read()

    live, reloaded = asyncio.run(scenario())
    assert live == {"version": 1, "n": 2}
    assert reloaded == {"version": 1, "n": 2}


def test_read_returns_a_copy(tmp_path):
    async def scenario():
        store = await load(tmp_path / "store.json")
        snapshot = await store.read()
        snapshot["n"] = 99
        return await store.read()

    assert asyncio.run(scenario())["n"] == 0


def test_raised_mutation_changes_nothing(tmp_path):
    path = tmp_path / "store.json"

    async def scenario():
        store = await load(path)

        def fail(state):
            state["n"] = 7
            raise ValueError("conflict")

        with pytest.raises(ValueError):
            await store.mutate(fail)
        return await store.read(), json.loads(path.read_text())

    memory, disk = asyncio.run(scenario())
    assert memory["n"] == 0 and disk["n"] == 0


def test_noop_mutation_skips_disk_write(tmp_path, monkeypatch):
    calls = []
    real = store_module.write_atomic

    def counting(path, payload):
        calls.append(path)
        real(path, payload)

    monkeypatch.setattr(store_module, "write_atomic", counting)

    async def scenario():
        store = await load(tmp_path / "store.json")
        calls.clear()  # ignore the initial create
        return await store.mutate(lambda state: "nothing-to-do")

    assert asyncio.run(scenario()) == "nothing-to-do"
    assert calls == []


def test_failed_write_leaves_memory_and_disk_at_previous_state(tmp_path, monkeypatch):
    path = tmp_path / "store.json"

    async def scenario():
        store = await load(path)

        def boom(_path, _payload):
            raise OSError("disk full")

        monkeypatch.setattr(store_module, "write_atomic", boom)
        with pytest.raises(OSError):
            await store.mutate(bump)
        return await store.read()

    assert asyncio.run(scenario())["n"] == 0
    assert json.loads(path.read_text())["n"] == 0
    assert not list(tmp_path.glob("*.tmp"))  # temp file cleaned up


def test_file_is_always_valid_json_after_writes(tmp_path):
    path = tmp_path / "store.json"

    async def scenario():
        store = await load(path)
        for _ in range(20):
            await store.mutate(bump)

    asyncio.run(scenario())
    assert json.loads(path.read_text())["n"] == 20
    assert not list(tmp_path.glob(".*.tmp"))


@pytest.mark.parametrize(
    "payload",
    [b"{not json", b"[1, 2, 3]", b'{"n": 1}'],
    ids=["malformed", "not-an-object", "wrong-version"],
)
def test_corrupt_or_wrong_version_fails_fast(tmp_path, payload):
    path = tmp_path / "store.json"
    path.write_bytes(payload)
    with pytest.raises(StoreCorruptError) as excinfo:
        asyncio.run(load(path))
    assert str(path) in str(excinfo.value)


def test_validator_failure_fails_fast_with_path(tmp_path):
    path = tmp_path / "store.json"
    path.write_text('{"version": 1, "items": "not-a-list"}')

    def validator(state):
        if not isinstance(state["items"], list):
            raise StoreCorruptError("items must be a list")

    with pytest.raises(StoreCorruptError) as excinfo:
        asyncio.run(load(path, validator=validator))
    assert str(path) in str(excinfo.value)


def test_concurrent_mutations_do_not_lose_updates(tmp_path):
    path = tmp_path / "store.json"

    async def scenario():
        store = await load(path)
        await asyncio.gather(*[store.mutate(bump) for _ in range(100)])
        return await store.read()

    assert asyncio.run(scenario())["n"] == 100
    assert json.loads(path.read_text())["n"] == 100
