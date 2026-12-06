# Enterprise AI

![Enterprise AI showing a saved answer and its PDF citation](docs/screenshots/cited-answer.jpg#gh-light-mode-only)
![Enterprise AI showing a saved answer and its PDF citation](docs/screenshots/cited-answer-dark.jpg#gh-dark-mode-only)

<details>
<summary>View the cited PDF page</summary>

![Page 2 of the original PDF open in the Enterprise AI viewer](docs/screenshots/source-pdf.jpg#gh-light-mode-only)
![Page 2 of the original PDF open in the Enterprise AI viewer](docs/screenshots/source-pdf-dark.jpg#gh-dark-mode-only)

</details>

## Run locally

Install Docker Compose v2, [uv](https://docs.astral.sh/uv/), and Node.js 24. From the repository root, copy the example config if needed.

```sh
test -f .env || cp .env.example .env
```

Set a local `POSTGRES_PASSWORD` in `.env`. If port 5432 is busy, also set `POSTGRES_PORT=55432`.

**Terminal 1**

```sh
docker compose up -d --wait db
cd apps/api
uv run --locked --env-file ../../.env alembic upgrade head
uv run --locked --env-file ../../.env python -m dev_upload
```

**Terminal 2** · From the repository root

```sh
cd apps/web
npm ci
npm run dev
```

Open [http://127.0.0.1:5173](http://127.0.0.1:5173), choose **Sign in**, and select **Alex → Acme** to try the local sign-in and upload demo.
