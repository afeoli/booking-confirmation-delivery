# 0014 · Operator retry is keyed by reservationId

An operator (or demo) wants to make a pending delivery due now instead of waiting out the
backoff, but must not disturb a send that is already in flight.

`POST /bookings/{reservationId}/retry` sets `nextAttemptAt` to now. If the lease is live it
is kept (the in-flight attempt will schedule the next one); an expired or absent lease is
cleared so the next poll can claim. 409 when already acknowledged, 404 when unknown.

The route sits under the operator surface and is guarded by `x-ops-key` when `OPS_API_KEY`
is set. It only moves a schedule; it never changes status or attempts.

_Status: accepted · 2026-12-30_
