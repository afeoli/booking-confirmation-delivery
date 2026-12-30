# 0006 · Lease claims, and fence the post-send update on the claimed attempt

Two things can go wrong while a send is in flight: the process dies (the claim must expire
and be reclaimable), or the send outlives its lease and a second worker claims the same
delivery, after which the first worker returns late and must not clear the new lease.

A claim sets `IN_FLIGHT`, increments `attempts`, sets `leaseUntil = now + LEASE_MS` and a
`leaseOwner`; an expired lease is claimable. After the HTTP call, the update checks
`record["attempts"] == claimed_attempt` and returns `stale_attempt` without touching
anything if a newer claim exists; `already_delivered` if an ACK got there first.

At-least-once duplicates are possible (the guest dedupes); the fence adds one compare and
two tests (`test_stale_attempt_*`), and makes the race explicit instead of latent.

_Status: accepted · 2026-12-30_
