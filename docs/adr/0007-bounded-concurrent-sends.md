# 0007 · Bound concurrent sends with a semaphore

One slow guest must not block every other due booking behind a serial loop, but unlimited
concurrency would open too many sockets at once.

The loop claims due deliveries and dispatches `deliver_once` tasks behind an
`asyncio.Semaphore(MAX_CONCURRENT_SENDS)` (default 8). The post-send update is already
fenced, so interleaving is safe.

More interleaving than a serial loop; bounded by config. `MAX_CONCURRENT_SENDS=1` reverts
to single-flight if ever wanted.

_Status: accepted · 2026-12-30_
