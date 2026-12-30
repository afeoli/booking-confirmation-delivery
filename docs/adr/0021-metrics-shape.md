# 0021 · Metrics: nearest-rank percentiles and fixed attempt buckets

The operator needs a quick numeric snapshot of delivery health, without introducing
Prometheus, in-memory histograms, or an SDK.

`/metrics` returns counts, attempts buckets `1 / 2-5 / 6-20 / 21+`, nearest-rank p50/p95/p99
of `ackedAt - createdAt` from the store, the number of retained attemptLog entries, and
per-process worker counters (ticks, transport failures). Everything except the worker
counters is computed from the store on request.

Percentiles are exact but O(n) over the store; the buckets are coarse on purpose; there is
no alert transport — the single `delivery_needs_attention` ERROR log line and `needsAttention`
on the operator views are the signal.

_Status: accepted · 2026-12-30_
