# Implementation Plan: Checkpoint 5 — API Gateway, Separate Frontend & Backend Split

**Document Path:** `/dev_plans/checkpoint-5-gateway/plan.md`  
**Phase:** `feature/checkpoint-5-gateway`  
**Milestone:** Gateway in front of a frontend container and two backend service containers sharing one database  

---

## 1. Goal

Move from one container that does everything to a small service-based layout, without changing what users see or the API contract:

1. **Frontend** in its own container (static files only, served by nginx).
2. **Gateway** (nginx) as the single entry point at `http://localhost:8000`. The frontend always calls the same origin; it does not know which backend container answers.
3. **Backend split into two containers**: `apartments-service` (US1, US3) and `bookings-service` (US2, US4), both using the **same SQLite database** on the shared volume `apartment_data`.
4. The existing end-to-end demo (`scripts/demo.sh`) passes **through the gateway** unchanged, and CI proves it on every push.

---

## 2. Locked Decisions

### Decision 1: nginx as Gateway
- **What:** `gateway/nginx.conf` routes by path prefix:

  | Path | Goes to |
  | :--- | :--- |
  | `/apartments`, `/apartments/...` (incl. `/apartments/search`) | `apartments-service` |
  | `/bookings`, `/bookings/...` | `bookings-service` |
  | `/health` | answered by the gateway itself |
  | `/health/apartments`, `/health/bookings` | each service's `/health` |
  | `/docs`, `/openapi.json` | API documentation published by the gateway |
  | everything else (`/`, `/static/...`) | `frontend` |
- **Why:** nginx is the tool named in class, it is a small official image, and path-based routing is enough because the two services own disjoint URL prefixes. The public URLs stay exactly as before, so the frontend, the demo script and the README walkthrough need no changes.

### Decision 2: Split by Resource, One Codebase, One Image
- **What:** `app/microservices/apartments.py` and `app/microservices/bookings.py` each build a FastAPI app with only their router. Both containers run the same backend image with a different start command. The existing monolith (`app/main.py`) keeps both routers for local development and the test suite.
- **Why:** The domain already splits cleanly into two REST resources with separate routers and services. One image keeps the build and CI simple; the split is in deployment, which is what this step asks for.

### Decision 3: Shared Database (Deliberate, Temporary Coupling)
- **What:** Both services mount the same volume and open the same SQLite file. `bookings-service` reads the `apartments` table (existence and price), `apartments-service` reads `bookings` (availability search, delete protection).
- **Why:** The assignment asks to keep the same database for now. SQLite runs in WAL mode with a 30 s busy timeout, which supports two processes on one host. `bookings-service` starts only after `apartments-service` is healthy, so the schema is created once.
- **Next step:** this cross-table reading is exactly what a message queue removes later (Section 6).

### Decision 4: The Gateway Publishes the API Documentation
- **What:** `/docs` (Swagger UI) and `/openapi.json` are served by the gateway from `docs/openapi.json`. Each service still has its own internal `/docs`.
- **Why:** Clients see one complete API, independent of how it is split. `tests/test_openapi.py` already fails if `docs/openapi.json` differs from the code, so the published spec cannot drift. A new test checks that the two services together expose exactly the monolith's paths.

### Decision 5: Frontend Moved to `frontend/`
- **What:** `app/static/*` moves to `frontend/static/*`; `index.html` moves to `frontend/index.html`. The monolith still serves these files for local development without Docker.
- **Why:** The separation is visible in the repository, and the backend image no longer contains UI files.

### Decision 6: Live Reload Only Against the Development Server
- **What:** The browser starts live reload only if `/dev/live-reload/ping` answers 200 (only the monolith dev server has it).
- **Why:** Behind the gateway the endpoint does not exist; the old reconnect logic would reload the page in an endless loop.

### Decision 7: Only the Gateway Is Published
- **What:** Only `gateway` maps a host port (`8000:80`). Services and frontend are reachable only on the internal Compose network.
- **Why:** That is what "hides from the frontend what is happening with the backend" means in practice.

---

## 3. What Exists Today

- **Branch:** `feature/checkpoint-5-gateway`, from `main` at `fa1867b` (Checkpoint 4 merged).
- One container `web` serves API, frontend (`app/static`) and docs on port 8000; SQLite on volume `apartment_data`.
- 172 tests; CI on GitHub (tests, Docker image, coverage) and GitLab (tests, Kaniko build, coverage).

---

## 4. Verified and Measured Facts

| Check | State | Source |
| :--- | :--- | :--- |
| Test suite on `main` | 172 passed | `pytest` |
| Routers | `apartments.router` (`/apartments...`), `bookings.router` (`/bookings...`), no shared prefixes | `app/routers/` |
| Cross-resource DB access | `booking_service` reads `Apartment`; `apartment_service` reads `Booking` | code review |
| SQLite settings | WAL, `synchronous=NORMAL`, busy timeout 30 s, foreign keys on | `app/database.py` |
| Published spec in sync with code | enforced by `test_exported_openapi_json_matches_live_spec` | `tests/test_openapi.py` |

---

## 5. Risks and Mitigations

| Risk | Severity | Mitigation |
| :--- | :--- | :--- |
| Both services create tables at the same moment on first start | Medium | `bookings-service` waits for `apartments-service` to be healthy; `create_all` is idempotent afterwards |
| Gateway starts before upstreams resolve | Medium | `depends_on: condition: service_healthy` for all upstreams |
| Live reload loop behind the gateway | High | Decision 6 |
| Spec served by gateway drifts from code | Medium | existing sync test + new "services cover the monolith" test |
| SQLite write contention between two processes | Low | WAL + busy timeout; course-scale load |

---

## 6. Next Step (Not in This Phase): Message Queue

Following the lecture slides, the shared database is replaced step by step:

1. `apartments-service` publishes events (`ApartmentCreated`, `ApartmentUpdated`, `ApartmentDeleted`) to a broker (e.g. RabbitMQ).
2. `bookings-service` consumes them and keeps its **own copy** of the apartment data it needs (id, title, price, max guests) in its own table/database.
3. `bookings-service` then validates bookings and calculates prices from its local copy, without reading the apartments table.
4. In the other direction, `bookings-service` publishes booking events so `apartments-service` can answer availability search and delete protection from its own copy.

---

## 7. Implementation Stages

1. **Service apps:** shared app factory, `app/microservices/{apartments,bookings}.py`, service-specific `/health`; tests per service and a coverage test against the monolith.
2. **Frontend:** move files to `frontend/`, monolith serves them from there, live-reload guard, `frontend/Dockerfile` + nginx config.
3. **Gateway:** `gateway/nginx.conf`, Swagger page, `gateway/Dockerfile`.
4. **Compose:** gateway, frontend, two services, shared volume, health checks, start order.
5. **CI:** GitHub job that starts the whole stack with Docker Compose and runs `scripts/demo.sh` through the gateway.
6. **Docs & verification:** README architecture section; run the stack locally (services + nginx gateway) and run the demo and UI through it.
