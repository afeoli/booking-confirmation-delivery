# 0013 · Cap the attempt log; compute needsAttention on read

Operators need to see what each attempt did and which deliveries are stuck, without
turning the delivery record into an unbounded log or keeping a stored flag in sync with
`attempts`.

Each send outcome appends `{attempt, outcome, at, error}` to `attemptLog`, trimmed to the
last `ATTEMPT_LOG_LIMIT` (25). `needsAttention` is computed when summaries are built:
undelivered and `attempts >= ATTENTION_AFTER_ATTEMPTS` (8); crossing the threshold logs one
ERROR line (`delivery_needs_attention`), retries never stop.

Old attempts are dropped from the log; recomputing the flag on each read is trivial at this
scale. No stored flag means no migration and no stale state.

_Status: accepted · 2026-12-30_
