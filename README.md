# Pentice — Booking Confirmation Delivery

A booking creates a random 5-character confirmation code, persisted with the booking and delivered to the guest **out-of-band** (never in the `POST /bookings` response). The guest's device acknowledges receipt; until it does, the server retries the same message. A guest never receives the same confirmation twice. No database — one JSON file per process, async reads/writes.

Two small FastAPI processes that talk only over HTTP:

| Process | Port | Owns |
| --- | --- | --- |
| `api` — booking API + delivery worker | 3000 | bookings, code index, delivery outbox, retries |
| `guest` — simulated guest device | 3001 | inbox with dedupe, ACK sender, fault switches |

Stopping the guest process is a real offline device, not a flag. A one-page map is in `docs/architecture.svg`; decision notes are in `docs/adr/`.

## HOW TO RUN

Needs Python 3.11+ (tested on 3.14.9 and 3.13.18) and nothing else — no database, no external service.

```bash
cd pentice
uv venv .venv                          # or: python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
```

```bash
# terminal 1 — guest device simulator
.venv/bin/uvicorn guest.main:app --host 127.0.0.1 --port 3001 --workers 1

# terminal 2 — booking API (single process: the store lock is in-process)
.venv/bin/uvicorn api.main:app --host 127.0.0.1 --port 3000 --workers 1
```

Start order does not matter: if the guest is not up yet, the booking is accepted and the worker keeps retrying.

```bash
./scripts/demo.sh            # one-shot walkthrough of the failure scenarios (starts both apps, data/demo/, shuts them down)
.venv/bin/python -m pytest   # 91 tests, ~8 s, includes real two-server end-to-end tests
```

While both run:

```
http://127.0.0.1:3000/ui/            booking flow simulator (form, fault switches, live inbox + deliveries)
http://127.0.0.1:3000/docs           Swagger UI for the booking API (vendored assets, works offline)
http://127.0.0.1:3001/docs           Swagger UI for the guest simulator
http://127.0.0.1:3000/openapi.json   the OpenAPI 3.1 document
```

The simulator page posts bookings, shows the 202 body (no code), and polls the guest inbox and `GET /bookings` every second; deliveries past `ATTENTION_AFTER_ATTEMPTS` get a "needs attention" badge. Fault switches (`offline`, `dropAck`, `dropMessage`, `ackDelayMs`) call `POST /simulate`; "Reset guest device" calls `POST /reset`. The guest app allows localhost CORS so `:3000` can call `:3001`.

### How it works

```
POST /bookings ─► validate ─► one atomic store write: booking + code + PENDING delivery ─► 202 (no code in body)
worker loop (in the API process) ─► poll 250 ms ─► claim under lease (IN_FLIGHT, attempts+1) ─► send up to 8 at once
    └─ POST guest:3001/messages {messageId, ackSecret, confirmationCode, ...}
guest ─► offline? 503 : store once (dedupe by messageId, guard by code) ─► 200 ─► background task sends the ACK
    └─ POST api:3000/confirmations/{code}/ack {messageId, ackSecret, ...}   (wrong/missing secret: 401)
ACK handler ─► status = DELIVERED (idempotent on repeats)
worker's post-send update, fenced on the claimed attempt ─► back to PENDING with nextAttemptAt (ack timeout or backoff)
```

State machine: `PENDING → IN_FLIGHT → DELIVERED` on a matching ACK; `IN_FLIGHT → PENDING` after a failed send (backoff) or after a 2xx with no ACK yet (ack timeout). `DELIVERED` is terminal; there is no `FAILED` state — retries continue until acknowledged.

- **Exactly-once visible effect**: at-least-once transport with one stable `messageId`; the guest stores by `messageId` (and never stores a second message for the same code). Duplicates are re-acknowledged but not shown again.
- **No head-of-line blocking**: sends run behind an `asyncio.Semaphore` (`MAX_CONCURRENT_SENDS`, default 8).
- **Fenced updates**: a send that outlives its lease cannot clear the next claim's lease (`attempts` must still match).
- **ACK off the response path**: the guest returns 200 right after persisting and sends the ACK from a background task, so `ackDelayMs` delays only the ACK.

### API — Booking API (`:3000`)

| Request | Success | Errors |
| --- | --- | --- |
| `POST /bookings` `{reservationId, guest}` | `202` new; `200` replay with same guest (`idempotentReplay: true`) | `422` invalid body or unknown field; `409` same id, different guest; `429` rate limited |
| `GET /{code}` | `200` `{reservationId, guest, confirmationCode, createdAt, deliveryStatus}` | `404` unknown/malformed code; `429` rate limited |
| `POST /confirmations/{code}/ack` `{messageId, reservationId, ackSecret, ackId?}` | `200` `{confirmationCode, deliveryStatus, alreadyDelivered}` | `401` missing/wrong ackSecret; `404` unknown code; `409` mismatch; `422` invalid body |
| `POST /bookings/{reservationId}/retry` | `200` makes a pending delivery due now | `404` unknown id; `409` already acknowledged |
| `GET /bookings` | `200` `{count, bookings[]}` operator view (status, attempts, lastError, needsAttention) | `401` when `OPS_API_KEY` is set |
| `GET /bookings/{reservationId}` | `200` booking + delivery record (messageId, lease, attempts, attemptLog, ackedAt; never the ackSecret) | `404`; `401` ops key |
| `GET /metrics` | `200` counts, attempts histogram, time-to-ack p50/p95/p99, worker ticks, transportFailures | `401` ops key |
| `GET /health` | `200` counters, `workerHealthy`, `storeReadable`, `storeWritable` | — |

### API — Guest simulator (`:3001`)

| Request | Purpose |
| --- | --- |
| `POST /messages` | Receive a confirmation. `503` when `offline`; `200 {received, duplicate, dropped}` after persisting (`dropMessage` answers 200 with `dropped: true` and stores nothing). The 200 is **not** the ACK. |
| `GET /inbox` | `{count, messages[]}` — one entry per confirmation, `duplicateDeliveries` counts retries absorbed. |
| `POST /simulate` | `{"offline": bool, "dropAck": bool, "dropMessage": bool, "ackDelayMs": int}` — partial updates, persisted. |
| `POST /reset` | Clear inbox, dedupe map, fault switches. |
| `GET /health` | Liveness, inbox count, current switches. |

Across both:

- `POST /bookings` responses never contain the code; `reservationId` ≤ 100 chars, `guest` ≤ 254, both trimmed.
- Codes are `[A-Z0-9]{5}` stored/returned uppercase; lookup and ACK ignore case (`k7m2q` → `K7M2Q`); wrong shape → `404`. Static routes are declared before `GET /{code}` and the handler checks the shape (Starlette has no `regex` converter).
- Bodies are strict: unknown JSON fields are a `422` with `type: extra_forbidden` (`additionalProperties: false` in the schema).
- Every response carries `x-request-id` (echoed or generated) and each request logs one `http_request` line.
- Operator routes require `x-ops-key` when `OPS_API_KEY` is set (open when unset; `REQUIRE_OPS_KEY=1` fails startup without a key).
- `POST /bookings` and `GET /{code}` are rate limited per IP by `RATE_LIMIT_PER_MINUTE` (separate buckets, `429` + `Retry-After`, `0` disables).

### Try it with curl

```bash
curl -sS -X POST localhost:3000/bookings -H 'content-type: application/json' \
     -d '{"reservationId":"R123","guest":"ana@example.com"}'      # 202, no code
curl -sS localhost:3001/inbox                                   # the guest's view: one message with the code
curl -sS localhost:3000/<CODE>                                  # booking details + deliveryStatus
curl -sS -X POST localhost:3001/simulate -H 'content-type: application/json' -d '{"offline":true}'
curl -sS localhost:3000/metrics                                 # counts, time-to-ack, worker counters
```

### Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `PORT` | `3000` / `3001` (guest) | listen port |
| `DATA_FILE` | `data/api_store.json` / `data/guest_store.json` | JSON file |
| `GUEST_URL` / `API_URL` | `http://127.0.0.1:3001` / `:3000` | delivery target / ACK target |
| `POLL_MS` | `250` | worker poll interval |
| `BASE_BACKOFF_MS` / `MAX_BACKOFF_MS` / `JITTER_MS` | `500` / `30000` / `250` | retry backoff |
| `ACK_TIMEOUT_MS` | `1000` | wait for ACK after a 2xx before retrying |
| `LEASE_MS` | `5000` | claim validity (crash recovery) |
| `MAX_CONCURRENT_SENDS` | `8` | in-flight sends bound |
| `RATE_LIMIT_PER_MINUTE` | `120` | per-IP limit for create and lookup; `0` disables |
| `ATTENTION_AFTER_ATTEMPTS` | `8` | `needsAttention` threshold; `0` disables |
| `ATTEMPT_LOG_LIMIT` | `25` | attemptLog entries kept per delivery |
| `OPS_API_KEY` | unset | when set, operator routes need `x-ops-key` |
| `REQUIRE_OPS_KEY` | `0` | `1` refuses to start without `OPS_API_KEY` |
| `WORKER_ENABLED` | `1` | `0` runs the API without the worker |
| `LOG_LEVEL` | `INFO` | structured one-line logs |

`SEND_TIMEOUT_S`, `ACK_REQUEST_TIMEOUT_S`, `SHUTDOWN_DRAIN_S` are also read. `.env.example` lists every variable; there is no `.env` loader (`set -a; . ./.env; set +a`).

### Layout

```
api/     main.py (routes, lifespan, request-id) · service.py (rules) · store.py (JSON, lock, atomic write)
         worker.py (loop, lease, send, fenced update) · codes.py · models.py · config.py · errors.py
         ops.py (x-ops-key guard) · ratelimit.py · logsetup.py · offline_docs.py (vendored Swagger UI)
guest/   main.py (simulator + background ACK sender) · store.py (inbox, dedupe, switches) · models.py · config.py
ui/      index.html · app.js · dom.js · style.css · vendor/swagger-ui/ (pinned 5.36.0)
tests/   test_codes · test_store · test_api · test_worker · test_guest · test_e2e (real servers)
scripts/ demo.sh
docs/    architecture.svg · adr/ (21 records)
```

Routes contain no retry timing or file parsing; `service.py` never does network I/O; the store never holds its lock across an HTTP await.

### Failure scenarios verified

Run `./scripts/demo.sh` to see these live; each is also a test.

| Scenario | Reproduce | Result |
| --- | --- | --- |
| Happy path | create a booking | one inbox entry, `attempts=1`, `DELIVERED` (e2e test) |
| Guest offline | `{"offline":true}`, create, then `{"offline":false}` | 202 at once; `PENDING` with `lastError: guest returned HTTP 503`; delivered when back online; inbox untouched (e2e) |
| Lost ACK | `{"dropAck":true}`, create, re-enable | guest stores once, inbox stays 1 (`duplicateDeliveries` grows), delivered when an ACK lands (e2e) |
| Message lost behind a 200 | `{"dropMessage":true}`, create, re-enable | guest answers 200 and stores nothing; same `messageId` retried; stored once after (e2e) |
| Wrong / missing ACK secret | ACK with a bad or no `ackSecret` | `401 {"detail":"Missing or invalid acknowledgement secret"}` (api) |
| API killed while pending | create while offline, kill API, restart | resumes from the JSON file, same `messageId`, inbox still 1 (e2e) |
| Crash after claim | store holds `IN_FLIGHT` + expired lease | reclaimed after `LEASE_MS`, `attempts` increments, completes (e2e) |
| Slow ACK / slow guest | `{"ackDelayMs":300}`, or one send slower than another | `/messages` returns at once; other deliveries proceed; concurrency bounded by `MAX_CONCURRENT_SENDS` (e2e + worker) |
| Send outlives its lease | second claim while first send is still in flight | late update fenced on `attempts`, new lease untouched (worker) |
| Attempts reach threshold | guest offline past `ATTENTION_AFTER_ATTEMPTS` | `needsAttention: true`, one `delivery_needs_attention` ERROR log; retries continue (worker + api) |
| Duplicate POST | same `reservationId` twice; 10 concurrent; 25 concurrent distinct | 200 replay, same `deliveryId`; 409 for a different guest; 25 distinct codes (api + e2e) |
| Corrupt store | write `{broken` to `api_store.json` | fails fast with the file path, no silent overwrite (api) |

### Demo output (abridged)

```
1. POST /bookings -> 202, no code      {"reservationId":"R123","status":"pending_delivery","deliveryId":"..."}
2. Guest inbox                         {"count":1,"messages":[{"confirmationCode":"LBF4M","reservationId":"R123","duplicateDeliveries":0}]}
3. GET /LBF4M -> details               {"deliveryStatus":"DELIVERED",...}
4-5. offline -> online                 R200 PENDING attempts=3 (503) -> DELIVERED attempts=4
6. lost ACK                            R300 PENDING attempts=2 -> DELIVERED attempts=3, inbox stays 3, duplicateDeliveries=2
7. dropMessage behind a 200            R350 PENDING attempts=2, inbox unchanged -> DELIVERED attempts=3, inbox 4
8. replay POST                         {"idempotentReplay":true}; different guest -> 409
9. API restart while pending           R400 PENDING attempts=1 -> DELIVERED attempts=2
10. operator views                     R300 attemptLog (3 x awaiting_ack); retry -> 409; /metrics p50 1747.4 ms, p95 2986.8 ms
11. GET /health                        {"status":"ok","bookings":5,"delivered":5,"needsAttention":0,...}
```

### Tests

`91 passed in ~8 s`: codes 14 · store 12 · api 28 · worker 19 · guest 8 · e2e 10 (e2e boots two real uvicorn servers). Timings are milliseconds via config; waits are bounded polls, not sleeps. The worker is disabled only for the HTTP-contract tests.

## ASSUMPTIONS

1. **Channel** — simulated HTTP guest device (separate FastAPI process on `:3001`). `guest` is an opaque string; nothing is sent to a real service.
2. **Idempotency** — same `reservationId` + same `guest` → existing booking, same code, same delivery, `200` with `idempotentReplay: true`. Same ID + different guest → `409`. No second code or delivery.
3. **ACK is explicit and carries a secret** — the message includes a per-delivery `ackSecret` (32 random bytes, hex); the guest echoes it in `POST /confirmations/{code}/ack` with the delivery's `messageId`; the handler compares in constant time and returns `401` on missing/wrong (`409` on messageId/reservationId mismatch). A 200 from `POST /messages` only means stored; the ACK is a separate background call. Only a matching ACK ends retries.
4. **Retries** — unlimited, no `FAILED` state: capped exponential backoff (base × 2^(attempt−1), cap 30 s) + 0–250 ms jitter for send failures; after a 2xx without ACK the worker waits `ACK_TIMEOUT_MS` and retries the same `messageId`. Up to 8 sends run concurrently behind a semaphore.
5. **"Never twice"** — once in the guest's inbox, not once on the wire. Duplicate deliveries with the same `messageId` are re-acknowledged but not stored or shown again.
6. **No database** — one JSON file per process, atomic replace, single API process (`--workers 1`; the lock is in-process). Data survives restarts.
7. **Code alphabet** — uppercase `A–Z` + `0–9`, 36⁵ = 60,466,176 codes; stored uppercase, lookup ignores case; no ambiguous-character remapping.
8. **`GET /:code` privacy** — returns `guest` (booking details were asked for). Lookups are rate limited per IP; no auth, so a shared secret or WAF is the first production addition.
9. **Deliverable** — repo, README, `docs/adr/`, `docs/architecture.svg`, `scripts/demo.sh`, pytest suite; no hosted deployment.
10. **Status code** — `202 Accepted` for a new booking because delivery is asynchronous; no code in the body.
11. **Operator surface is optional-keyed** — `OPS_API_KEY` unset leaves operator routes open for the local demo; set it and they require `x-ops-key`. `/health` is always open.
12. **Strict bodies** — unknown JSON fields are rejected (`422`, `extra_forbidden`); clients send only the documented fields.

Decisions and trade-offs live in `docs/adr/` (21 short records: context / choice / trade-off). The load-bearing ones: JSON snapshot + in-process lock; durable outbox inside the booking; lease with an attempt-fenced update; explicit ACK with `ackSecret`; guest inbox + dedupe persisted in the guest's own JSON file; guest as a separate process; computed `needsAttention`; bounded `attemptLog`.

## NOT BUILT

- **No hosted deployment, no CI, no containers.** Everything runs from the two `uvicorn` commands; all runs (pytest on 3.14 and 3.13, `demo.sh`) were local.
- **No auth on guest-facing routes** — `POST /bookings` and `GET /{code}` rely on the 5-char code; the ACK also needs `ackSecret`. Operator routes have one optional shared key, not roles.
- **Single API process only** — leases and the rate limiter are in-process; two API processes need a shared lock/limiter or a database.
- **No alerting integration** — the signal is the `delivery_needs_attention` ERROR line and `needsAttention` on operator views.
- **No list filters/pagination and no separate attempt-history route** — cut on purpose to keep scope tight; the attempt log is inside `GET /bookings/{id}`.
- **No retry caps/dead-letter, no `guest` masking, no tracing backend, no real email provider** — see next steps.

Known limitations: no auth on guest routes (`guest` is visible to anyone with the code); rate limiter resets on restart and is not shared across replicas; `ackSecret` travels in the plain-HTTP message body and proves possession of the message, not a device identity; `attemptLog` keeps only the last 25 outcomes; guest ACK is best-effort (logged on failure, next retry re-ACKs); store format is versioned but has no migration tool (bad shape fails fast with the path); `workerHealthy` is a tick-freshness check, `storeWritable` is `os.access` on the directory; UI/docs pages are unauthenticated on localhost.

If I had a longer window: deploy behind a host + TLS; replace the JSON snapshot with a transactional DB or a durable queue/outbox (`FOR UPDATE SKIP LOCKED`), run multiple stateless API workers, use a real push/email provider with receipts, add retry caps + dead-letter, signed messages between guest and API, mask `guest` in responses, OpenTelemetry traces on the existing `x-request-id`, multi-region dedupe on `messageId`. The state machine and message identity do not change.

## AI LOG

I designed the system first (state machine, storage, API, worker/lease rules, test plan), then handed it over to a terminal coding agent that could edit files and run commands. The agent wrote the bulk of the code, tests and docs from that design; I chose names, routes and scope, reviewed every diff, ran the suite and the demo after each pass, and fed failures back until green. Nothing went in without a run.

| What I gave the AI | What came back | What I checked / changed |
| --- | --- | --- |
| My design notes (architecture, JSON store, code generation, worker/retry rules, guest protocol, test plan) and "build the core". | `api/` + `guest/` (store, codes, service, worker, guest simulator), pytest suite, `scripts/demo.sh`, README. | Read every module; ran tests and demo; kept two processes (rejected an in-process guest stub); committed only after the demo exited 0. |
| A bug list I wrote from re-reading my pseudocode: fake Starlette `regex` converter; guest awaiting its ACK before returning 200; serial loop contradicting "no blocking"; unfenced post-send update. | Patches to `api/main.py`, `api/worker.py`, `guest/main.py` plus tests for slow-guest concurrency, stale-lease fencing, `/messages` latency with a delayed ACK. | Reviewed the fence condition (`attempts` match); confirmed the new tests fail on the old path and pass on the new; demo re-run. |
| "Add a simulator page and API docs; serve Swagger UI from vendored assets so `/docs` works offline." | `ui/` simulator (form, fault switches, live inbox + deliveries), `api/offline_docs.py`, vendored swagger-ui-dist 5.36.0, vendor mount on the guest. | Drove the UI in a browser; fixed a stray `null` and one wrong element id; verified `/docs` loads with no network and `/redoc` is 404. |
| Hardening brief with my names/routes/status codes: per-delivery `ackSecret`, bounded `attemptLog`, computed `needsAttention`, `POST /bookings/{id}/retry`, `/metrics`, per-IP rate limit, `x-request-id`, optional `x-ops-key`, `dropMessage` switch, case-insensitive lookup. | Code + 12 new tests; README sections. | Ran everything; walked demo step 7 (dropped message behind a 200) by hand; tightened the 401 detail text. |
| "Strict request bodies, health indicators, p99, 21 decision records, an architecture diagram; then trim: drop list filters/pagination, the attempts endpoint, the alert webhook and CI; restructure the README under the delivery headings." | Final code and docs; this README. | Re-ran pytest (91) and `demo.sh`; parsed the diagram render; cross-checked every count, table and command against the repo and my git log. |

Bugs caught in review and fixed (the first four were in my pseudocode before any code existed):

- `GET /{code:regex(...)}` would crash at startup → Starlette has no `regex` converter; static routes first + a `[A-Z0-9]{5}` check in the handler.
- Guest ACK awaited before returning 200 → ACK sent from a detached background task; 200 only means stored.
- One delivery at a time in the loop → semaphore-bounded concurrent sends (default 8).
- Slow send could clear a newer claim's lease → post-send update fenced on the claimed `attempts`.
- ACK forgeable from `code` + `messageId` alone → per-delivery `ackSecret`, `hmac.compare_digest`, 401 on mismatch.
- Unknown JSON fields silently ignored → `extra="forbid"` on request models, 422 `extra_forbidden`.
- `attemptLog` would grow without bound → capped at `ATTEMPT_LOG_LIMIT` (25).

What stayed human: the design itself, the two-process choice, the JSON-snapshot/no-database shape, state machine and lease rules, names and status codes, the scope cuts, and every acceptance run. Tool: a terminal coding agent (file edits + shell) for code, tests and docs; the README text drafted with the same tool from my notes.

## TIME SPENT

| Phase | Approx. time |
| --- | --- |
| Design: state machine, API, storage, worker/lease rules, failure walkthroughs, test plan (before coding) | 45 min |
| Build core with AI: API, store, codes, worker, guest simulator, tests, demo | 30 min |
| Fix the four pseudocode defects; simulator UI; vendored Swagger UI | 50 min |
| Hardening: `ackSecret`, `attemptLog`, `needsAttention`, retry, metrics, rate limit, ops key, request-id, `dropMessage`, case-insensitive lookup | 60 min |
| Second pass + trim: strict bodies, health indicators, p99, ADRs, diagram; cut filters/attempts endpoint/alert webhook/CI; delivery README | 55 min |
| **Total** | **4 h 0 min** |

About 4 hours of focused work in total (design + build + hardening + docs, done inside the 48-hour window); durations are approximate to the nearest 5 minutes and include AI generation time. Everything after the core was cut to stay under the 4-hour ceiling — the final trim removed working features for exactly that reason.
