# 0003 · One API process, one in-process asyncio lock

All state lives in one process, so the lock only has to be in-process. Running several
API replicas would need a shared lock and a shared lease owner.

`asyncio.Lock` held around each read-modify-write in `JsonFileStore.mutate()`; copy-on-write
so a failed write leaves memory and disk untouched. Run with `--workers 1`.

Throughput is bounded by one event loop; correctness for multi-process needs a DB or file
lock (documented limitation, not hidden).

_Status: accepted · 2026-12-30_
