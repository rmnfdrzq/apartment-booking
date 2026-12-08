# Event Catalogue and Delivery Semantics

Both services exchange domain events through one durable RabbitMQ topic
exchange and never read each other's database. This document is the contract
between the two deployables; the machine-readable schemas live in
[`contracts/events`](../contracts/events).

## Envelope

Every message body is one JSON object:

| Field | Type | Meaning |
| :--- | :--- | :--- |
| `event_id` | UUID string | Unique id of this event; the consumer deduplication key. |
| `event_type` | string | Routing key, e.g. `booking.created`. |
| `schema_version` | integer | Version of the `data` schema, starting at `1`. |
| `occurred_at` | ISO-8601 UTC string | When the business fact happened. |
| `producer` | string | `bookings-service` or `apartments-service`. |
| `aggregate_id` | string | Booking id or apartment id. |
| `aggregate_version` | integer | Monotonic per aggregate; consumers reject values that are not greater than the stored version. |
| `correlation_id` | string or null | Request id that caused the fact; kept across service hops. |
| `trace_id` | 32-hex string | W3C trace id when tracing is enabled. |
| `traceparent` | string or null | Optional W3C `traceparent`; also sent as an AMQP header. |
| `data` | object | Event-specific payload, validated by the schema for `event_type`. |

The same envelope is validated before publishing (outbox relay) and before
applying (consumer), so a malformed or unknown event is never projected.

## Events

| Event | Producer | Consumer | Payload (`data`) |
| :--- | :--- | :--- | :--- |
| `booking.created` | bookings-service | apartments-service | `booking_id`, `apartment_id`, `start_date`, `end_date`, `status`, `total_price`, `version` |
| `booking.updated` | bookings-service | apartments-service | same as `booking.created`, with the new dates/price and incremented `version` |
| `booking.cancelled` | bookings-service | apartments-service | same fields, `status = CANCELLED` |
| `apartment.deleted` | apartments-service | bookings-service | `apartment_id` |

Only `CONFIRMED` and `CANCELLED` bookings are published; `CANCELLED` rows stay
in the occupancy projection so search can ignore them while the delete guard
still sees the history it needs.

## Topology

```text
exchange:        apartment-booking           (topic, durable)
dead-letter:     apartment-booking.dlx       (fanout, durable)
dead-letter q:   apartment-booking.dead-letter
queues:          apartments.booking-events   <- booking.created|updated|cancelled
                 bookings.apartment-events   <- apartment.deleted
```

Every consumer queue declares `x-dead-letter-exchange: apartment-booking.dlx`.
A message that is rejected is dead-lettered; a message that is acknowledged is
gone. Retries are explicit republishes, so the broker never redelivers forever.

## Delivery guarantees

- **Transactional outbox.** A booking write and its event row commit in the same
  SQLite transaction. If the broker is down, the API still returns success and
  the relay publishes later; no committed booking can lose its event.
- **At-least-once delivery.** The relay may publish a row twice if it crashes
  between publish and `published_at`. Consumers tolerate this.
- **Deduplication.** `processed_events.event_id` is a primary key; a repeated
  event is acknowledged without touching the projection.
- **Ordering.** `aggregate_version` is monotonic per booking. An event that is
  not newer than the stored version is ignored, so a late/duplicate update
  cannot revert newer dates or status.
- **Retry.** On a transient failure the consumer waits `1 × 2^attempt` seconds
  (1 s, 2 s, 4 s), republishes with an incremented `x-retry-count`, and only then
  acknowledges the original. After three retries the message is rejected into
  the DLQ. Invalid payloads are rejected immediately without retrying.
- **Retention.** Published outbox rows are pruned after 7 days; processed event
  ids after 30 days. Both windows are much larger than any realistic broker or
  replay delay. `Idempotency-Key` responses are kept for 7 days and pruned on
  the next idempotent booking write, so a same-key retry inside that window
  replays the original `201` without inserting a second booking.

## Replaying the DLQ

Inspect first, then replay:

```bash
docker compose exec -e RABBITMQ_URL=amqp://app:app@rabbitmq/ bookings-service \
  python scripts/replay_dlq.py --dry-run
docker compose exec -e RABBITMQ_URL=amqp://app:app@rabbitmq/ bookings-service \
  python scripts/replay_dlq.py
```

The script republishes each DLQ message to the main exchange with its original
routing key, clears `x-retry-count` so the message gets a fresh retry budget,
and acknowledges it only after the publisher confirms the replay. Consumers
deduplicate, so replaying an event that was already applied is harmless.

## Rebuilding the occupancy projection

If events were lost or the projection drifted, rebuild it from the authoritative
feed instead of replaying history:

```bash
python scripts/rebuild_projection.py
```

This script empties `apartment_occupancy` and pages through
`GET /internal/bookings/occupancy` on bookings-service, restoring the same rows
the consumer would have produced. The incremental consumer remains the normal
path; the rebuild is the reconciliation path.

## Schema evolution

- Adding an optional field is backward compatible; keep `schema_version`.
- A breaking change to `data` increments `schema_version` and ships a new schema
  under `contracts/events`; deploy the consumer before the producer.
- Removing or renaming a field is a breaking change; never reuse a version.
- Both services fail closed on an unknown `event_type` or an invalid payload:
  the message goes to the DLQ and is visible to operators.
