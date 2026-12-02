# Scaffolding techspec

## 1. Version targets

Approved December 2, 2026 · Official release and compatibility documentation checked on the approval date.

| Component | Target | Official references |
| --- | --- | --- |
| Python and uv | Python 3.13.18, uv 0.13.7 | [Python release](https://www.python.org/downloads/release/python-31318/), [uv release](https://github.com/astral-sh/uv/releases/tag/0.13.7), [uv lockfiles](https://docs.astral.sh/uv/concepts/projects/sync/) |
| API | FastAPI 0.165.0, Pydantic 2.14.4, Uvicorn 0.55.0 | [FastAPI release](https://fastapi.tiangolo.com/release-notes/#01650-2026-11-18), [FastAPI dependency metadata](https://github.com/fastapi/fastapi/blob/0.165.0/pyproject.toml), [Pydantic changelog](https://docs.pydantic.dev/latest/changelog/), [Uvicorn release](https://pypi.org/project/uvicorn/0.55.0/) |
| Database | PostgreSQL 18.7, SQLAlchemy 2.1.9, `psycopg[binary]` 3.3.9, Alembic 1.20.1 | [PostgreSQL release](https://www.postgresql.org/docs/18/release-18-7.html), [SQLAlchemy PostgreSQL dialect](https://docs.sqlalchemy.org/en/21/dialects/postgresql.html#psycopg), [Psycopg wheels](https://pypi.org/project/psycopg-binary/3.3.9/), [Alembic changelog](https://alembic.sqlalchemy.org/en/latest/changelog.html) |
| Backend tests | pytest 9.2.0, HTTPX 0.29.0 | [pytest changelog](https://docs.pytest.org/en/stable/changelog.html), [HTTPX release](https://github.com/encode/httpx/releases), [FastAPI testing](https://fastapi.tiangolo.com/tutorial/testing/) |
| Web runtime and build | Node.js 24 LTS, npm with lockfile v3, Vite 8.4.0, `@vitejs/plugin-react` 6.3.0, TypeScript 7.0.2, React and React DOM 19.3.1 | [Node release schedule](https://nodejs.org/en/about/previous-releases), [npm lockfile format](https://docs.npmjs.com/cli/v11/configuring-npm/package-lock-json#lockfileversion), [Vite setup and Node requirements](https://vite.dev/guide/), [Vite React TypeScript template](https://github.com/vitejs/vite/blob/v8.4.0/packages/create-vite/template-react-ts/package.json), [React release](https://github.com/react/react/releases/tag/v19.3.1) |
| Web styles and data | Tailwind CSS and `@tailwindcss/vite` 4.3.5, Redux Toolkit 2.16.0 with RTK Query, React Redux 9.3.1 | [Tailwind Vite setup](https://tailwindcss.com/docs/installation/using-vite), [Tailwind release](https://github.com/tailwindlabs/tailwindcss/releases/tag/v4.3.5), [Redux Toolkit release](https://github.com/reduxjs/redux-toolkit/releases/tag/v2.16.0), [React Redux release](https://github.com/reduxjs/react-redux/releases/tag/v9.3.1) |
| Containers | Docker CLI 28.4 and Compose v2.39 baseline. Base tags `python:3.13.18-slim-bookworm`, `node:24-bookworm-slim`, `postgres:18.7-bookworm`. | [Compose networking](https://docs.docker.com/compose/how-tos/networking/), [Docker Desktop releases](https://docs.docker.com/desktop/release-notes/), [Python image tags](https://github.com/docker-library/official-images/blob/master/library/python), [Node image tags](https://github.com/docker-library/official-images/blob/master/library/node), [PostgreSQL image tags](https://github.com/docker-library/official-images/blob/master/library/postgres) |

## 2. Problem statement

Create the local development scaffold and prove the browser → FastAPI → PostgreSQL connection. The two status indicators expose API liveness and database readiness independently.

## 3. Requirements

Build `apps/api` and `apps/web` independently using `uv.lock` and `package-lock.json`. Supply a development Dockerfile per app, root `compose.yaml`, `.env.example` with placeholders, `.gitignore` for local credentials and generated artifacts, and a root README covering setup, both run modes, and failure checks.

| Setting | Host processes | Full Compose |
| --- | --- | --- |
| API and web listeners | `127.0.0.1:8000` and `127.0.0.1:5173` | Bind `0.0.0.0` inside containers. Publish host ports `127.0.0.1:8000` and `127.0.0.1:5173`. |
| PostgreSQL address (`POSTGRES_HOST`, `POSTGRES_PORT`) | Defaults `127.0.0.1` and `5432` | API uses `db:5432`. Publish the DB on loopback, with host port `5432` by default. `POSTGRES_PORT` overrides the published host port. |
| Database credentials and name | Required `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` from the local environment file via uv | The `db` and `api` services receive the same values from Compose. |
| `API_PROXY_TARGET` | Vite server default `http://127.0.0.1:8000` | Vite server uses `http://api:8000`. |

Use Compose services `db`, `api`, and `web`. The API can start during a database outage. Missing or malformed required settings fail at startup. In dev, Vite forwards exact `/health` and `/ready` paths unchanged. The browser calls relative URLs. RTK Query issues both requests on mount and on Refresh, with `Accept: application/json` and a five-second client timeout. Refresh is disabled while either check is pending. Each indicator renders checking, success, or unknown. The readiness indicator also renders PostgreSQL unavailable for the defined `503` payload. Unknown covers transport errors and unexpected responses. Tailwind styles the page.

## 4. API contract

Both read-only `GET` endpoints accept an empty request and require no credentials on the local stack. Repeating either check is safe and yields a fresh observation. Each defined response has `Content-Type: application/json`, `Cache-Control: no-store`, and a server-generated UUID in `X-Request-ID`.

| Request | Condition | Code | JSON response |
| --- | --- | --- | --- |
| `GET /health` | FastAPI handles the request | 200 | `{"status":"ok"}` |
| `GET /ready` | PostgreSQL returns `1` | 200 | `{"status":"ready","checks":{"postgresql":"available"}}` |
| `GET /ready` | Driver database error or readiness deadline expires | 503 | `{"status":"not_ready","checks":{"postgresql":"unavailable"}}` |

The `503` body is the readiness error format. Unexpected application errors use FastAPI's normal server-error handling.

## 5. Storage and schema

Mount the `postgres_data` volume at `/var/lib/postgresql`. The image initializes the database and development login on an empty volume (AP-03). Build the `postgresql+psycopg` SQLAlchemy URL from the environment variables. Keep one async engine per API process and dispose it on shutdown. Open one `NullPool` connection for `SELECT 1` per readiness request, with a three-second `asyncio.timeout` around connection acquisition and the query, then close the connection. Retry count is zero (AP-02).

Set up Alembic with the same connection settings and a synchronous engine. Keep the revision directory empty and verify the connection with `alembic current` (AP-04). Application tables, keys, indexes, and seed data are n/a. [PostgreSQL image initialization and volume layout](https://github.com/docker-library/docs/blob/master/postgres/README.md#pgdata), [Alembic tutorial](https://alembic.sqlalchemy.org/en/latest/tutorial.html).

## 6. AI workflow contract

n/a.

## 7. Observability contract

Retain Uvicorn access logs. A failed readiness check emits one structured warning with `event=readiness_failed`, `dependency=postgresql`, `reason=database_error|timeout`, `duration_ms` (integer), and `request_id` matching the response. Diagnostic fields are allowlisted. Prometheus metrics and Grafana panels are n/a.

## 8. Edge cases

| Case | Expected behavior |
| --- | --- |
| PostgreSQL stopped, starting, or credentials rejected | `/health` returns `200`. `/ready` returns `503`. A new probe can recover after PostgreSQL or its settings recover. |
| PostgreSQL probe exceeds its deadline | Cancel the probe and return `503` after connection cleanup. |
| FastAPI unreachable through Vite | Show unknown for both checks on a fresh fetch. |
| PostgreSQL credentials edited with an existing volume | Initialization values apply only to new volumes. The existing database retains its credentials. |

## 9. Non-goals

Scope ends at local health verification and migration connectivity. Application schemas, seed data, and external-provider setup are outside this scaffold.
