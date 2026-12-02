# Enterprise AI

Enterprise AI is a learning project for building an enterprise knowledge copilot.

## Repository layout

| Path | Purpose |
| --- | --- |
| `apps/api/` | Python backend |
| `apps/web/` | React frontend |

## Local setup

Install Docker with Compose v2. For host development, install uv 0.13.7 and Node.js 24 LTS with npm. On a fresh checkout, create the local environment file and replace the example password with a local development password.

```sh
cp .env.example .env
```

| Setting | Purpose |
| --- | --- |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | Initialize the local database and login, and configure the API connection. |
| `POSTGRES_PORT` | Optional host port. Defaults to `5432`. Set it in `.env` if that port is occupied. Containers connect on `5432` through the Compose network. |
| `POSTGRES_HOST` | Optional API host setting. Defaults to `127.0.0.1` for host runs. Compose sets it to `db`. |
| `API_PROXY_TARGET` | Optional Vite server setting. Defaults to `http://127.0.0.1:8000` for host runs. Compose sets it to `http://api:8000`. |

The PostgreSQL image uses the credentials in `.env` when it initializes a new volume. If a database already exists in the volume, connect with its existing credentials.

### Run with Docker Compose

From the repository root:

```sh
docker compose up --build -d
```

Open [Service status](http://127.0.0.1:5173/). Once PostgreSQL is accepting connections, refresh the page to confirm **Healthy** for API and **Ready** for Database. Apply and verify the database migration.

```sh
docker compose exec -T api .venv/bin/alembic upgrade head
docker compose exec -T api .venv/bin/alembic current
```

To stop the stack and preserve its database volume, run `docker compose down`.

### Run the applications on the host

Start only the database service from the repository root. If the full Compose stack is running, stop its `api` and `web` services first to free their host ports.

```sh
docker compose up -d db
```

In one terminal, start the API:

```sh
cd apps/api
uv python install
uv sync --locked
uv run --locked --env-file ../../.env uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

In a second terminal, start the web app:

```sh
cd apps/web
npm ci
npm run dev
```

Open [Service status](http://127.0.0.1:5173/) or call the API directly on port `8000`.

## Verify the scaffold

From `apps/api`, run the unit suite. With a local test database running, apply migrations and opt in to the PostgreSQL tests:

```sh
uv run --locked pytest -q
uv run --locked --env-file ../../.env alembic upgrade head
uv run --locked --env-file ../../.env alembic current
RUN_POSTGRES_INTEGRATION=1 uv run --locked --env-file ../../.env pytest -q
```

From `apps/web`, verify the status handling and build:

```sh
npm test
npm run build
```

With the full Compose stack running, check readiness during a local database restart:

```sh
docker compose stop db
curl -i http://127.0.0.1:8000/health
curl -i http://127.0.0.1:8000/ready
docker compose start db
```

While the database is stopped, expect `/health` to return `200` and `/ready` to return `503`. Clicking **Refresh** shows **Healthy** for API and **Unavailable** for Database. Refresh after PostgreSQL starts to confirm both checks recover. If FastAPI itself stops, both indicators show **Unknown** after a refresh. Use the `X-Request-ID` from a failed readiness response to locate its warning in `docker compose logs api`.

## Try document upload locally

Use a synthetic PDF up to 10 MiB. Start PostgreSQL with `docker compose up -d db` and set `POSTGRES_PORT=55432` in `.env` if host port `5432` is occupied. The upload launcher uses host ports `8000` and `8001`. Stop the Compose API and web services first if they are running.

From `apps/api`, apply the migration and start the loopback-only API with its synthetic workspace admin and in-memory storage simulator.

```sh
uv sync --locked
uv run --locked --env-file ../../.env alembic upgrade head
uv run --locked --env-file ../../.env python -m dev_upload
```

From `apps/web`, run `npm ci` and `npm run dev` with Node.js 24. Open [Service status](http://127.0.0.1:5173/), choose a synthetic PDF under **Document upload**, and select **Upload PDF**. A successful upload shows **Verified** once FastAPI commits the result. If confirmation is interrupted, use **Check verification** to recover the saved intent.

The launcher simulates the direct storage PUT on a separate localhost port. Restarting the launcher clears simulated storage. PostgreSQL retains intent and verification rows. Use the standard `app.main:app` entry point for the ordinary scaffold. Upload routes there require a trusted workspace identity provider.

The integration suite inserts synthetic document rows and mocks AWS operations. The S3 adapter uses `DOCUMENT_UPLOAD_BUCKET` and `DOCUMENT_UPLOAD_REGION` with the AWS SDK credential chain. A trusted workspace identity provider, a private bucket with conditional-write policy and CORS, and a separately approved live smoke test are required before exercising the real S3 flow.
