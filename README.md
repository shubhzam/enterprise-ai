# Enterprise AI

Enterprise AI is a document copilot for workspace admins. Upload PDFs, ask questions in plain language, and open the original page behind each answer.

![Enterprise AI showing a saved answer and its PDF citation](docs/screenshots/cited-answer.jpg#gh-light-mode-only)
![Enterprise AI showing a saved answer and its PDF citation](docs/screenshots/cited-answer-dark.jpg#gh-dark-mode-only)

<details>
<summary>View the cited PDF page</summary>

![Page 2 of the original PDF open in the Enterprise AI viewer](docs/screenshots/source-pdf.jpg#gh-light-mode-only)
![Page 2 of the original PDF open in the Enterprise AI viewer](docs/screenshots/source-pdf-dark.jpg#gh-dark-mode-only)

</details>

## Architecture

```mermaid
flowchart TB
    Web["React workspace"] --> API["FastAPI · workspace access"]
    API --> Files["Original PDFs · S3 or MinIO"]
    API --> Answers["Answer workflow · LangGraph"]
    Files --> Extract["Extract text by page"]
    Extract --> DB["PostgreSQL · pages and answer history"]
    Extract --> Vectors["Semantic index · Bedrock Titan and Pinecone"]
    Answers --> DB
    Answers -. "Optional semantic route" .-> Vectors
    Vectors -. "Matching passages" .-> Gemini["Gemini · select a source excerpt"]
    Answers --> Cite["Verify excerpt and cite original page"]
    Gemini --> Cite
```

## How it works

1. **Upload a PDF.** Object storage keeps the original file. A worker extracts text page by page so every passage can point back to its source.
2. **Ask a question.** LangGraph uses PostgreSQL text search and curated aliases for recognized questions. With semantic retrieval enabled, Bedrock Titan and Pinecone find passages for other questions, and Gemini can select an exact excerpt.
3. **Verify the answer.** FastAPI rechecks workspace access and validates the evidence. If the text supports the answer, the app shows the excerpt and links to its original PDF page. Otherwise, it abstains. Admins can reopen answers from history.

Admins can also review document change requests in an approval queue. PostgreSQL records review decisions, and Prometheus and Grafana track API traffic, latency, and errors.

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
