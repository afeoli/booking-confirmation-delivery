# 0017 · Operator routes take an optional shared key via x-ops-key

Operator routes expose guest emails and let you trigger a retry. They should be lockable
without forcing a key into the one-command local demo.

If `OPS_API_KEY` is set, `GET /bookings`, `GET /bookings/{id}`, `POST /bookings/{id}/retry` and `GET /metrics` require
the `x-ops-key` header, compared
with `hmac.compare_digest`; a wrong or missing value is 401. Unset, they are open. `/health`
is always open. `REQUIRE_OPS_KEY=1` makes startup fail fast when the key is missing.

One shared secret, no roles, and the key is opt-in so it can be forgotten in a deployment;
the fail-fast flag exists for that reason.

_Status: accepted · 2026-12-30_
