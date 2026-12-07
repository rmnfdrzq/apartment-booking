# Target Architecture — Independent Services

This document records the decisions executed by
[`dev_plans/checkpoint-6-independent-microservices/plan.md`](../dev_plans/checkpoint-6-independent-microservices/plan.md).

## Ownership

| Service | Owns | Database | Public paths |
| :--- | :--- | :--- | :--- |
| `apartments-service` | apartment catalog, availability read model | `apartments.db` on `apartments_data` | `/apartments*` |
| `bookings-service` | bookings, outbox | `bookings.db` on `bookings_data` | `/bookings*` |

No service opens, migrates, or queries the other service's database.

## Communication matrix

| Caller | Interaction | Mechanism | Consistency |
| :--- | :--- | :--- | :--- |
| `bookings-service` | validate apartment + read price | `GET /internal/apartments/{id}/quote` | synchronous, authoritative |
| `apartments-service` | count active bookings for an apartment | `GET /internal/apartments/{id}/active-bookings` | synchronous, fail closed |
| `apartments-service` | purge cancelled/finished bookings | `DELETE /internal/apartments/{id}/bookings` | synchronous, idempotent |
| `bookings-service` → broker | `booking.created/updated/cancelled` | RabbitMQ topic exchange | at-least-once |
| `apartments-service` → broker | `apartment.deleted` | RabbitMQ topic exchange | at-least-once |
| `apartments-service` | availability search | local `booking_occupancy` projection | eventual |

## Event envelope

```json
{
  "event_id": "uuid",
  "event_type": "booking.created",
  "schema_version": 1,
  "occurred_at": "2026-12-07T12:00:00Z",
  "producer": "bookings-service",
  "aggregate_id": "booking-uuid",
  "aggregate_version": 3,
  "correlation_id": "request-id",
  "traceparent": "00-...-...-01",
  "data": {}
}
```

Routing keys: `booking.created`, `booking.updated`, `booking.cancelled`, `apartment.deleted`.
Exchange: `apartment-booking` (durable topic). Every queue has a dead-letter queue.

Consumers deduplicate by `event_id` and ignore events whose `aggregate_version` is not
greater than the stored version.

## Apartment deletion state machine

```
ACTIVE --DELETE /apartments/{id}--> DELETING
DELETING --active bookings > 0--> ACTIVE + 409
DELETING --active bookings = 0--> purge bookings --> hard delete --> publish apartment.deleted --> 204
DELETING --dependency unavailable--> DELETING + 503 (safe to retry)
```

Public reads treat `DELETING` as absent. The quote endpoint rejects `DELETING`
apartments, so a booking cannot be confirmed between the check and the hard delete.

## Failure policy

- synchronous dependency unavailable → `503`, never a stale success;
- broker unavailable → booking writes still succeed through the outbox;
- projection lag → search is eventually consistent, booking creation stays authoritative;
- internal endpoints are blocked at the gateway and require `X-Internal-Token`.
