# Enterprise AI

Enterprise AI is a learning project for building an enterprise knowledge copilot.

## Repository layout

| Path | Purpose |
| --- | --- |
| `apps/api/` | Python backend |
| `apps/web/` | React frontend |
| `apps/docs/` | Scaffolding design, verification criteria, and ZIP archive |

[Scaffolding plan](apps/docs/scaffolding/01-scaffolding-planning.md) · [Techspec](apps/docs/scaffolding/02-scaffolding-techspec.md) · [Dataflow](apps/docs/scaffolding/03-scaffolding-dataflow.md) · [Scaffolding ZIP](apps/docs/scaffolding-docs.zip)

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

Open [Service status](http://127.0.0.1:5173/). Once PostgreSQL is accepting connections, refresh the page to confirm **Healthy** for API and **Ready** for Database. Then verify migration connectivity. An empty list of revisions is expected for the scaffold.

```sh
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

From `apps/api`, run the unit suite. With the local database running, opt in to the PostgreSQL tests and check Alembic connectivity:

```sh
uv run --locked pytest -q
RUN_POSTGRES_INTEGRATION=1 uv run --locked --env-file ../../.env pytest -q
uv run --locked --env-file ../../.env alembic current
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
