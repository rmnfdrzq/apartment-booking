#!/usr/bin/env bash
#
# Demonstrate the asynchronous half of the architecture:
#   1. create an apartment and a booking through the gateway;
#   2. show that availability search converges through the booking.* projection;
#   3. show the booking event in the RabbitMQ queue;
#   4. print the Jaeger trace for the booking request.
#
# Usage:
#   ./scripts/demo_events.sh                       # docker compose defaults
#   BASE_URL=http://127.0.0.1:8000 ./scripts/demo_events.sh
#
# Requires: bash 3.2+, curl and python3 (standard library only). The script
# assumes the Compose stack is running (RabbitMQ and Jaeger included); it is a
# companion to demo.sh, which needs no broker.

set -euo pipefail

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
    sed -n '3,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0
fi

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
RABBITMQ_MGMT_URL="${RABBITMQ_MGMT_URL:-http://127.0.0.1:15672}"
RABBITMQ_USER="${RABBITMQ_USER:-app}"
RABBITMQ_PASSWORD="${RABBITMQ_PASSWORD:-app}"
JAEGER_URL="${JAEGER_URL:-http://127.0.0.1:16686}"
PY="${PY:-python3}"

GREEN=$'\033[32m'; RED=$'\033[31m'; DIM=$'\033[2m'; BOLD=$'\033[1m'; OFF=$'\033[0m'
if [ -t 1 ] && [ "${NO_COLOR:-}" = "" ]; then :; else
    GREEN=""; RED=""; DIM=""; BOLD=""; OFF=""
fi

pass() { printf '  %s✔%s %s\n' "$GREEN" "$OFF" "$1"; }
fail() { printf '  %s✘%s %s\n' "$RED" "$OFF" "$1"; exit 1; }
step() { printf '\n%s%s%s\n' "$BOLD" "$1" "$OFF"; }

json() { # json <expression>  (reads JSON from stdin)
    "$PY" -c "import json, sys; data = json.load(sys.stdin); print($1)"
}

api() { # api <method> <path> [body]
    local method="$1" path="$2" body="${3:-}"
    if [ -n "$body" ]; then
        curl -fsS -X "$method" "$BASE_URL$path" \
            -H 'Content-Type: application/json' -d "$body"
    else
        curl -fsS -X "$method" "$BASE_URL$path"
    fi
}

start_date="$("$PY" -c 'from datetime import date, timedelta; print(date.today() + timedelta(days=30))')"
end_date="$("$PY" -c 'from datetime import date, timedelta; print(date.today() + timedelta(days=33))')"

step "0. Gateway is reachable"
curl -fsS "$BASE_URL/health" >/dev/null || fail "gateway at $BASE_URL is not answering"
pass "GET /health -> 200"

step "1. Create an apartment and a booking"
apartment_id="$(api POST /apartments '{
    "title": "Event Demo Loft",
    "address": "Via Eventi 1, Bolzano",
    "price_per_night": 120,
    "max_guests": 2
}' | json 'data["id"]')"
pass "apartment $apartment_id created"

booking_id="$(api POST /bookings "{
    \"apartment_id\": \"$apartment_id\",
    \"guest_name\": \"Event Demo Guest\",
    \"guest_email\": \"events@example.com\",
    \"start_date\": \"$start_date\",
    \"end_date\": \"$end_date\"
}" | json 'data["id"]')"
pass "booking $booking_id created for $start_date..$end_date"

step "2. Search converges through the booking.* projection"
available=""
for _ in $(seq 1 20); do
    available="$(api GET "/apartments/search?start_date=$start_date&end_date=$end_date" \
        | "$PY" -c 'import json, sys; ids = [row["id"] for row in json.load(sys.stdin)]; print("yes" if sys.argv[1] in ids else "no")' "$apartment_id")"
    [ "$available" = "no" ] && break
    sleep 0.25
done
[ "$available" = "no" ] || fail "apartment $apartment_id is still offered after 5 s (is the consumer running?)"
pass "apartment no longer offered for the booked dates"

step "3. The event travelled through RabbitMQ"
queue_json=""
if queue_json="$(curl -fsS -u "$RABBITMQ_USER:$RABBITMQ_PASSWORD" \
    "$RABBITMQ_MGMT_URL/api/queues/%2F/apartments.booking-events" 2>/dev/null)"; then
    published="$(printf '%s' "$queue_json" | json 'data.get("message_stats", {}).get("publish", 0)')"
    messages="$(printf '%s' "$queue_json" | json 'data.get("messages", 0)')"
    consumers="$(printf '%s' "$queue_json" | json 'data.get("consumers", 0)')"
    pass "queue apartments.booking-events: published=$published pending=$messages consumers=$consumers"
else
    printf '  %s!%s RabbitMQ management API not reachable at %s; skipping queue inspection\n' \
        "$DIM" "$OFF" "$RABBITMQ_MGMT_URL"
fi

step "4. The trace is available in Jaeger"
trace_id=""
if trace_json="$(curl -fsS "$JAEGER_URL/api/traces?service=bookings-service&limit=20&lookback=1h" 2>/dev/null)"; then
    trace_id="$(printf '%s' "$trace_json" | "$PY" -c '
import json, sys
data = json.load(sys.stdin).get("data") or []
for trace in data:
    spans = trace.get("spans") or []
    if any("POST /bookings" in (span.get("operationName") or "") for span in spans):
        print(trace.get("traceID", ""))
        break
')"
fi
if [ -n "$trace_id" ]; then
    pass "booking trace: $JAEGER_URL/trace/$trace_id"
else
    printf '  %s!%s No booking trace found; open %s and choose service bookings-service\n' \
        "$DIM" "$OFF" "$JAEGER_URL/search?service=bookings-service&limit=20&lookback=1h"
fi

step "5. Cleanup"
api POST "/bookings/$booking_id/cancel" >/dev/null
api DELETE "/apartments/$apartment_id" >/dev/null
pass "booking cancelled and apartment removed"

printf '\n%sEvent demo complete.%s\n' "$GREEN" "$OFF"
printf '%sRabbitMQ UI: %s  |  Jaeger UI: %s%s\n' "$DIM" "$RABBITMQ_MGMT_URL" "$JAEGER_URL" "$OFF"
