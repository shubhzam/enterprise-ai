# Enterprise AI

## Start with Docker

Install Docker with Compose v2. From the repository root, create a local config if you don't have one and set a local `POSTGRES_PASSWORD` in `.env`.

```sh
test -f .env || cp .env.example .env
docker compose up --build -d
```

Once [the app](http://127.0.0.1:5173/) shows **Database · Ready**, apply the database migrations.

```sh
docker compose exec -T api .venv/bin/alembic upgrade head
```

If port 5432 is occupied, set `POSTGRES_PORT=55432` in `.env` before starting.

## Start the local sign-in and upload demo

Install `uv` and Node.js 24. From the repository root, stop the Compose API and web services if running, then start PostgreSQL.

```sh
docker compose stop api web
docker compose up -d db
cd apps/api
uv run --locked --env-file ../../.env alembic upgrade head
uv run --locked --env-file ../../.env python -m dev_upload
```

In a second terminal, from the repository root:

```sh
cd apps/web
npm ci
npm run dev
```

Open [the app](http://127.0.0.1:5173/), choose **Sign in**, then select **Alex** and the **Acme** workspace.
