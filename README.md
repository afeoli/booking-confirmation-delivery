# Pentice — Booking Confirmation Delivery

A booking creates a 5-character confirmation code. The code is persisted with the booking, delivered to the guest **out-of-band** (never in the `POST /bookings` response), retried until the guest's device **acknowledges** it, and the guest never displays the same confirmation twice. No database — one JSON file per process, async reads/writes.

Two small FastAPI processes:

| Process | Port | Owns |
| --- | --- | --- |
| `api` — booking API + delivery worker | 3000 | bookings, code index, delivery outbox, retries |
| `guest` — simulated guest device | 3001 | inbox with dedupe, ACK sender, fault switches |

They talk only over HTTP: the worker `POST`s the code to the guest, the guest `POST`s an explicit ACK back. Stopping the guest process is a real offline device, not a flag.

## Run it

```bash
cd ~/Documents/pentice/pentice
uv venv .venv                                   # or: python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
```

```bash
# terminal 1 — guest device simulator
.venv/bin/uvicorn guest.main:app --host 127.0.0.1 --port 3001 --workers 1

# terminal 2 — booking API (single worker process: the store lock is in-process)
.venv/bin/uvicorn api.main:app --host 127.0.0.1 --port 3000 --workers 1
```

Start order does not matter: if the guest is not up yet, the booking is accepted and the worker keeps retrying.

One-shot walkthrough of every failure scenario (starts both, uses `data/demo/`, shuts them down):

```bash
./scripts/demo.sh
```

Tests (89, ~8 s, includes real two-server end-to-end tests):

```bash
.venv/bin/python -m pytest
```

### Simulator UI and API docs

  http://127.0.0.1:3000/ui/      booking flow simulator (static files in ui/, no build step)
  http://127.0.0.1:3000/docs     Swagger UI for the booking API
  http://127.0.0.1:3001/docs     Swagger UI for the guest simulator
  http://127.0.0.1:3000/openapi.json   the OpenAPI 3.1 document itself

The simulator page creates bookings through `POST /bookings`, shows the 202 body (no code), and
polls the guest inbox (`:3001/inbox`) and delivery list (`GET /bookings`) every second; a delivery
that has reached `ATTENTION_AFTER_ATTEMPTS` is badged "needs attention". Fault switches (offline,
dropAck, dropMessage, ackDelayMs) call `POST /simulate`, and "Reset guest device" calls
`POST /reset`. Because the page lives on `:3000` and calls the guest on `:3001`, the guest app
allows localhost origins via CORS (`allow_origin_regex` for `http://127.0.0.1:*` and `http://localhost:*`).

`/docs` is Swagger UI rendered by FastAPI from the live `/openapi.json`, but loaded from a
**vendored copy of swagger-ui-dist 5.36.0** in `ui/vendor/swagger-ui/` instead of the default
CDN (FastAPI's stock `/docs` pulls css/js from cdn.jsdelivr.net and a favicon from
fastapi.tiangolo.com, which is a blank page offline). Both apps mount those assets themselves; the
guest port exposes only the vendor directory, not the simulator page. If the vendor files are
removed, the apps fall back to FastAPI's default CDN-backed `/docs` rather than break. `/redoc`
is disabled so no page depends on the network. The OpenAPI metadata — tags, summaries,
descriptions, field docs, request examples, response models for the operator endpoints — is what
makes Swagger useful; it comes from the FastAPI route/model definitions.

### Manual poke with curl

```bash
curl -sS -X POST localhost:3000/bookings -H 'content-type: application/json' \
     -d '{"reservationId":"R123","guest":"ana@example.com"}'          # 202, no code in body
curl -sS localhost:3001/inbox                                         # the guest's view: one message, with the code
curl -sS localhost:3000/<CODE>                                        # booking details + deliveryStatus
curl -sS -X POST localhost:3001/simulate -H 'content-type: application/json' -d '{"offline":true}'
curl -sS -X POST localhost:3001/simulate -H 'content-type: application/json' -d '{"dropAck":true}'
curl -sS localhost:3000/health                                        # counts + worker tick
curl -sS localhost:3000/metrics                                       # counts, histograms, time-to-ack
curl -sS -X POST localhost:3000/bookings/R123/retry                   # make a pending delivery due now
```
With `OPS_API_KEY` set, add `-H "x-ops-key: $OPS_API_KEY"` to the operator calls (`/bookings`,
`/bookings/{id}`, `/retry`, `/metrics`).

## Verified demo output

Captured from `./scripts/demo.sh` on this machine (2026-12-30, Python 3.14.9, FastAPI 0.170.8), abridged to the interesting lines. Re-run the script to see the full output live.

```
1. POST /bookings -> 202, no code in the response
  HTTP 202  {"reservationId":"R123","status":"pending_delivery","deliveryId":"..."}
  confirmationCode present in POST body: false

2. Guest inbox (out-of-band delivery, guest :3001)
  {"count":1,"messages":[{"messageId":"...","confirmationCode":"LBF4M","reservationId":"R123","duplicateDeliveries":0}]}

3. GET /LBF4M -> booking details once acknowledged
  {"reservationId":"R123","guest":"ana@example.com","confirmationCode":"LBF4M","deliveryStatus":"DELIVERED"}

4. Guest offline: POST returns 202, worker keeps retrying, nothing is lost
  R200 delivery:    {"status":"PENDING","attempts":3,"lastError":"guest returned HTTP 503"}

5. Guest back online: same message retried until acknowledged
  R200 delivery:    {"status":"DELIVERED","attempts":4,"lastError":null}
  guest inbox count: 2

6. Lost ACK: guest stored once, ACK dropped, worker retries the same messageId
  R300 delivery (retrying, no ACK yet): {"status":"PENDING","attempts":2,"lastError":null}
  R300 delivery:    {"status":"DELIVERED","attempts":3,"lastError":null}
  guest inbox count: 3  (one entry per confirmation)
  R300 inbox entry: {"confirmationCode":"IUNT2","duplicateDeliveries":2}

7. Message lost behind a 200 (dropMessage): guest answers 200, stores nothing, same messageId retried
  R350 delivery (200s, nothing stored): {"status":"PENDING","attempts":2,"lastError":null}
  guest inbox count: 3   (unchanged: the 200 was empty)
  R350 delivery:    {"status":"DELIVERED","attempts":3,"lastError":null}
  guest inbox count: 4

8. Repeated POST for R123 -> 200 replay, same delivery, no second code
  {"reservationId":"R123","status":"delivered","deliveryId":"...","idempotentReplay":true}
  bookings in store: 4   codes in store: 4
  different guest -> HTTP 409 {"detail":"reservationId 'R123' already exists with a different guest"}

9. API killed while R400 pending, restarted on the same JSON file
  R400 before kill: {"status":"PENDING","attempts":1,"lastError":"guest returned HTTP 503"}
  R400 after restart: {"status":"DELIVERED","attempts":2,"lastError":null}

10. Operator views: attemptLog, /metrics, retry on an acknowledged booking
  R300 attemptLog: [{"attempt":1,"outcome":"awaiting_ack",...},{"attempt":2,...},{"attempt":3,...}]
  POST /bookings/R300/retry -> HTTP 409 {"detail":"Delivery is already acknowledged"}
  GET /metrics -> {"pending":0,"inFlight":0,"delivered":5,"needsAttention":0,
                   "attempts":{"1":1,"2-5":4,"6-20":0,"21+":0},
                   "timeToAckMs":{"p50":1747.4,"p95":2986.8},"workerTicks":3,"transportFailures":0,...}

11. GET /health
  {"status":"ok","bookings":5,"pending":0,"inFlight":0,"delivered":5,"needsAttention":0,"workerRunning":true,...}
```

The API log from the same run shows a normal delivery: the guest answers 200 before its ACK arrives (`outcome=awaiting_ack`), the ACK handler still moves the delivery to `DELIVERED`, and when the ACK lands first the worker logs `outcome=already_delivered` and changes nothing. `worker_started` shows `max_concurrent_sends=8`.

```
ts=2026-12-30T19:22:20Z level=INFO logger=pentice.worker worker_started worker=worker-759201-b8e9bc2a guest_url=http://127.0.0.1:3001 max_concurrent_sends=8
ts=2026-12-30T19:22:20Z level=INFO logger=pentice.api booking_created reservationId=R123 confirmationCode=7A7GD ...
ts=2026-12-30T19:22:20Z level=INFO logger=pentice.worker delivery_claimed reservationId=R123 ... attempt=1
ts=2026-12-30T19:22:20Z level=INFO logger=pentice.worker delivery_attempt reservationId=R123 ... attempt=1 outcome=awaiting_ack error=-
ts=2026-12-30T19:22:20Z level=INFO logger=pentice.api ack_accepted confirmationCode=7A7GD reservationId=R123 ...
```

## How it works

```
POST /bookings ──► validate ──► one atomic store write: booking + code + PENDING delivery
                                          │
                                          ▼  202 Accepted (no code in the body)
                        worker loop (inside API process, one process, one asyncio.Lock)
                          poll outbox ─► claim (IN_FLIGHT, attempts+1, lease) ─► release lock
                          ─► dispatch deliver_once with up to MAX_CONCURRENT_SENDS (8) in flight
                                          │
                                          ▼  POST guest:3001/messages {messageId, ackSecret, confirmationCode, ...}
                        guest: offline? 503 : store once (dedupe by messageId, guard by code)
                        guest returns 200 at once, then sends the ACK from a background task
                                          │
                                          ▼  POST api:3000/confirmations/{code}/ack {messageId, ackSecret, ...}
                          ACK handler: secret matches? status = DELIVERED (idempotent on repeats); wrong secret 401
                                          │
                                          ▼
                        worker post-send update, fenced on the claimed attempt:
                          already DELIVERED -> nothing; newer claim (attempts changed) -> nothing;
                          else back to PENDING with nextAttemptAt (ack_timeout or backoff)
```

State machine: `PENDING → IN_FLIGHT → DELIVERED` on a matching ACK; `IN_FLIGHT → PENDING` after a failed send (backoff) or after a 2xx with no ACK yet (ack timeout). `DELIVERED` is terminal and never regresses. There is no `FAILED` state: retries continue until acknowledged.

Concurrency: the loop dispatches `deliver_once` behind an `asyncio.Semaphore` (`MAX_CONCURRENT_SENDS`, default 8) instead of awaiting each send in the loop body, so one hanging guest cannot head-of-line block the other due deliveries. Every claim persists its own lease, and the post-send update is fenced on the attempt it claimed, so a send that outlives its lease never clears the next claim's lease. The guest's ACK is sent from a background task after its `200`, so `ackDelayMs` delays only the ACK and never the `/messages` response or the worker's send timeout.

Key idea: **at-least-once transport + idempotent receiver = exactly-once visible effect.** The server retries with one stable `messageId`; the guest stores by `messageId` (secondary guard: the same confirmation code is never stored twice even under a different `messageId`). A duplicate delivery is acknowledged again but not appended or shown again.

### Repository layout

```
api/
  main.py      FastAPI app, lifespan (loads store, starts worker), routes, request-id middleware
  service.py   business rules: idempotent creation, code+booking write, ACK transition, retry-now, health summary, metrics snapshot
  store.py     async JSON file store: asyncio.Lock, copy-on-write, temp+fsync+os.replace
  worker.py    delivery loop (semaphore-bounded concurrent sends), lease claim, HTTP send, fenced update, attemptLog, capped backoff+jitter
  codes.py     alphabet, CSPRNG code generation, uniqueness retry
  models.py    Pydantic request/response models (HTTP contract only; stored records are dicts)
  config.py    env-driven settings
  errors.py    Conflict / NotFound / Unauthorized mapped to 409 / 404 / 401
  ops.py       optional operator key guard (x-ops-key when OPS_API_KEY is set)
  ratelimit.py in-process per-IP sliding-window limiter (per-route buckets)
  logsetup.py  one-line structured logs, UTC timestamps
guest/
  main.py      guest simulator: /messages, /inbox, /simulate, /reset, /health; ACK sender (background task)
  store.py     guest inbox + fault switches; dedupe logic; reuses api.store.JsonFileStore
  models.py    message / simulate models
  config.py    guest env settings
ui/
  index.html   booking flow simulator page
  app.js       create booking, poll bookings/inbox, fault switches
  dom.js       DOM/fetch helpers
  style.css    styles
  vendor/swagger-ui/   pinned swagger-ui-dist 5.36.0 bundle + css + LICENSE (see VERSION)
tests/         test_codes, test_store, test_api, test_worker, test_guest, test_e2e (real servers)
scripts/demo.sh
.github/workflows/ci.yml   pytest + the demo on push/PR (GitHub-hosted ubuntu, Python 3.13)
data/          runtime files (gitignored)
```

Module rules: routes contain no retry timing or file parsing; `service.py` never does network I/O; the store never holds its lock across an `await` on HTTP.

## API

### Booking API (port 3000)

| Request | Success | Errors |
| --- | --- | --- |
| `POST /bookings` `{reservationId, guest}` | `202` new; `200` repeat with same guest (`idempotentReplay: true`) | `422` invalid body; `409` same `reservationId`, different guest; `429` rate limited |
| `GET /{code}` | `200` `{reservationId, guest, confirmationCode, createdAt, deliveryStatus}` | `404` unknown / malformed code; `429` rate limited |
| `POST /confirmations/{code}/ack` `{messageId, reservationId, ackSecret, ackId?}` | `200` `{confirmationCode, deliveryStatus:"DELIVERED", alreadyDelivered}` | `401` missing/wrong ackSecret; `404` unknown code; `409` messageId/reservationId mismatch; `422` invalid body |
| `POST /bookings/{reservationId}/retry` | `200` `{reservationId, scheduled: true, nextAttemptAt}` — makes a pending delivery due now | `404` unknown reservationId; `409` already acknowledged |
| `GET /bookings` | `200` `{count, bookings[]}` operator view (status, attempts, lastError, needsAttention per booking) | `401` with OPS_API_KEY set |
| `GET /bookings/{reservationId}` | `200` booking + delivery record (messageId, lease, attempts, attemptLog, ackedAt — not the ackSecret) | `404` unknown reservationId; `401` ops key |
| `GET /metrics` | `200` counts, attempts histogram (1 / 2-5 / 6-20 / 21+), time-to-ack p50/p95, worker ticks, transportFailures | `401` ops key |
| `GET /health` | `200` counts incl. `needsAttention`, oldest pending age, worker tick | — |

Every response carries `x-request-id` (yours if sent, otherwise generated) and each request logs one `http_request` line with it. Operator routes take the `x-ops-key` header when `OPS_API_KEY` is set and are open when it is unset. `POST /bookings` and `GET /{code}` are limited per client IP by `RATE_LIMIT_PER_MINUTE` (sliding 60 s window, separate buckets, `429` with `Retry-After`; `0` disables).

`POST /bookings` responses never contain the code. `reservationId` and `guest` are trimmed; `reservationId` ≤ 100 chars, `guest` ≤ 254. Codes are exactly `[A-Z0-9]{5}`, stored and returned uppercase, and lookup ignores case so a retyped `k7m2q` resolves to `K7M2Q`; a wrong-shape code returns `404`. Static routes are declared before `GET /{code}` and the handler validates the shape, so `/health`, `/bookings` and `/confirmations/...` can never be swallowed by the code route. `GET /bookings` and `GET /bookings/{reservationId}` are operator views for the simulator UI; the guest-facing contract is `POST /bookings` → guest → `GET /{code}`.

### Guest simulator (port 3001)

| Request | Purpose |
| --- | --- |
| `POST /messages` | Receive a confirmation. `503` while `offline=true` (nothing stored); `200 {received: true, dropped: true}` while `dropMessage=true` (nothing stored, no ACK). Returns `{received, duplicate, dropped}` as soon as the inbox write is persisted; this 2xx is **not** the ACK. The ACK (echoing the `ackSecret` from the message) is sent afterwards from a background task (`ackDelayMs` delays only the ACK). |
| `GET /inbox` | `{count, messages[]}` — one entry per confirmation, each with `duplicateDeliveries` showing how many retries were absorbed. |
| `POST /simulate` | `{"offline": bool, "dropAck": bool, "dropMessage": bool, "ackDelayMs": int}` — partial updates allowed; persisted in the guest JSON file. |
| `POST /reset` | Clear inbox, dedupe map, fault switches. |
| `GET /health` | Liveness + inbox count + current switches. |

## Assumptions I made

1. **Channel** — simulated HTTP guest device (separate FastAPI process on `:3001`). `guest` is an opaque string; nothing is sent to a real service.
2. **Idempotency** — same `reservationId` + same `guest` → existing booking, same code, same delivery, `200` with `idempotentReplay: true`. Same ID + different guest → `409`. No second code or delivery, ever.
3. **ACK is explicit and carries a secret** — the delivery message includes a per-delivery `ackSecret` (32 random bytes, hex) and the guest echoes it in `POST /confirmations/{code}/ack` alongside the delivery's `messageId`; the handler compares it in constant time (`hmac.compare_digest`) and returns `401` on a missing or wrong value, so the code alone cannot acknowledge a booking (`409` when messageId/reservationId are for another booking). A `200` from `POST /messages` only means "stored"; the guest sends the ACK in the background after that 200 (never awaited in the handler). Only a matching ACK ends retries.
4. **Retries** — unlimited, no `FAILED` state: capped exponential backoff (base × 2^(attempt−1), cap 30 s) plus 0–250 ms jitter for send failures; after a 2xx without ACK the worker waits `ACK_TIMEOUT_MS` and retries the same `messageId`. Up to `MAX_CONCURRENT_SENDS` (8) sends run concurrently behind a semaphore, so a slow guest does not block other bookings.
5. **"Never twice"** — once in the guest's inbox, not once on the wire. Duplicate HTTP deliveries with the same `messageId` are acknowledged again but not stored or displayed again.
6. **No database** — plain JSON file per process, atomic replace, single API worker process (`--workers 1`; the lock is in-process). Data survives restarts.
7. **Code alphabet** — uppercase `A–Z` + digits `0–9`, 36⁵ = 60,466,176 codes, stored and returned uppercase, lookup ignores case (a retyped code still resolves), no ambiguous-character remapping (switch the alphabet in `api/codes.py` if a human must type it).
8. **`GET /:code` privacy** — returns `guest` (booking details were asked for). Lookups are rate limited per IP (`RATE_LIMIT_PER_MINUTE`); there is no auth, so a 5-char code is still enumerable at scale over time — a shared secret or WAF is the first production addition.
9. **Deliverable** — this repo, README with assumptions/decisions, `scripts/demo.sh`, pytest suite, no Docker, FastAPI on `:3000`, guest on `:3001`.
10. **Status code** — `202 Accepted` for a new booking because delivery is asynchronous; `201` would be defensible too, the important part is no code in the body.
11. **Operator surface is optional-keyed** — `OPS_API_KEY` unset (default) leaves `/bookings`, `/bookings/{id}`, `/bookings/{id}/retry` and `/metrics` open for the local demo; set it and those routes require `x-ops-key`. `/health` is always open.

## Failure scenarios and what I verified

| Scenario | How to reproduce | What happens | Covered by |
| --- | --- | --- | --- |
| Happy path | `POST /bookings`, watch `/inbox` and `GET /{code}` | one inbox entry, `attempts=1`, `DELIVERED` | e2e `test_happy_path_delivers_once_and_get_resolves` |
| Guest offline | `{"offline":true}`, create booking, wait, `{"offline":false}` | 202 at once; `PENDING` with `lastError: guest returned HTTP 503` and growing `attempts`; delivered after coming online; inbox untouched while offline | e2e `test_offline_guest_is_retried_until_online` |
| Lost ACK | `{"dropAck":true}`, create, re-enable | guest stores once, retries keep arriving (`duplicateDeliveries` grows), inbox stays at 1, delivered once an ACK gets through | e2e `test_lost_ack_is_retried_and_inbox_stays_at_one` |
| Message lost behind a 200 | `{"dropMessage":true}`, create, re-enable | guest answers `200 {dropped:true}` and stores nothing; the worker waits `ACK_TIMEOUT_MS` and retries the same `messageId`; inbox stays empty until the switch is off, then one entry | e2e `test_dropped_message_is_retried_until_the_guest_keeps_it`, guest unit test |
| Wrong / missing ACK secret | ACK with a wrong `ackSecret` or none | `401 {"detail":"Missing or invalid acknowledgement secret"}`; delivery unchanged | api test |
| Attempts reach `ATTENTION_AFTER_ATTEMPTS` | let a guest stay offline | `needsAttention` becomes true on the operator views; one `delivery_needs_attention` ERROR log line when the threshold is crossed; retries continue | worker test, api test |
| Rate limit | more than `RATE_LIMIT_PER_MINUTE` `POST /bookings` from one IP in 60 s | `429 {"detail":"Too many requests, slow down"}` with `Retry-After`; `GET /{code}` has its own bucket | api test |
| Operator key | set `OPS_API_KEY`, call `/bookings` or `/metrics` without the header | `401 {"detail":"Missing or invalid operator key"}`; with `x-ops-key` → `200` | api test |
| Duplicate / replayed POST | POST the same `reservationId` twice; also 10 concurrent | `200` replay, same `deliveryId`, one code, one delivery; 25 concurrent distinct POSTs → 25 distinct codes | api + e2e tests |
| API crash while pending | kill the API with a pending booking, restart | store reloads, delivery resumes, same `messageId`, inbox still 1 | e2e `test_api_restart_resumes_pending_delivery` |
| Crash after claim (lease) | store holds `IN_FLIGHT` + expired lease | reclaimed after `LEASE_MS`, `attempts` increments, completes | e2e `test_in_flight_lease_expires_after_crash_and_is_reclaimed` |
| ACK races the worker's post-send update | happens naturally on every fast ACK | worker sees `DELIVERED` and changes nothing | worker unit tests + visible in demo log |
| Slow ACK | `{"ackDelayMs":300}`, create booking | `/messages` returns 200 at once (measured < 0.3 s with a 600 ms ACK delay); worker retries after the ack timeout, inbox stays at 1, the late ACK marks `DELIVERED` | e2e `test_slow_ack_retries_without_duplicating_the_inbox`, `test_guest_messages_returns_before_the_delayed_ack` |
| One hanging guest | a send that takes longer than a normal send while another booking is due | the other delivery completes while the slow one is still `IN_FLIGHT`; peak concurrent sends never exceeds `MAX_CONCURRENT_SENDS` | worker tests `test_slow_guest_does_not_block_other_deliveries`, `test_worker_bounds_concurrent_sends` |
| Send outlives its lease (stale worker) | second claim starts while the first send is still returning | the first worker's late update is fenced on its attempt and leaves the new claim's `IN_FLIGHT` lease untouched | worker tests `test_stale_attempt_does_not_clear_newer_lease_on_success` / `_on_failure` |
| Corrupt store file | write `{broken` to `api_store.json`, start | fails fast with the file path in the error; no silent overwrite | api test |

## Design decisions and trade-offs

| Decision | Alternative considered | Why chosen | Cost |
| --- | --- | --- | --- |
| JSON snapshot, atomic replace | SQLite, NDJSON log, memory | honors "no database"; crash-safe; inspectable with `cat` | full rewrite per mutation, single process |
| One `asyncio.Lock` + copy-on-write `mutate()` | per-field locks, no lock | no lost updates; a failed write leaves memory and disk unchanged; no-op mutations skip the disk write | all writes serialize (fine at demo scale) |
| Durable outbox record inside the booking | fire-and-forget `create_task` | booking and promise-to-deliver are written in one atomic step | one more state machine to explain |
| Lease + `IN_FLIGHT` | claim only in memory | crash mid-send is recoverable; other claims respect a live lease | lease tuning; duplicates possible, absorbed by guest dedupe |
| Post-send update fenced on `attempts` | only check `DELIVERED` | a slow send that outlived its lease cannot clear the next claim's `leaseUntil`/`leaseOwner` | one extra compare; stale attempts log `outcome=stale_attempt` |
| Semaphore-bounded concurrent sends (8) | single-flight loop awaiting each send | one slow guest must not stall every other due delivery | more interleaving; safe because claims are leased and updates fenced |
| Guest ACK from a background task | await the ACK before returning 200 | `/messages` latency is independent of the guest's own callback; `ackDelayMs` stops looking like a send timeout | ACK no longer synchronous with the response; retries and the ACK handler are idempotent |
| Static routes first + `[A-Z0-9]{5}` check in the handler | `GET /{code:regex(...)}` converter | Starlette ships no `regex` converter (it is a startup `KeyError`); ordering + handler check is explicit | shape check lives in the handler instead of the router |
| Explicit ACK endpoint | HTTP 200 as ACK | models "lost ACK" separately; 200 ≠ acknowledged | extra route and transition |
| Stable `messageId` across retries | new id per attempt | guest can dedupe by identity and still see attempts | guest stores seen ids |
| Guest dedupes on `messageId` + code guard | server-side only | only the receiver can enforce exactly-once effect | none |
| Upload/GET `guest` field | mask or omit | "booking details" + demo clarity | privacy: code is the only credential |
| Corrupt store fails startup | start empty | never erase recoverable bookings | manual fix needed (error names the file) |
| 2 processes | in-process stub | real network boundary, demonstrable offline/lost-ACK | one more run command |
| Per-delivery `ackSecret` in the ACK body | trusting code + messageId; HMAC signature | the guest proves it received the message; the code alone cannot ack; no key management or clock skew | secret travels with the message (plain HTTP here) and is hidden from operator views |
| `attemptLog` (last 25 outcomes) on the delivery | a separate audit table; only counters | the demo can show what each attempt did; bounded so the JSON record stays small | older attempts are dropped; not append-only |
| `needsAttention` computed on read | stored boolean flag | no state to keep in sync, no migration, cannot go stale; delivered bookings are never flagged | recomputed on every summary (trivial at demo scale) |
| `dropMessage` switch on the guest | only 503 offline + dropAck | covers "server got 200, guest lost the message" separately from an offline guest | one more flag (persisted with the other switches) |
| Retry endpoint keyed by `reservationId` | schedule by hand / wait for backoff | operator can make a pending delivery due now; a live lease is kept, so an in-flight send is not disturbed | operator action, keyed when `OPS_API_KEY` is set |
| In-process per-IP rate limiter | library, reverse proxy, none | no dependency; two buckets (create, lookup); enough for a local demo | per process only, resets on restart, not shared across replicas |
| `x-request-id` echo/generate + one log line per request | logging per handler only | every request correlates with its log line and response header | a little log volume; no tracing backend |
| Optional `x-ops-key` header | always-on auth, or none | demo stays one command; ops routes can be locked with one env var | single shared secret, no roles; unset = open |
| Case-insensitive code lookup | strict uppercase-only | a retyped code still resolves; returned code stays uppercase | one normalisation step; entropy unchanged |

No random `nextAttemptAt` sweep is done for ordering beyond picking the earliest due delivery; the poll is 250 ms by default (correctness comes from the file, not from the poll).

## Tests

```
tests/test_codes.py    14  format, alphabet, 36^5 space, secrets default, collision retry, exhaustion
tests/test_store.py    12  create-on-missing, reload, copy isolation, no-op skip, failed write, corrupt/version/validator fail-fast, 100 concurrent mutations
tests/test_api.py      26  contract: 202/no code, GET (case ignored), 404/409/422, trimming, idempotent replay, ACK secret 401 + idempotency + rejections, health, 25 concurrent creates, 10 concurrent same-id, corrupt startup, operator list/detail (no ackSecret leaked), retry endpoint (live/expired lease, 409, 404), /metrics snapshot, computed needsAttention, rate limit 429 + Retry-After, ops-key guard, x-request-id echo/generate, UI served, OpenAPI completeness, /docs from local swagger assets (no CDN), vendor-asset fallback check
tests/test_worker.py   19  backoff growth/cap/jitter, claim/lease/expiry/DELIVERED skip, deliver_once awaiting-ack vs backoff vs connect error, ACK-during-send, loop retry with stable messageId, attempt fencing (success + failure), slow guest does not block others, semaphore caps concurrent sends, ackSecret in the message, attemptLog append + cap, stale attempt adds no log entry, attention log once at the threshold
tests/test_guest.py     8  inbox dedupe by messageId and code, offline/simulate/reset, switches survive restart, dropMessage (200, nothing stored), ACK carries the ackSecret, CORS for the local UI origin, guest OpenAPI document, guest /docs from local assets
tests/test_e2e.py      10  two real uvicorn servers: happy path, offline→online, lost ACK, message dropped behind a 200, slow ACK, /messages latency with delayed ACK, API restart, crashed-lease reclaim, duplicate/concurrent POSTs, UI/docs served over HTTP
```

Total: 89 passed in ~8 s. Timings are milliseconds via config, so nothing sleeps for real backoff; waits are bounded polls (`wait_until`), not fixed sleeps. E2E tests boot both processes on ephemeral ports and talk real localhost HTTP; the worker is disabled (`WORKER_ENABLED=0`) only for the HTTP-contract tests.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `PORT` | `3000` (API) / `3001` (guest) | listen port |
| `DATA_FILE` | `data/api_store.json` (API) / `data/guest_store.json` (guest) | JSON file |
| `GUEST_URL` | `http://127.0.0.1:3001` | where the worker delivers |
| `API_URL` | `http://127.0.0.1:3000` | where the guest sends ACKs |
| `POLL_MS` | `250` | worker poll interval |
| `BASE_BACKOFF_MS` / `MAX_BACKOFF_MS` / `JITTER_MS` | `500` / `30000` / `250` | retry backoff |
| `ACK_TIMEOUT_MS` | `1000` | wait for ACK after a 2xx before retrying the same message |
| `LEASE_MS` | `5000` | claim validity (crash recovery) |
| `MAX_CONCURRENT_SENDS` | `8` | semaphore bound on in-flight delivery sends (`1` = single-flight, head-of-line blocking) |
| `SEND_TIMEOUT_S` | `2` | HTTP timeout to the guest |
| `ACK_REQUEST_TIMEOUT_S` | `2` | guest's HTTP timeout when sending ACK |
| `WORKER_ENABLED` | `1` | `0` starts the API without the delivery worker |
| `ATTENTION_AFTER_ATTEMPTS` | `8` | undelivered deliveries at or above this attempt count get `needsAttention: true` (and one ERROR log when crossed); `0` disables |
| `ATTEMPT_LOG_LIMIT` | `25` | how many recent send outcomes `attemptLog` keeps per delivery |
| `SHUTDOWN_DRAIN_S` | `8` | how long shutdown waits for in-flight sends before cancelling the worker |
| `RATE_LIMIT_PER_MINUTE` | `120` | per-IP requests per minute for `POST /bookings` and, separately, `GET /{code}`; `0` disables |
| `OPS_API_KEY` | unset | when set, operator routes require `x-ops-key`; unset leaves them open |
| `LOG_LEVEL` | `INFO` | structured one-line logs to stderr |

Bind everything to `127.0.0.1`; no auth on guest routes, no TLS (local challenge); optionally lock operator routes with `OPS_API_KEY`. `.env.example` lists every variable; the processes read the environment only (no `.env` loader), so use `set -a; . ./.env; set +a` or pass the variables on the command line.

## Extras beyond the brief

- pytest suite incl. real two-process end-to-end tests (offline, lost ACK, restart, lease reclaim, concurrency)
- `scripts/demo.sh` — one command walks all failure scenarios with labeled output
- fault switches (`offline`, `dropAck`, `ackDelayMs`) persisted in the guest file, plus `/reset`
- `GET /health` on both services (counts, oldest pending age, worker tick)
- structured one-line logs with `reservationId`, `messageId`, `attempt`, `outcome`, plus one `http_request` line per request carrying the `x-request-id` (echoed or generated)
- `/docs` OpenAPI for both services (free with FastAPI)
- `idempotentReplay` flag and `409` on same-ID/different-guest
- `ackedAt` / `ackId` audit fields, `lastError` per delivery, capped `attemptLog` (recent send outcomes)
- per-delivery `ackSecret` echoed in the ACK (constant-time check, 401 on mismatch) — the code alone cannot acknowledge
- computed `needsAttention` on operator views + `/health` + `/metrics`, with one ERROR log at the threshold
- `dropMessage` fault switch (200, nothing stored, no ACK) alongside offline / dropAck / ackDelayMs
- operator endpoints `POST /bookings/{reservationId}/retry` and `GET /metrics` (counts, attempts histogram, time-to-ack p50/p95, worker counters)
- per-IP rate limiting on `POST /bookings` and `GET /{code}` (separate buckets, 429 + Retry-After), case-insensitive code lookup, optional `x-ops-key` on operator routes
- CI workflow (`.github/workflows/ci.yml`): pytest and the demo on a fresh checkout
- fail-fast on corrupt store file instead of starting empty
- `JITTER_MS`, `SEND_TIMEOUT_S`, `LEASE_MS`, `MAX_CONCURRENT_SENDS` tunable for tests and demo
- concurrent sends behind a semaphore (a slow guest holds one slot, not the worker)
- attempt-fenced post-send update (a send that outlives its lease cannot clobber the next claim)
- guest ACK sent from a background task, so `ackDelayMs` never delays `/messages`
- static routes declared first and a `[A-Z0-9]{5}` check in the handler (Starlette has no `regex` converter)
- simulator UI at `/ui/`: booking form, fault switches (offline / dropAck / ackDelayMs), live guest inbox and delivery list, no build step
- Swagger UI at `/docs` on both apps served from a vendored swagger-ui-dist copy (`ui/vendor/swagger-ui/`), so API docs work without a CDN; `/redoc` disabled for the same reason
- OpenAPI tags, summaries, descriptions, per-field descriptions and request examples on both apps
- operator endpoints `GET /bookings` and `GET /bookings/{reservationId}` for the UI (additive; the guest-facing contract is unchanged)
- CORS on the guest simulator for localhost origins so the UI and docs can call `:3001` directly

Not done on purpose (time-box): Docker image, hosted deployment, authentication on the guest-facing routes (the `ackSecret` guards only the ACK), and a distributed lock/limiter for more than one API process.

## Time & AI usage

> Fill these in honestly before submitting — they are personal statements.

- **Time spent:** ___ h ___ min (window: ___:___ – ___:___), inside the 48-hour window.
- **AI usage:** ___ (e.g. "drafted with an AI coding agent, then read, ran and edited every file; I can explain each module and why it exists").

## What I'd change at production scale

Replace the JSON snapshot with a transactional DB or a durable queue/outbox (row locks, `FOR UPDATE SKIP LOCKED`), run multiple stateless API workers (shared leases and a shared rate limiter), use a real push/email provider with delivery receipts, add retry caps + dead-letter for permanent failures, signed messages / mutual auth between guest and API, masking of `guest` in responses, OpenTelemetry traces on the existing `x-request-id`, and multi-region dedupe keyed by the same `messageId`. The state machine and message identity do not change.

## Interview quick answers

- **Why not SQLite?** "No database" — SQLite is one. JSON + atomic replace is transparent and crash-safe for this scale; the store is behind one class, so swapping it is local.
- **Crash between save and response?** Booking + pending delivery are already in the atomic file; a client retry with the same `reservationId` gets the same booking (`200`), no second code.
- **Never twice?** At-least-once transport with a stable `messageId`; the guest dedupes by `messageId` (and guards by code). Exactly-once visible effect, not exactly-once transport.
- **Was the ACK the response to POST /messages?** No. The 200 only means stored; the ACK is a separate call, which is what lets me simulate a lost ACK.
- **How do you know the ACK really came from the guest?** The delivery message carries a per-delivery `ackSecret` (32 random bytes, hex); the guest echoes it in the ACK body; the handler compares with `hmac.compare_digest` and returns `401` on a missing or wrong value. The code alone is not enough to acknowledge.
- **How do you know a delivery is stuck?** `needsAttention` is computed on read: undelivered and `attempts >= ATTENTION_AFTER_ATTEMPTS` (default 8). Crossing it logs one ERROR line; retries never stop. It is not a stored flag, so it cannot go stale.
- **Rate limiting?** In-process sliding 60 s window per client IP, separate buckets for `POST /bookings` and `GET /{code}`; `429` with `Retry-After`; `RATE_LIMIT_PER_MINUTE=0` disables. Per process only, which is fine for one API worker.
- **Why does lookup ignore case now?** A guest may retype the code from a message; `GET /k7m2q` resolves to `K7M2Q` (same for ACK). Storage and responses stay uppercase.
- **What does the retry endpoint do?** `POST /bookings/{id}/retry` sets `nextAttemptAt` to now so the next poll claims it; a live lease is kept (a send is in flight), an expired lease is cleared. `409` if already acknowledged.
- **Post-send race?** After the HTTP call the worker re-reads state under the lock and skips the update if the delivery is already `DELIVERED`.
- **Two workers?** Single process by design: the `asyncio.Lock` is in-process; the lease covers crashes. Multi-process needs a file lock or a DB.
- **Lease expires mid-send?** Another claim may resend the same `messageId`; acceptable at-least-once duplicate, guest dedupes. When the stale worker's HTTP call finally returns, the fenced post-send update (`attempts` must match the claimed attempt) leaves the new claim's lease alone.
- **Does a slow guest block other bookings?** No: the loop dispatches sends behind a semaphore (8 concurrent default) rather than awaiting each send in the loop body; one hanging guest holds one slot.
- **Does a slow ACK look like a timeout?** No: the guest returns 200 immediately after persisting and sends the ACK from a background task; `ackDelayMs` delays only the ACK, which the worker handles with its ack timeout and an idempotent retry.
- **Why not `GET /{code:regex(...)}`?** Starlette ships no regex converter (it raises `KeyError` at startup); static routes are declared first and the handler checks `[A-Z0-9]{5}` and returns 404.
- **Why two processes?** So "offline guest" is a stopped process and the ACK is a real HTTP call from a different device.

## Known limitations

- Single API worker only (`--workers 1`).
- No auth on the guest-facing routes; `guest` is visible to anyone with the 5-char code. The operator routes use one optional shared key (`OPS_API_KEY` → `x-ops-key`), not roles.
- The rate limiter is in-process memory: it resets on restart and is not shared between replicas. `GET /{code}` is limited per IP but a distributed attacker with many IPs can still enumerate codes over time.
- `ackSecret` travels in the message body over plain HTTP (localhost demo) and is hidden from operator views; it is not an HMAC signature, so it proves possession of the message, not the sender's identity.
- `attemptLog` keeps only the last `ATTEMPT_LOG_LIMIT` (25) outcomes per delivery; it is not an append-only audit log.
- Codes are stored and returned uppercase; lookup ignores case (`k7m2q` → `K7M2Q`).
- Guest ACK is best-effort and sent from a background task after `POST /messages` returns; if the API is down the ACK is logged as failed and the next retry re-ACKs. Pending ACK tasks are cancelled on guest shutdown.
- The delivery worker is one process with in-process leases: `MAX_CONCURRENT_SENDS` uses a semaphore, not distributed locks; two API processes would need a file lock or a database.
- Store format is versioned (`version: 1`) but there is no migration tool; a future incompatible shape fails fast with the file path.
- The UI and docs pages have no auth (localhost only) and the simulator UI's operator view displays confirmation codes on purpose — the out-of-band proof is the guest inbox, not secrecy from the operator.
- The guest simulator allows CORS from localhost origins only (`allow_origin_regex`), since the UI on `:3000` calls `:3001` directly.
