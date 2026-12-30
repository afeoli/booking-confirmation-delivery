#!/usr/bin/env bash
# Starts both services on 127.0.0.1 and walks the failure scenarios live.
#   ./scripts/demo.sh            (uses port 3000/3001, data under data/demo/)
set -euo pipefail

cd "$(dirname "$0")/.."
if [[ -z "${PY:-}" ]]; then
  if [[ -x .venv/bin/python ]]; then PY=.venv/bin/python; else PY=python3; fi
fi
API_PORT=${API_PORT:-3000}
GUEST_PORT=${GUEST_PORT:-3001}
DEMO_DIR=${DEMO_DIR:-data/demo}
API="http://127.0.0.1:${API_PORT}"
GUEST="http://127.0.0.1:${GUEST_PORT}"
STORE="${DEMO_DIR}/api_store.json"
API_PID=""
GUEST_PID=""
HTTP_CODE=""
BODY=""

step() { printf '\n----------------------------------------------------------------\n%s\n----------------------------------------------------------------\n' "$*"; }
say()  { printf '  %s\n' "$*"; }

request() { # method url [json body] -> sets HTTP_CODE, BODY
  local method=$1 url=$2 data=${3:-} out
  if [[ -n "$data" ]]; then
    out=$(curl -sS -w $'\n%{http_code}' -X "$method" -H 'content-type: application/json' -d "$data" "$url")
  else
    out=$(curl -sS -w $'\n%{http_code}' -X "$method" "$url")
  fi
  HTTP_CODE=${out##*$'\n'}
  BODY=${out%$'\n'*}
}

show() {
  printf '  HTTP %s\n' "$HTTP_CODE"
  if command -v jq >/dev/null 2>&1; then jq . <<<"$BODY" | sed 's/^/  /'; else printf '  %s\n' "$BODY"; fi
}

wait_http() { # url [seconds]
  local url=$1
  local limit=${2:-10}
  local deadline=$((SECONDS + limit))
  until curl -fsS "$url" >/dev/null 2>&1; do
    if (( SECONDS > deadline )); then
      printf 'timeout waiting for %s\n' "$url" >&2
      tail -n 20 "${DEMO_DIR}/api.log" 2>/dev/null || true
      exit 1
    fi
    sleep 0.1
  done
}

wait_until() { # description seconds jq-expr url
  local what=$1
  local limit=$2
  local expr=$3
  local url=$4
  local deadline=$((SECONDS + limit))
  local body
  while :; do
    body=$(curl -fsS "$url" 2>/dev/null || echo '{}')
    if [[ "$(jq -r "$expr" <<<"$body" 2>/dev/null)" == "true" ]]; then return 0; fi
    if (( SECONDS > deadline )); then
      printf 'TIMEOUT waiting for %s (%s)\n' "$what" "$expr" >&2
      return 1
    fi
    sleep 0.1
  done
}

wait_store() { # description seconds jq-expr
  local what=$1
  local limit=$2
  local expr=$3
  local deadline=$((SECONDS + limit))
  while :; do
    if [[ "$(jq -r "$expr" "$STORE" 2>/dev/null)" == "true" ]]; then return 0; fi
    if (( SECONDS > deadline )); then
      printf 'TIMEOUT waiting for %s (%s)\n' "$what" "$expr" >&2
      return 1
    fi
    sleep 0.1
  done
}

delivery_summary() { jq -c ".bookings.$1.delivery | {status, attempts, lastError}" "$STORE"; }
inbox_count()     { curl -fsS "$GUEST/inbox" | jq -r '.count'; }

start_api() {
  DATA_FILE="$STORE" GUEST_URL="$GUEST" LOG_LEVEL=INFO \
    POLL_MS=100 BASE_BACKOFF_MS=300 MAX_BACKOFF_MS=2000 ACK_TIMEOUT_MS=800 LEASE_MS=3000 \
    "$PY" -m uvicorn api.main:app --host 127.0.0.1 --port "$API_PORT" --workers 1 --log-level warning \
    >>"${DEMO_DIR}/api.log" 2>&1 &
  API_PID=$!
  wait_http "$API/health"
}

stop_pid() { # pid — TERM children and the process, wait up to 3s, then KILL
  local pid=$1 i
  [[ -n "$pid" ]] || return 0
  pkill -TERM -P "$pid" 2>/dev/null || true
  kill -TERM "$pid" 2>/dev/null || true
  for i in $(seq 1 30); do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 0.1
  done
  pkill -KILL -P "$pid" 2>/dev/null || true
  kill -KILL "$pid" 2>/dev/null || true
}

stop_api() {
  stop_pid "$API_PID"
  wait "$API_PID" 2>/dev/null || true
  API_PID=""
}

cleanup() {
  stop_pid "$API_PID"
  stop_pid "$GUEST_PID"
  wait 2>/dev/null || true
}
trap cleanup EXIT

rm -rf "$DEMO_DIR"
mkdir -p "$DEMO_DIR"

step "Starting guest simulator :${GUEST_PORT} and booking API :${API_PORT} (fresh data in ${DEMO_DIR}/)"
DATA_FILE="${DEMO_DIR}/guest_store.json" API_URL="$API" LOG_LEVEL=INFO \
  "$PY" -m uvicorn guest.main:app --host 127.0.0.1 --port "$GUEST_PORT" --log-level warning \
  >>"${DEMO_DIR}/guest.log" 2>&1 &
GUEST_PID=$!
wait_http "$GUEST/health"
start_api
say "both healthy"
say "simulator UI: ${API}/ui/   API docs: ${API}/docs"

step "1. POST /bookings  ->  202, no confirmation code in the response"
request POST "$API/bookings" '{"reservationId":"R123","guest":"ana@example.com"}'
show
say "confirmationCode present in POST body: $(jq -r 'has("confirmationCode")' <<<"$BODY")"

step "2. Guest inbox (out-of-band delivery), guest simulator on :${GUEST_PORT}"
wait_until "guest inbox to have 1 message" 10 '.count == 1' "$GUEST/inbox"
request GET "$GUEST/inbox"
show
CODE=$(jq -r '.messages[0].confirmationCode' <<<"$BODY")
say "confirmation code came from the guest inbox: ${CODE}"

step "3. GET /${CODE}  ->  booking details once the guest has acknowledged"
wait_until "delivery to be DELIVERED" 10 '.deliveryStatus == "DELIVERED"' "$API/${CODE}"
request GET "$API/${CODE}"
show

step "4. Guest offline: POST returns 202, worker keeps retrying, nothing is lost"
request POST "$GUEST/simulate" '{"offline":true}'
say "guest offline=true"
request POST "$API/bookings" '{"reservationId":"R200","guest":"bob@example.com"}'
show
say "waiting 1.5s while the worker retries..."
sleep 1.5
say "guest inbox count: $(inbox_count)"
say "R200 delivery:    $(delivery_summary R200)"

step "5. Guest back online: the same message is retried until acknowledged"
request POST "$GUEST/simulate" '{"offline":false}'
say "guest offline=false"
wait_store "R200 to be DELIVERED" 15 '.bookings.R200.delivery.status == "DELIVERED"'
say "R200 delivery:    $(delivery_summary R200)"
say "guest inbox count: $(inbox_count)"

step "6. Lost ACK: guest stored the message once, ACK is dropped; worker retries the same messageId"
request POST "$GUEST/simulate" '{"dropAck":true}'
say "guest dropAck=true"
request POST "$API/bookings" '{"reservationId":"R300","guest":"carol@example.com"}'
show
wait_store "R300 to have >= 2 attempts and no ACK" 10 '.bookings.R300.delivery.status == "PENDING" and .bookings.R300.delivery.attempts >= 2'
say "R300 delivery (retrying, no ACK yet): $(delivery_summary R300)"
say "guest inbox count: $(inbox_count)"
request POST "$GUEST/simulate" '{"dropAck":false}'
say "guest dropAck=false"
wait_store "R300 to be DELIVERED" 15 '.bookings.R300.delivery.status == "DELIVERED"'
say "R300 delivery:    $(delivery_summary R300)"
say "guest inbox count: $(inbox_count)  (one entry per confirmation)"
say "R300 inbox entry: $(curl -fsS "$GUEST/inbox" | jq -c '.messages[] | select(.reservationId=="R300") | {confirmationCode, duplicateDeliveries}')"

step "7. Message lost behind a 200: guest stores nothing, sends no ACK, worker retries the same messageId"
request POST "$GUEST/simulate" '{"dropMessage":true}'
say "guest dropMessage=true"
request POST "$API/bookings" '{"reservationId":"R350","guest":"frank@example.com"}'
show
wait_store "R350 retried after dropped message" 10 '.bookings.R350.delivery.attempts >= 2'
say "R350 delivery (200s, nothing stored): $(delivery_summary R350)"
say "guest inbox count: $(inbox_count)   (unchanged: the 200 was empty)"
request POST "$GUEST/simulate" '{"dropMessage":false}'
say "guest dropMessage=false"
wait_store "R350 to be DELIVERED" 15 '.bookings.R350.delivery.status == "DELIVERED"'
say "R350 delivery:    $(delivery_summary R350)"
say "guest inbox count: $(inbox_count)"
say "R350 attemptLog:  $(jq -c '.bookings.R350.delivery.attemptLog' "$STORE")"

step "8. Repeated POST for R123 -> 200 replay, same delivery, no second code; different guest -> 409"
request POST "$API/bookings" '{"reservationId":"R123","guest":"ana@example.com"}'
show
say "bookings in store: $(jq '.bookings | length' "$STORE")   codes in store: $(jq '.codes | length' "$STORE")"
request POST "$API/bookings" '{"reservationId":"R123","guest":"someone-else@example.com"}'
show

step "9. API killed while R400 is pending; restart resumes delivery from the JSON file"
request POST "$GUEST/simulate" '{"offline":true}'
request POST "$API/bookings" '{"reservationId":"R400","guest":"dave@example.com"}'
show
wait_store "R400 first attempt" 10 '.bookings.R400.delivery.attempts >= 1'
say "R400 before kill (claimed or retrying, not acked): $(delivery_summary R400)"
stop_api
say "API stopped. Guest comes back online, API restarted on the same ${STORE}"
request POST "$GUEST/simulate" '{"offline":false}'
start_api
wait_store "R400 to be DELIVERED after restart" 15 '.bookings.R400.delivery.status == "DELIVERED"'
say "R400 after restart: $(delivery_summary R400)"
say "guest inbox count: $(inbox_count)"

step "10. Operator views: attemptLog, /metrics, and retry on an already-acknowledged booking"
request GET "$API/bookings/R300"
say "R300 delivery (attemptLog keeps the send outcomes): $(jq -c '.delivery | {status, attempts, lastError, attemptLog}' <<<"$BODY")"
request POST "$API/bookings/R300/retry"
show
request GET "$API/metrics"
show

step "11. GET /health"
request GET "$API/health"
show

step "Done. Service logs: ${DEMO_DIR}/api.log and ${DEMO_DIR}/guest.log"
