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

Tests (59, ~4 s, includes real two-server end-to-end tests):

```bash
.venv/bin/python -m pytest
```

### Simulator UI and API docs

  http://127.0.0.1:3000/ui/      booking flow simulator (static files in ui/, no build step)
  http://127.0.0.1:3000/docs     Swagger UI for the booking API
  http://127.0.0.1:3001/docs     Swagger UI for the guest simulator
  http://127.0.0.1:3000/openapi.json   the OpenAPI 3.1 document itself

The simulator page creates bookings through `POST /bookings`, shows the 202 body (no code), and
polls the guest inbox (`:3001/inbox`) and delivery list (`GET /bookings`) every second. Fault
switches (offline, dropAck, ackDelayMs) call `POST /simulate`, and "Reset guest device" calls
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
```

## Verified demo output

Captured from `./scripts/demo.sh` on this machine (2026-12-30, Python 3.14.9, FastAPI 0.170.8), abridged to the interesting lines. Re-run the script to see the full output live.

```
1. POST /bookings -> 202, no code in the response
  HTTP 202  {"reservationId":"R123","status":"pending_delivery","deliveryId":"7af1a920-..."}
  confirmationCode present in POST body: false

2. Guest inbox (out-of-band delivery, guest :3001)
  {"count":1,"messages":[{"messageId":"81657622-...","confirmationCode":"7A7GD","reservationId":"R123","duplicateDeliveries":0}]}

3. GET /7A7GD -> booking details once acknowledged
  {"reservationId":"R123","guest":"ana@example.com","confirmationCode":"7A7GD","deliveryStatus":"DELIVERED"}

4. Guest offline: POST returns 202, worker keeps retrying, nothing is lost
  R200 delivery:    {"status":"PENDING","attempts":3,"lastError":"guest returned HTTP 503"}

5. Guest back online: same message retried until acknowledged
  R200 delivery:    {"status":"DELIVERED","attempts":4,"lastError":null}
  guest inbox count: 2

6. Lost ACK: guest stored once, ACK dropped, worker retries the same messageId
  R300 delivery (retrying, no ACK yet): {"status":"PENDING","attempts":2,"lastError":null}
  R300 delivery:    {"status":"DELIVERED","attempts":3,"lastError":null}
  guest inbox count: 3  (one entry per confirmation)
  R300 inbox entry: {"confirmationCode":"EGUXC","duplicateDeliveries":2}

7. Repeated POST for R123 -> 200 replay, same delivery, no second code
  {"reservationId":"R123","status":"delivered","deliveryId":"7af1a920-...","idempotentReplay":true}
  bookings in store: 3   codes in store: 3
  different guest -> HTTP 409 {"detail":"reservationId 'R123' already exists with a different guest"}

8. API killed while R400 pending, restarted on the same JSON file
  R400 before kill: {"status":"PENDING","attempts":1,"lastError":"guest returned HTTP 503"}
  R400 after restart: {"status":"DELIVERED","attempts":2,"lastError":null}

9. GET /health
  {"status":"ok","bookings":4,"pending":0,"inFlight":0,"delivered":4,"workerRunning":true,...}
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
                                          ▼  POST guest:3001/messages {messageId, confirmationCode, ...}
                        guest: offline? 503 : store once (dedupe by messageId, guard by code)
                        guest returns 200 at once, then sends the ACK from a background task
                                          │
                                          ▼  POST api:3000/confirmations/{code}/ack {messageId, ...}
                          ACK handler: status = DELIVERED (idempotent on repeats)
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
  main.py      FastAPI app, lifespan (loads store, starts worker), routes
  service.py   business rules: idempotent creation, code+booking write, ACK transition, health summary
  store.py     async JSON file store: asyncio.Lock, copy-on-write, temp+fsync+os.replace
  worker.py    delivery loop (semaphore-bounded concurrent sends), lease claim, HTTP send, fenced state-aware update, capped backoff+jitter
  codes.py     alphabet, CSPRNG code generation, uniqueness retry
  models.py    Pydantic request/response models (HTTP contract only; stored records are dicts)
  config.py    env-driven settings
  errors.py    Conflict / NotFound mapped to 409 / 404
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
data/          runtime files (gitignored)
```

Module rules: routes contain no retry timing or file parsing; `service.py` never does network I/O; the store never holds its lock across an `await` on HTTP.

## API

### Booking API (port 3000)

| Request | Success | Errors |
| --- | --- | --- |
| `POST /bookings` `{reservationId, guest}` | `202` new; `200` repeat with same guest (`idempotentReplay: true`) | `422` invalid body; `409` same `reservationId`, different guest |
| `GET /{code}` | `200` `{reservationId, guest, confirmationCode, createdAt, deliveryStatus}` | `404` unknown / malformed code |
| `POST /confirmations/{code}/ack` `{messageId, reservationId, ackId?}` | `200` `{confirmationCode, deliveryStatus:"DELIVERED", alreadyDelivered}` | `404` unknown code; `409` messageId/reservationId mismatch; `422` invalid body |
| `GET /bookings` | `200` `{count, bookings[]}` operator view (status, attempts, lastError per booking) | — |
| `GET /bookings/{reservationId}` | `200` booking + full delivery record (messageId, lease, attempts, ackedAt) | `404` unknown reservationId |
| `GET /health` | `200` counts, oldest pending age, worker tick | — |

`POST /bookings` responses never contain the code. `reservationId` and `guest` are trimmed; `reservationId` ≤ 100 chars, `guest` ≤ 254. Codes are exactly `[A-Z0-9]{5}`, case-sensitive; `GET` with a wrong-shape or lowercase code returns `404`. Static routes are declared before `GET /{code}` and the handler validates the shape, so `/health`, `/bookings` and `/confirmations/...` can never be swallowed by the code route. `GET /bookings` and `GET /bookings/{reservationId}` are operator views for the simulator UI; the guest-facing contract is `POST /bookings` → guest → `GET /{code}`.

### Guest simulator (port 3001)

| Request | Purpose |
| --- | --- |
| `POST /messages` | Receive a confirmation. `503` while `offline=true` (nothing stored). Returns `{received, duplicate}` as soon as the inbox write is persisted; this 2xx is **not** the ACK. The ACK is sent afterwards from a background task (`ackDelayMs` delays only the ACK). |
| `GET /inbox` | `{count, messages[]}` — one entry per confirmation, each with `duplicateDeliveries` showing how many retries were absorbed. |
| `POST /simulate` | `{"offline": bool, "dropAck": bool, "ackDelayMs": int}` — partial updates allowed; persisted in the guest JSON file. |
| `POST /reset` | Clear inbox, dedupe map, fault switches. |
| `GET /health` | Liveness + inbox count + current switches. |

## Assumptions I made

1. **Channel** — simulated HTTP guest device (separate FastAPI process on `:3001`). `guest` is an opaque string; nothing is sent to a real service.
2. **Idempotency** — same `reservationId` + same `guest` → existing booking, same code, same delivery, `200` with `idempotentReplay: true`. Same ID + different guest → `409`. No second code or delivery, ever.
3. **ACK is explicit** — `POST /confirmations/{code}/ack` with the delivery's `messageId`. A `200` from `POST /messages` only means "stored"; the guest sends the ACK in the background after that 200 (never awaited in the handler). Only a matching ACK ends retries.
4. **Retries** — unlimited, no `FAILED` state: capped exponential backoff (base × 2^(attempt−1), cap 30 s) plus 0–250 ms jitter for send failures; after a 2xx without ACK the worker waits `ACK_TIMEOUT_MS` and retries the same `messageId`. Up to `MAX_CONCURRENT_SENDS` (8) sends run concurrently behind a semaphore, so a slow guest does not block other bookings.
5. **"Never twice"** — once in the guest's inbox, not once on the wire. Duplicate HTTP deliveries with the same `messageId` are acknowledged again but not stored or displayed again.
6. **No database** — plain JSON file per process, atomic replace, single API worker process (`--workers 1`; the lock is in-process). Data survives restarts.
7. **Code alphabet** — uppercase `A–Z` + digits `0–9`, 36⁵ = 60,466,176 codes, case-sensitive lookup, no ambiguous-character remapping (switch the alphabet in `api/codes.py` if a human must type it).
8. **`GET /:code` privacy** — returns `guest` (booking details were asked for). No auth; a 5-char code is brute-forceable at scale, so rate limiting/auth is the first production addition.
9. **Deliverable** — this repo, README with assumptions/decisions, `scripts/demo.sh`, pytest suite, no Docker, FastAPI on `:3000`, guest on `:3001`.
10. **Status code** — `202 Accepted` for a new booking because delivery is asynchronous; `201` would be defensible too, the important part is no code in the body.

## Failure scenarios and what I verified

| Scenario | How to reproduce | What happens | Covered by |
| --- | --- | --- | --- |
| Happy path | `POST /bookings`, watch `/inbox` and `GET /{code}` | one inbox entry, `attempts=1`, `DELIVERED` | e2e `test_happy_path_delivers_once_and_get_resolves` |
| Guest offline | `{"offline":true}`, create booking, wait, `{"offline":false}` | 202 at once; `PENDING` with `lastError: guest returned HTTP 503` and growing `attempts`; delivered after coming online; inbox untouched while offline | e2e `test_offline_guest_is_retried_until_online` |
| Lost ACK | `{"dropAck":true}`, create, re-enable | guest stores once, retries keep arriving (`duplicateDeliveries` grows), inbox stays at 1, delivered once an ACK gets through | e2e `test_lost_ack_is_retried_and_inbox_stays_at_one` |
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

No random `nextAttemptAt` sweep is done for ordering beyond picking the earliest due delivery; the poll is 250 ms by default (correctness comes from the file, not from the poll).

## Tests

```
tests/test_codes.py    14  format, alphabet, 36^5 space, secrets default, collision retry, exhaustion
tests/test_store.py    12  create-on-missing, reload, copy isolation, no-op skip, failed write, corrupt/version/validator fail-fast, 100 concurrent mutations
tests/test_api.py      20  contract: 202/no code, GET, 404/409/422, trimming, idempotent replay, ACK idempotency and rejections, health, 25 concurrent creates, 10 concurrent same-id, corrupt startup, operator list/detail, UI served, OpenAPI completeness, /docs from local swagger assets (no CDN), vendor-asset fallback check
tests/test_worker.py   16  backoff growth/cap/jitter, claim/lease/expiry/DELIVERED skip, deliver_once awaiting-ack vs backoff vs connect error, ACK-during-send, loop retry with stable messageId, attempt fencing (success + failure), slow guest does not block others, semaphore caps concurrent sends
tests/test_guest.py     6  inbox dedupe by messageId and code, offline/simulate/reset, switches survive restart, CORS for the local UI origin, guest OpenAPI document, guest /docs from local assets
tests/test_e2e.py       9  two real uvicorn servers: happy path, offline→online, lost ACK, slow ACK, /messages latency with delayed ACK, API restart, crashed-lease reclaim, duplicate/concurrent POSTs, UI/docs served over HTTP
```

Total: 77 passed in ~6 s. Timings are milliseconds via config, so nothing sleeps for real backoff; waits are bounded polls (`wait_until`), not fixed sleeps. E2E tests boot both processes on ephemeral ports and talk real localhost HTTP; the worker is disabled (`WORKER_ENABLED=0`) only for the HTTP-contract tests.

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
| `LOG_LEVEL` | `INFO` | structured one-line logs to stderr |

Bind everything to `127.0.0.1`; no auth, no TLS (local challenge). `.env.example` lists every variable; the processes read the environment only (no `.env` loader), so use `set -a; . ./.env; set +a` or pass the variables on the command line.

## Extras beyond the brief

- pytest suite incl. real two-process end-to-end tests (offline, lost ACK, restart, lease reclaim, concurrency)
- `scripts/demo.sh` — one command walks all failure scenarios with labeled output
- fault switches (`offline`, `dropAck`, `ackDelayMs`) persisted in the guest file, plus `/reset`
- `GET /health` on both services (counts, oldest pending age, worker tick)
- structured one-line logs with `reservationId`, `messageId`, `attempt`, `outcome`
- `/docs` OpenAPI for both services (free with FastAPI)
- `idempotentReplay` flag and `409` on same-ID/different-guest
- `ackedAt` / `ackId` audit fields, `lastError` per delivery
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

Not done on purpose (time-box): browser UI, Docker, rate limiting, auth, metrics endpoint. They are the first things I would add with more time (see below).

## Time & AI usage

> Fill these in honestly before submitting — they are personal statements.

- **Time spent:** ___ h ___ min (window: ___:___ – ___:___), inside the 48-hour window.
- **AI usage:** ___ (e.g. "drafted with an AI coding agent, then read, ran and edited every file; I can explain each module and why it exists").

## What I'd change at production scale

Replace the JSON snapshot with a transactional DB or a durable queue/outbox (row locks, `FOR UPDATE SKIP LOCKED`), run multiple stateless API workers, use a real push/email provider with delivery receipts, add retry caps + dead-letter for permanent failures, auth between guest and API (shared secret / signed messages), per-IP rate limiting on `GET /:code`, masking of `guest` in responses, metrics/tracing, and multi-region dedupe keyed by the same `messageId`. The state machine and message identity do not change.

## Interview quick answers

- **Why not SQLite?** "No database" — SQLite is one. JSON + atomic replace is transparent and crash-safe for this scale; the store is behind one class, so swapping it is local.
- **Crash between save and response?** Booking + pending delivery are already in the atomic file; a client retry with the same `reservationId` gets the same booking (`200`), no second code.
- **Never twice?** At-least-once transport with a stable `messageId`; the guest dedupes by `messageId` (and guards by code). Exactly-once visible effect, not exactly-once transport.
- **Was the ACK the response to POST /messages?** No. The 200 only means stored; the ACK is a separate call, which is what lets me simulate a lost ACK.
- **Post-send race?** After the HTTP call the worker re-reads state under the lock and skips the update if the delivery is already `DELIVERED`.
- **Two workers?** Single process by design: the `asyncio.Lock` is in-process; the lease covers crashes. Multi-process needs a file lock or a DB.
- **Lease expires mid-send?** Another claim may resend the same `messageId`; acceptable at-least-once duplicate, guest dedupes. When the stale worker's HTTP call finally returns, the fenced post-send update (`attempts` must match the claimed attempt) leaves the new claim's lease alone.
- **Does a slow guest block other bookings?** No: the loop dispatches sends behind a semaphore (8 concurrent default) rather than awaiting each send in the loop body; one hanging guest holds one slot.
- **Does a slow ACK look like a timeout?** No: the guest returns 200 immediately after persisting and sends the ACK from a background task; `ackDelayMs` delays only the ACK, which the worker handles with its ack timeout and an idempotent retry.
- **Why not `GET /{code:regex(...)}`?** Starlette ships no regex converter (it raises `KeyError` at startup); static routes are declared first and the handler checks `[A-Z0-9]{5}` and returns 404.
- **Why two processes?** So "offline guest" is a stopped process and the ACK is a real HTTP call from a different device.

## Known limitations

- Single API worker only (`--workers 1`).
- No auth; `guest` is visible to anyone with the 5-char code.
- Uppercase-only, case-sensitive codes: retyping `k7m2q` returns 404 by design.
- Guest ACK is best-effort and sent from a background task after `POST /messages` returns; if the API is down the ACK is logged as failed and the next retry re-ACKs. Pending ACK tasks are cancelled on guest shutdown.
- The delivery worker is one process with in-process leases: `MAX_CONCURRENT_SENDS` uses a semaphore, not distributed locks; two API processes would need a file lock or a database.
- Store format is versioned (`version: 1`) but there is no migration tool; a future incompatible shape fails fast with the file path.
- The UI and docs pages have no auth (localhost only) and the simulator UI's operator view displays confirmation codes on purpose — the out-of-band proof is the guest inbox, not secrecy from the operator.
- The guest simulator allows CORS from localhost origins only (`allow_origin_regex`), since the UI on `:3000` calls `:3001` directly.
