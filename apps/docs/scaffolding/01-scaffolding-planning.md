# Scaffolding planning

Approved December 2, 2026

## 1. Functional knowledge

A developer at a company sets up the copilot locally and opens a page with two indicators. “API healthy” means FastAPI answered. “Database ready” means FastAPI signed in to PostgreSQL with the application's credentials and ran a query. During a database restart, the first indicator stays healthy while the second shows the outage.

The workspace contains an empty `system-prompt.md` and has no Git metadata. Docker, Compose, uv, Python, and Node are available as commands. Build and test the API against Compose PostgreSQL first, then connect the page. Otherwise a browser failure leaves you debugging the API, database, and proxy together. Add the migration environment once the database connection settings are in place.

## 2. Technical patterns

| Pattern | Relevance and decision |
| --- | --- |
| Multi-step processes | Startup and diagnosis cross component boundaries. Independent startup and direct API checks isolate failures (D1–D3). |
| Contention | Overlapping probes consume database connections. Use a bounded, single attempt and prevent overlapping refreshes on the page (D4–D5). |
| Scaling reads | One explicit probe query per readiness check. Track duration and connection use before tuning (D4). |
| Real-time updates, long-running tasks, scaling writes, large blobs, proximity | n/a. A local, read-only status page uses short, manually triggered requests (D5). |
| AI-specific patterns | n/a. |

## 3. Core entities and access patterns

There are zero application entities. The first database start initializes one local database and login. Compose owns the volume lifecycle. PostgreSQL reports database connectivity, FastAPI reports liveness, and the page holds a temporary copy of both results. Primary keys, relationships, and application indexes are n/a.

| ID | Access | Filter or key | Result size | Relative frequency | System |
| --- | --- | --- | --- | --- | --- |
| AP-01 | Read liveness | `GET /health` | One status | Page load, refresh, or manual probe | FastAPI |
| AP-02 | Read readiness | `GET /ready`, configured database and login, `SELECT 1` | One scalar and one HTTP status payload | Page load, refresh, or manual probe | FastAPI and PostgreSQL |
| AP-03 | Initialize local database and login | Empty data directory, `POSTGRES_*` inputs | One database and one bootstrap login | Once per new volume | PostgreSQL image |
| AP-04 | Inspect migration state | Configured database and Alembic version metadata | Zero revision rows on a fresh scaffold | Setup and integration verification | Alembic and PostgreSQL |

## 4. Object and workflow design

Use plain code. One settings module supplies database connection parameters. Two route handlers report liveness and readiness, and one probe function owns the database call. Alembic reads the same settings in its own process. A small RTK Query API serves both indicators. Workflow orchestration is n/a.

## 5. Concurrency and consistency

Probes have no application writes, so a refresh or retry is safe. A fresh connection checks current credentials and reachability. Connections close after each probe. The two results describe separate requests and may differ during a restart. Report each result independently and allow a new pair on refresh.

## 6. Decision log

| Decision | What forced it | What it locks in | Alternative and trade-off |
| --- | --- | --- | --- |
| D1. Local Compose stack plus host processes | The stack needs a repeatable start and each app needs independent debugging. | One repo, two apps and lockfiles, three Compose services, a named PostgreSQL volume, and loopback host ports. Shared DB settings come from local environment values. | Compose-only conflicts with the requirement for independent host runs at any scale. |
| D2. Separate liveness from readiness | Database outages must remain diagnosable through the API. | `GET /health` answers independently. `GET /ready` uses the app login, with `200` for success and `503` for dependency failure. API starts even if the database is down. Both probes are local and unauthenticated. | One database-dependent health response conflates process failure and dependency failure. Wrong at any scale for this diagnostic goal. |
| D3. Explicit Alembic command | Migration connectivity needs a testable entry point. | Set up Alembic with an empty revision directory and a synchronous CLI connection using the same DB settings. | Running migrations at startup ties API startup to the DB. Wrong at any scale for this diagnostic goal. |
| D4. Async readiness probe | A slow database call must leave the API responsive and have a single deadline around connection and query. | SQLAlchemy async engine with Psycopg and `NullPool` (a fresh connection per probe), a three-second cancellation budget, and no retry. Failed checks log a sanitized reason and elapsed time. Both API responses carry a server-generated request ID for correlation. | A synchronous FastAPI handler in a worker thread is simpler to trace, but a timed-out caller cannot cancel a blocked thread. Pooling is right when handshake time or connection churn becomes material under normal traffic. |
| D5. Same-origin Vite proxy | The status page needs consistent browser URLs in both run modes. | Relative `/health` and `/ready` URLs. Vite selects the upstream server-side. RTK Query owns both results, loaded on mount and refreshed on demand, with pending and unknown states. | Direct browser calls test cross-origin access explicitly but require a browser-visible API address and CORS settings. Revisit if distinct browser origins become a requirement. |

## 7. Where this breaks first / open questions

PostgreSQL is the single dependency for readiness. Wrong credentials, restart, or slow connections can produce `503`. First inspect probe duration and reason in logs, then check the database process and credentials. Sustained slow connections or frequent timeouts under ordinary refresh traffic would justify measuring connection churn and reconsidering pooling.

The async readiness probe and the Vite proxy were approved. uv installs the pinned Python 3.13.18 interpreter for host development. If port `5432` is occupied, choose another host port through `POSTGRES_PORT`. Compose services still reach PostgreSQL internally at `db:5432`.

## 8. Definition of done

- Pytest checks exact JSON and status codes, request IDs, liveness without a database call, and a timed-out readiness attempt.
- With real Compose PostgreSQL, `alembic current` connects on a fresh volume. Verify the probe and page with PostgreSQL running, stopped, and restarted. Verify invalid credentials also yield `503`.
- From the README, start the apps in Compose and independently on the host. Verify both indicators and confirm that stopping the API produces unknown results on refresh. Build the frontend from its lockfile.
- AI quality and tenant isolation checks are n/a.
