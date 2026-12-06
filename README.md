# Enterprise AI

Enterprise AI is a document copilot for workspace admins. Upload internal PDFs, search them or ask a question in plain language, and open the exact page that supports the answer. Each workspace has its own documents, answer history, and approval queue.

![Enterprise AI showing a saved answer and its PDF citation](docs/screenshots/cited-answer.jpg#gh-light-mode-only)
![Enterprise AI showing a saved answer and its PDF citation](docs/screenshots/cited-answer-dark.jpg#gh-dark-mode-only)

<details>
<summary>View the cited PDF page</summary>

![Page 2 of the original PDF open in the Enterprise AI viewer](docs/screenshots/source-pdf.jpg#gh-light-mode-only)
![Page 2 of the original PDF open in the Enterprise AI viewer](docs/screenshots/source-pdf-dark.jpg#gh-dark-mode-only)

</details>

## Architecture

[![Enterprise AI architecture showing the React workspace, FastAPI and sign-in, PDF ingestion, question answering, approvals, and monitoring](docs/architecture.svg)](docs/architecture.svg)

## How it works

1. **Upload and process PDFs.** The browser uploads directly to S3 or MinIO using a signed URL. A background worker verifies the stored file and extracts text page by page, with optional OCR for scanned pages. Admins can see extraction status and retry failed jobs.
2. **Search and ask questions.** Search by keyword in PostgreSQL, or enable search by meaning with Bedrock Titan embeddings and a separate Pinecone namespace for each workspace. LangGraph routes supported question types through keyword and alias rules. With the optional semantic answer path enabled, Gemini selects an exact excerpt from retrieved passages.
3. **Open the evidence.** FastAPI checks admin access and validates the excerpt and its citation. The app shows the source text, filename, and page number, and the citation opens the original PDF at that page. If there is insufficient evidence, the app abstains. Admins can reopen past answers and leave feedback.

Admins can also submit and review document change requests, such as deleting a PDF or updating a policy. PostgreSQL records who requested the change and who approved or rejected it. Applying the change is a separate step. Prometheus collects API metrics, and Grafana shows request volume, latency, and errors.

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
