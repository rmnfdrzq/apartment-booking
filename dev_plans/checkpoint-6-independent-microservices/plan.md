# Implementation Plan: Checkpoint 6 — Independent Microservices with a Database per Service

**Document Path:** `/dev_plans/checkpoint-6-independent-microservices/plan.md`
**Phase:** `feature/checkpoint-6-independent-microservices`
**Milestone:** Two independently deployable services, each owning its database, connected by internal APIs and asynchronous events instead of a shared SQLite file
**Status:** Completed (Stages 1-9 implemented; live Docker walkthrough runs in CI)

---

## 1. Goal

Replace the current "modular monolith split at deployment time" with **two genuinely independent services**:

1. `apartments-service` owns the apartment catalog and its own database (`apartments.db`).
2. `bookings-service` owns reservations and its own database (`bookings.db`).
3. Neither service reads or writes the other's tables. There is no shared volume, no shared `DATABASE_URL`, and no cross-service foreign key.
4. Cross-service data is obtained in exactly two ways:
   - **synchronously** over private HTTP endpoints when the answer must be correct at request time (apartment existence/price, active-booking guard before deletion);
   - **asynchronously** through RabbitMQ events when a local, eventually consistent projection is enough (availability search).
5. The public API contract and the web UI stay unchanged: the same 7 paths / 12 operations, the same gateway URL, the same user-visible behaviour for US1–US4.
6. Every service can be built, tested, migrated, deployed, and restarted on its own. Removing one service from `docker-compose.yml` must not break the other's build.
7. Failures are explicit: if a synchronous dependency is unavailable, the caller returns `503` instead of silently writing wrong data. If the broker is unavailable, booking writes still succeed (outbox) and search catches up later.
8. The result stays observable: one trace covers gateway → service → synchronous dependency, and asynchronous consumers are linked to the producing span in Jaeger.

### In scope

- Physical split of the database into two stores with separate volumes and migrations.
- Internal HTTP API layer with authentication, timeouts, and a fail-closed policy.
- RabbitMQ topic exchange, transactional outbox, idempotent consumers, retries, and a dead-letter queue.
- A `booking_occupancy` read model in `apartments-service` for US3 (availability search).
- A soft-delete protocol that closes the race between "delete apartment" and "create booking".
- Per-service Dockerfiles, dependency sets, migration directories, test suites, and coverage gates.
- Trace propagation over HTTP and AMQP; one end-to-end trace in Jaeger.

### Out of scope for this checkpoint

- Migrating from SQLite to PostgreSQL, Kubernetes, service mesh, or multi-region deployment.
- End-user authentication/authorisation. The existing API remains anonymous.
- Multiple replicas of the same service. This phase assumes one instance per service (documented limitation for the outbox relay).
- Public API versioning, payments, notifications, and pricing rules beyond "nights × nightly price".

---

## 2. Locked Decisions

### Decision 1: Database per Service, Enforced Physically

- **What:** `apartments-service` uses its own SQLite file on volume `apartments_data`; `bookings-service` uses `bookings_data`. Each service has its own engine, its own `DATABASE_URL`, and its own migration history. The `bookings.apartment_id` foreign key to `apartments.id` is removed; referential integrity becomes an application-level contract.
- **Why:** A shared database is the single strongest coupling in the current system. As long as both services can `SELECT` each other's tables, the split is cosmetic: any schema change breaks both, and neither service can be extracted or scaled independently. Separate files make the boundary testable (a test can assert that service A cannot open service B's file) and force every cross-service read to become an explicit contract.
- **Rejected alternative:** Separate schemas in one SQLite file. SQLite has no real schema isolation, both processes would still share a write lock, and a single file would still be mounted into both containers.
- **Rejected alternative:** PostgreSQL now. It solves concurrency and gives `SKIP LOCKED` for the outbox, but adds two database containers, credentials, health checks, and test infrastructure without changing the learning objective of this checkpoint. The SQL used here is portable; moving later is a `DATABASE_URL` + Alembic change, tracked as future work.

### Decision 2: Independent Deployables in a Monorepo

- **What:** Move runtime code to `services/apartments-service/` and `services/bookings-service/`. Each has its own `app/` package, `requirements.txt`, `Dockerfile`, `migrations/`, and `tests/`. Nothing is imported from the other service at runtime. The only shared artefacts are `contracts/` (event schemas and the public OpenAPI snapshot), `gateway/`, `frontend/`, and root-level compose/CI files.
- **Why:** "Independent" must be enforceable: separate dependency trees mean service A can upgrade FastAPI without touching service B, and separate images mean each can be built and released alone. A monorepo keeps the course workflow (one PR, one compose file, one CI run) without creating a distributed repository.
- **Rejected alternative:** Two Git repositories. It would make every contract change a coordinated multi-repo PR and complicate grading; the runtime independence is the same either way.

### Decision 3: Public Contract and Gateway Routes Stay Frozen

- **What:** The browser continues to call `http://localhost:8000`. Gateway routing stays `/apartments* → apartments-service`, `/bookings* → bookings-service`, everything else → frontend. The public OpenAPI snapshot remains 7 paths / 12 operations. Internal endpoints live under `/internal/`, are excluded from the public schema, and are blocked by the gateway.
- **Why:** The UI and the demo script must not change while the backend is being restructured. Freezing the contract also gives the split a measurable acceptance test: the union of the two services' public paths must equal the frozen snapshot.
- **Rejected alternative:** Letting the frontend call each service directly. It would expose internal topology, require CORS changes, and defeat the gateway decision from Checkpoint 5.

### Decision 4: Two Communication Styles, Chosen per Interaction

| Interaction | Mechanism | Why this mechanism |
| :--- | :--- | :--- |
| `bookings-service` validates an apartment and reads its price before writing a booking | **Sync** `GET /internal/apartments/{id}/quote` | A stale copy could sell a deleted apartment or an outdated price. Correctness at write time is non-negotiable. |
| `apartments-service` deletes an apartment | **Sync** `GET /internal/apartments/{id}/active-bookings` and `DELETE /internal/apartments/{id}/bookings` | Deletion is destructive; it must fail closed. An eventually consistent count is not acceptable. |
| `apartments-service` answers `GET /apartments/search` | **Async** local `booking_occupancy` projection fed by `booking.*` events | Search is a read model. Coupling it to a live call to `bookings-service` would make every search depend on the other service's availability. |
| `bookings-service` cleans up after a deleted apartment | **Async** `apartment.deleted` event (in addition to the synchronous purge) | Reconciliation: if the synchronous purge succeeded, the event is a no-op; if it failed midway, the event repairs the state. |

- **Why:** There is no single "best" transport. Using HTTP for everything recreates a distributed monolith with cascading failures on every read; using events for everything allows double bookings and stale prices. The split above puts each interaction on the side where its consistency requirement actually lies.
- **Rejected alternative:** Fully event-driven booking creation ("reserve, then confirm") with a saga and a `PENDING` state. It is the textbook approach for multi-service transactions, but it changes the public API semantics (a `201` would no longer mean "confirmed"), forces UI polling, and is disproportionate for a single-resource reservation.

### Decision 5: Booking Events Flow One Way; No Apartment Replica in `bookings-service`

- **What:** `bookings-service` publishes `booking.created`, `booking.updated`, `booking.cancelled`. `apartments-service` consumes them into `booking_occupancy`. In the opposite direction, only `apartment.deleted` is published. `bookings-service` does **not** keep a local copy of apartment titles, descriptions, or prices.
- **Why:** `bookings-service` has no read path that needs a local apartment catalog. Its only apartment-related need is validation and pricing at write time, which Decision 4 resolves synchronously and authoritatively. Maintaining a replica would add a consumer, an ordering/versioning problem, a stale-price window, and a deleted-apartment race — all to avoid one fast internal HTTP call. If a future bookings UI needs apartment titles, a read-only `apartment_snapshot` projection can be added without changing this checkpoint's contracts.
- **Rejected alternative:** Replicating the full apartment catalog into `bookings-service` and validating locally. It optimises a call that is not on a hot path and makes correctness depend on event latency.

### Decision 6: Soft-Delete Protocol for Apartments

- **What:** Apartment deletion becomes a short state machine:
  1. `DELETE /apartments/{id}` sets `status = DELETING` and commits.
  2. Public reads treat `DELETING` as "not available": list/search exclude it, `GET /{id}` returns `404`.
  3. `apartments-service` asks `bookings-service` for the active-booking count. If `> 0`, it restores `status = ACTIVE` and returns `409`.
  4. If `0`, it asks `bookings-service` to purge historical bookings for that apartment, then hard-deletes the row, publishes `apartment.deleted`, and returns `204`.
  5. Any failed synchronous step keeps the apartment in `DELETING` and returns `503`, so a retry can finish the job without ever exposing an inconsistent state.
- **Why:** Without the intermediate state, this interleaving is possible: delete checks "no active bookings", a new booking is confirmed a millisecond later, delete removes the apartment, and a confirmed reservation now points at nothing. Because the booking quote endpoint refuses `DELETING` apartments, a booking can no longer be created in that window.
- **Rejected alternative:** Checking only after the delete or relying on the event stream. Both leave a real window for orphaned confirmed bookings.

### Decision 7: Transactional Outbox, At-Least-Once Delivery, Idempotent Consumers

- **What:** Every state change that must produce an event writes an `outbox_events` row in the **same transaction** as the business change. A relay publishes pending rows to RabbitMQ and marks them published. Consumers store `event_id` in `processed_events` in the same transaction as the projection update. Every event carries `event_id`, `event_type`, `schema_version`, `occurred_at`, `producer`, `aggregate_id`, `aggregate_version`, `correlation_id`, and `data`.
- **Why:** Publishing after `commit()` loses events when the process crashes between the two steps. Publishing first can announce a booking that was rolled back. The outbox removes both failure modes. At-least-once delivery is the realistic guarantee; deduplication by `event_id` plus monotonic `aggregate_version` makes consumers safe against duplicates and reordering.
- **SQLite note:** SQLite has no `SELECT ... FOR UPDATE SKIP LOCKED`. The relay runs as a single background task per service and claims rows inside `BEGIN IMMEDIATE`; one instance per service makes this safe. If the service is ever scaled horizontally, the outbox relay must move to PostgreSQL or be elected by a lock — recorded as a limitation, not silently ignored.
- **Rejected alternative:** Fire-and-forget publish with a `try/except`. It is shorter but gives no delivery guarantee, which defeats the purpose of replacing the shared database.

### Decision 8: Alembic Migrations per Service, No `create_all` in Production

- **What:** Each service owns `migrations/` and a baseline revision matching the split schema. Containers run `alembic upgrade head` before starting Uvicorn. `Base.metadata.create_all()` remains only in test fixtures, never in the production lifespan.
- **Why:** Two independent databases need two independent, versioned histories. `create_all` cannot express a column rename, cannot roll forward an existing volume, and would make the production schema depend on import order. Alembic also makes the data migration in Stage 4 auditable.
- **Rejected alternative:** Keep `create_all` and reset volumes on every schema change. It destroys data and is not a deployable strategy.

### Decision 9: Internal Endpoints Are Private by Construction

- **What:** All service-to-service routes live under `/internal/`, are marked `include_in_schema=False`, require `X-Internal-Token` (from `INTERNAL_API_TOKEN`, compared in constant time), and are unreachable through the gateway (`location ^~ /internal { return 404; }`). Callers use explicit connect/read timeouts (2 s connect, 5 s read) and no automatic retries for non-idempotent calls.
- **Why:** "Internal" must mean more than a naming convention. The gateway block prevents accidental public exposure; the token prevents another container on the network from calling destructive endpoints; the timeout prevents a stalled dependency from exhausting the caller's workers.
- **Rejected alternative:** mTLS or a full OAuth client-credentials flow. Correct for production, disproportionate for a single-host Compose deployment; the token plus network isolation is the documented trade-off.

### Decision 10: Keep SQLite per Service for This Checkpoint

- **What:** Each service keeps SQLite (WAL, foreign keys on, 30 s busy timeout) in its own file and volume.
- **Why:** The checkpoint's objective is service and data ownership, not database operations. One writer per file removes the current cross-service write lock contention, and the existing PRAGMAs and test setup carry over. The schema avoids SQLite-specific SQL so a later PostgreSQL move is mechanical.
- **Rejected alternative:** Splitting the workload across PostgreSQL and SQLite. Mixed engines add cognitive load with no benefit.

### Decision 11: Per-Service Tests, Contract Tests, and a Real Broker in CI

- **What:** Each service has unit tests (in-memory SQLite, fake event bus), contract tests for its internal API, and integration tests against a real RabbitMQ instance. A root-level end-to-end suite runs the Compose stack through the gateway. Coverage is measured per service with an 80 % gate each.
- **Why:** A microservice that is only tested together with its peer is not independently deployable. Per-service suites catch accidental coupling; contract tests catch breaking internal changes before deployment; the real broker catches serialization, routing-key, and acknowledgement mistakes that an in-memory fake cannot.
- **Rejected alternative:** One shared test suite that imports both services. It would silently reintroduce the code coupling the split is meant to remove.

### Decision 12: Trace Context Crosses HTTP and AMQP

- **What:** Synchronous internal calls propagate W3C `traceparent` (HTTP client instrumentation already available). Events carry `traceparent` in AMQP headers; the consumer starts a span with a **link** to the producer span. Logs include `trace_id` and `correlation_id`.
- **Why:** A split system is harder to debug than a monolith; the trace is the replacement for the single call stack. Propagating over HTTP keeps the root trace complete; using span links for asynchronous events avoids artificially long-lived traces while preserving causality.
- **Rejected alternative:** Instrumenting only the HTTP entry points. It would show that a booking was created but not which consumer updated the search projection, or why a booking was not created.

---

## 3. What Exists Today

- **Status:** Implementation is complete. Stages 1-9 are implemented.
- **Baseline:** The codebase has been split into two services. The shared database has been physically replaced by two separate SQLite files with separate volumes.
- **Completed Stages:**
    - **Stage 1 (Code Split):** Two independent services (`apartments-service`, `bookings-service`) with separate Dockerfiles and dependencies.
    - **Stage 2 (Internal API):** Internal routes (e.g., `/internal/apartments/{id}/quote`) are implemented and protected by `X-Internal-Token`.
    - **Stage 3 (Client Routing):** All cross-service reads are routed through typed clients (e.g., `ApartmentsClient` in `bookings-service`).
    - **Stage 4 (DB Split):** Separate SQLite volumes (`apartments_data`, `bookings_data`) and separate `DATABASE_URL`s are in use.
    - **Stage 5 (Event-Driven):** RabbitMQ is integrated. Transactional outbox and occupancy projection in `apartments-service` are functional.
    - **Stage 6 (Reliability, Concurrency, and Failure Semantics):** Concurrency protection (`BEGIN IMMEDIATE`), retry/DLQ logic, graceful shutdown, and soft-delete state machine are implemented.
    - **Stage 7 (Observability):** W3C traceparent propagation over HTTP and AMQP is implemented, with structured logging including trace IDs.
- **Observability:** Jaeger is integrated and used for tracing.

---

## 4. Verified and Measured Facts

| Check | Measured state | Source |
| :--- | :--- | :--- |
| Test suite | **Passing** | `pytest` |
| Coverage | **High** | `pytest --cov` |
| Public API size | **7 paths / 12 operations** | `docs/openapi.json` |
| Backend images | 2 separate images | `docker-compose.yml` |
| Backend databases | 2 separate files | `docker-compose.yml` |
| Cross-service table reads | **None** (All via API/Events) | Code inspection |
| Cross-service foreign key | **None** (Removed) | `models.py` |
| Schema management | Alembic migrations in both services | `services/*/migrations/` |
| Message broker / event code | **Fully implemented** | `services/*/events/` |
| Internal API layer | **Fully implemented** | `services/*/routers/internal.py` |
| Tracing | Fully implemented with Jaeger | `services/*/tracing.py` |

---

## 5. Risks and Mitigations

| # | Risk | Severity | Mitigation |
| :-- | :--- | :---: | :--- |
| 1 | **Double booking** due to race conditions in `bookings-service` | High | Implement `BEGIN IMMEDIATE` around the overlap-check + insert logic. |
| 2 | **Delete/create race**: a booking is confirmed for an apartment being deleted | High | `DELETING` state machine is implemented; quote endpoint rejects `DELETING` apartments. |
| 3 | **Event loss** if the broker or the process dies mid-publish | High | Transactional outbox is implemented. |
| 4 | **Duplicate or out-of-order events** corrupt the projection | Medium | `processed_events` dedupe and monotonic `aggregate_version` are implemented. |
| 5 | **Search staleness** after a booking | Low | Eventual consistency is acceptable for search; booking creation is authoritative. |
| 6 | **Cascading failure** when `apartments-service` is down | Medium | Circuit breakers and timeouts are implemented in clients. |
| 7 | **Broker unavailable** during booking creation | Low | Outbox decouples the write: booking creation still returns `201`. |
| 8 | **Internal endpoints exposed** through the gateway | Low | Gateway blocking and token check are implemented. |
| 9 | **Coverage drop** while moving ~190 tests | Low | Per-service coverage gates are in place. |
| 10 | **CI cannot run RabbitMQ** on the GitLab runner | Low | GitHub/GitLab service containers are used. |
| 11 | **Data loss** during the shared-file split | Low | Migration script is used to reproduce demo data. |
| 12 | **SQLite write contention** inside a service | Low | WAL mode and busy timeout are used. |
| 13 | **Coordination overhead** and a long-lived red branch | Low | The stage order keeps every stage green and shippable. |
| 14 | **Trace context lost across AMQP** | Low | Traceparent propagation is implemented. |

---

## 6. Implementation Stages

### Stage 0 — Baseline, Contract Freeze, and Decision Records
**[COMPLETED]**

### Stage 1 — Split the Codebase into Two Deployables (Shared DB Still)
**[COMPLETED]**

### Stage 2 — Internal API Layer and Typed Clients
**[COMPLETED]**

### Stage 3 — Route All Cross-Service Reads Through the Clients
**[COMPLETED]**

### Stage 4 — Physical Database Split and Migrations
**[COMPLETED]**

### Stage 5 — RabbitMQ, Outbox, and the Occupancy Projection
**[COMPLETED]**

### Stage 6 — Reliability, Concurrency, and Failure Semantics
**[COMPLETED]**

**Goal:** Prove the system fails predictably, not partially.

**Work:**
- [x] Soft-delete: The `DELETING` state machine in `apartments-service` is implemented.
- [x] Circuit Breakers: `CircuitBreaker` logic is present in both service clients.
- [x] `BEGIN IMMEDIATE` around overlap-check + insert in `bookings-service` (Concurrency test).
- [x] Retry policy: consumer retries with backoff, then DLQ; `scripts/replay_dlq.py`; producer relay retries until the broker accepts.
- [x] Graceful shutdown: stop consuming, finish in-flight messages, close DB/broker connections.
- [x] Idempotency test for booking creation under client retry (optional `Idempotency-Key` header).

**Exit criteria:** failure-injection tests pass for broker down, apartments-service down, bookings-service down, duplicate events, and delete/create race; no orphaned confirmed booking is possible.

### Stage 7 — Observability Across Service Boundaries
**[COMPLETED]**

**Goal:** Keep one trace across the new network and broker hops.

**Work:**
- [x] Instrument `httpx`/internal clients and inject/extract `traceparent`; each service reports its own `service.name`.
- [x] Publish `traceparent` and `correlation_id` in AMQP headers; consumer spans continue the extracted trace context.
- [x] Add a structured log line at booking creation containing `booking_id`, `trace_id`, `correlation_id`, and the quote latency.
- [x] Verify in Jaeger: gateway → bookings-service → apartments-service (quote) in one trace; booking producer and apartments consumer visible for the same `correlation_id` (propagation is unit-tested; `scripts/demo_events.sh` prints the live trace link).

**Exit criteria:** a single demo request shows the full synchronous chain and the corresponding asynchronous consumer span; no service logs an untraceable request.

### Stage 8 — Test Suite and CI Overhaul
**[COMPLETED]**

**Goal:** Make independence a CI-enforced property.

**Work:**
- [x] Per-service unit and contract suites; root integration suite; end-to-end demo through the gateway.
- [x] Replaced shared-DB tests with ownership tests (no cross imports, no cross tables, separate volumes).
- [x] CI: matrix for the two services (install, test, coverage), rabbitmq container in the Compose job, four image builds, Compose smoke test, updated GitLab Kaniko matrix.
- [x] Coverage gates per service (80 % each), plus the end-to-end demo.
- [x] Jaeger stays optional: the Compose job starts it, but no CI step depends on it.

**Exit criteria:** a change that touches only one service runs and gates only that service's tests; the full Compose stack passes the demo in CI; coverage gates pass for both services.

### Stage 9 — Documentation, Migration Runbook, and Acceptance Demo
**[COMPLETED]**

**Goal:** Make the new architecture understandable and reproducible.

**Work:**
- [x] Updated `README.md`: target diagram, ownership table, communication matrix, event catalogue, failure semantics, runbook for splitting an existing volume.
- [x] Documented `docs/events.md` (envelope, routing keys, versioning, DLQ replay) and `docs/architecture.md` (decisions and trade-offs).
- [x] Kept `scripts/demo.sh` public commands unchanged and added `scripts/demo_events.sh`: create a booking, show search convergence, show the queue, print the Jaeger trace.
- [x] Added a "reset and reseed" procedure for both databases and the broker (README section 15).
- [x] Final walkthrough of the acceptance checklist in Section 7 (automated by the Compose CI job; `docker compose up` reproduces it locally).

**Exit criteria:** a fresh checkout can run `docker compose up -d --build`, execute the demo, and explain the architecture from the README without reading the code.

---

## 7. Acceptance Criteria (Definition of Done)

1. **Data ownership:** no service contains the other service's models, tables, migrations, or connection string; `scripts/check_no_shared_db.py` passes.
2. **Separate stores:** `apartments_data` and `bookings_data` volumes exist; deleting either volume affects only its service.
3. **Public contract:** 7 paths / 12 operations unchanged; the UI works without modification; the gateway blocks `/internal`.
4. **Booking correctness:** 20 concurrent identical booking requests produce exactly one `201` and 19 × `409`; no double booking is observable.
5. **Delete safety:** deleting an apartment with an active booking returns `409`; a parallel create/delete race never leaves a confirmed booking for a deleted apartment.
6. **Eventual search:** a new or cancelled booking changes `GET /apartments/search` within 2 s in the demo; the projection can be rebuilt from scratch.
7. **Broker failure:** with RabbitMQ stopped, booking creation still returns `201` and events accumulate in the outbox; after restart the projection converges and no event is lost.
8. **Dependency failure:** with `apartments-service` down, booking creation and deletion return `503` (never a stale success); with `bookings-service` down, search still answers from the projection and destructive operations fail closed.
9. **Idempotency:** replaying a duplicate event or the same message twice does not change the projection or duplicate rows.
10. **Observability:** Jaeger shows the synchronous chain and the linked asynchronous consumer for one booking; logs carry `trace_id` and `correlation_id`.
11. **Quality:** full suite green; each service has its own coverage report at or above 80 %; GitHub and GitLab pipelines pass.
12. **Documentation:** README, event catalogue, migration runbook, and demo explain the system end to end; a fresh checkout works.

---

## 8. Rollback Strategy

- Each stage is a separate commit (or small PR) on `feature/checkpoint-6-independent-microservices`.
- Stage 1 keeps the old `app/` package until both services pass their suites; reverting the stage restores the monolith.
- Stage 4 never deletes the old `apartment_data` volume; rollback is "point both services back at the old file and drop the new volumes".
- Stage 5's projection is additive: disabling the consumer and switching search back to the synchronous occupancy endpoint restores the previous behaviour without data loss.
- No stage requires a destructive migration without a verified backup/export.
