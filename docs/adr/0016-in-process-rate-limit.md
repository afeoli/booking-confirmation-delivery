# 0016 · Per-IP rate limit in-process, two buckets, 429 with Retry-After

`POST /bookings` and `GET /{code}` should be protected against bursts and code enumeration,
without adding a dependency or a service for a single-process demo.

A sliding 60 s window per client IP (`api/ratelimit.py`), separate buckets for create and
lookup, `RATE_LIMIT_PER_MINUTE` (default 120, 0 disables); over the limit returns 429 with
`Retry-After`, before any body parsing or store access.

Per process only: resets on restart and is not shared between replicas. A reverse proxy or
a shared counter is the production step; the 429 contract is already in place.

_Status: accepted · 2026-12-30_
