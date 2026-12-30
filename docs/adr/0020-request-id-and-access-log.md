# 0020 · Every response carries x-request-id and every request logs one line

When something fails, the first question is which request it was, and the apps had
structured event logs but no request-level correlation.

A small HTTP middleware reads `x-request-id` or generates one (`uuid4().hex[:16]`), sets
it on the response, and logs one `http_request` line per request with method, path, status,
durationMs and the id. Asset requests under `/ui/` get the header but skip the log line.

If a caller sends `x-request-id`, that value is trusted as an identifier; it is only
correlation metadata, never used for routing. No tracing backend is wired.

_Status: accepted · 2026-12-30_
