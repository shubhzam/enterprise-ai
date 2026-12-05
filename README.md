# Atlas · Enterprise AI Copilot

Atlas is a workspace-scoped knowledge copilot. Upload a PDF, ask a question, and open the exact page behind the answer. Workspace admins can also review document change requests and revisit earlier answers.

## Live application screenshots

Captured from the running local application with a synthetic Orion policy PDF.

**Cited answer** · Atlas returns the original passage, the PDF name, and the page number.

![Atlas answers the Orion access review question with a verbatim 14-day passage and a citation to page 2](docs/screenshots/cited-answer.jpg)

| Original PDF page | Approval queue |
| --- | --- |
| ![The original Orion PDF open on page 2, showing the 14-day access review window](docs/screenshots/source-pdf.jpg) | ![The Atlas approval queue showing an approved change request for the synthetic Orion policy](docs/screenshots/approval-queue.jpg) |

## Architecture

![Atlas architecture showing the React and FastAPI workspace app, PDF ingestion, LangGraph answer routing, and approval and monitoring flows](docs/architecture.svg)

## How it works

1. **Upload and extract.** React requests a presigned URL from FastAPI and uploads the PDF to Amazon S3 or local MinIO. The API verifies the upload. A background worker extracts embedded text or runs OCR and stores the results by page in PostgreSQL.
2. **Index and retrieve.** PostgreSQL provides keyword search. With semantic search enabled, an index worker chunks completed pages, embeds the chunks with Amazon Bedrock Titan Text Embeddings V2, and stores the vectors in a workspace-specific Pinecone namespace. Search hits are resolved back to current page text in PostgreSQL.
3. **Answer and cite.** LangGraph routes recognized questions to deterministic retrieval and evidence checks. For other questions, the configured semantic path retrieves excerpts and Gemini selects and reviews a candidate. The API rechecks workspace access and page evidence before returning a verbatim quote with a clickable citation. It abstains when the evidence is insufficient.
4. **Review and monitor.** PostgreSQL stores answer history, feedback, approval decisions, and audit events. Admin approval records the decision, and document changes remain a separate operation. Prometheus scrapes API metrics, and Grafana displays request rates, p95 latency, and errors.

## Repository layout

| Path | Purpose |
| --- | --- |
| `apps/api/` | FastAPI, LangGraph, ingestion and indexing workers, and database migrations |
| `apps/web/` | React workspace, document search, PDF viewer, and approvals |
| `docs/` | Architecture diagram and application screenshots |
| `observability/` | Prometheus scrape configuration and Grafana provisioning |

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

## Run tests and check service readiness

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

## Try workspace sign-in and document upload locally

Use a synthetic PDF up to 10 MiB. Start PostgreSQL with `docker compose up -d db` and set `POSTGRES_PORT=55432` in `.env` if host port `5432` is occupied. The local launcher uses loopback ports `8000` for FastAPI, `8001` for simulated storage, and `8002` for mock OpenID Connect. Stop the Compose API and web services first if they are running.

From `apps/api`, apply the migration and start the loopback-only launcher. It seeds synthetic accounts and memberships in PostgreSQL and starts both simulators.

```sh
uv sync --locked
uv run --locked --env-file ../../.env alembic upgrade head
uv run --locked --env-file ../../.env alembic current
uv run --locked --env-file ../../.env python -m dev_upload
```

From `apps/web`, run `npm ci` and `npm run dev` with Node.js 24. Open [Service status](http://127.0.0.1:5173/), select **Sign in**, and choose **Alex** on the mock login page. Select **Acme** as the active workspace. Under **Document upload**, choose a synthetic PDF and select **Upload PDF**. The page shows **Verified** after FastAPI commits the result.

- If confirmation is interrupted, use **Check verification** to recover the saved intent. After session expiry, sign in as the same account and select the same workspace to resume it.
- Select **Beta** to see Alex's member access. Switch back to **Acme** for the upload controls. An app session lasts eight hours. **Sign out** ends the current app session and clears that account's saved intents in the current tab.
- Restarting the launcher clears simulated storage. PostgreSQL retains its sessions, memberships, and document records. Previously verified results remain available to an authorized admin.

### Verify workspace authorization

From `apps/api`, opt in to the integration suite after migrating a local test database to the current Alembic head:

```sh
RUN_POSTGRES_INTEGRATION=1 uv run --locked --env-file ../../.env pytest -q
```

The suite uses synthetic identities and mocks provider and AWS calls. PostgreSQL runs the actual session, membership, migration, and document queries.

### Standard API configuration

The `app.main:app` entry point enables sign-in when all four settings are present. It requires an HTTPS web origin and HTTPS issuer. The loopback mock configuration is supplied only by the local launcher.

| Setting | Purpose |
| --- | --- |
| `IDENTITY_WEB_ORIGIN` | Exact browser-facing origin, without a trailing slash. Serve the frontend and `/api/` under this origin. |
| `OIDC_ISSUER` | Trusted Keycloak realm issuer, without a trailing slash. |
| `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | Confidential web client using authorization code and S256 PKCE. |

Register `<IDENTITY_WEB_ORIGIN>/api/auth/callback` as the client's exact redirect URI and use RS256 ID tokens. Provision the actor by verified issuer and subject and grant workspace membership in PostgreSQL. Global provider logout and production provisioning are outside the local milestone.

### Use local MinIO for the upload

Run MinIO with TLS and publish its API port on loopback. Create a private bucket and allow the exact web origin for browser `PUT` requests. The browser must trust MinIO's certificate. Run the standard API entry point with these settings to use MinIO's real S3-compatible endpoint.

| Setting | Local value |
| --- | --- |
| `DOCUMENT_UPLOAD_BUCKET` | The private MinIO bucket name. |
| `DOCUMENT_UPLOAD_REGION` | The MinIO region, typically `us-east-1`. |
| `DOCUMENT_UPLOAD_LOCAL_ENDPOINT` | The HTTPS loopback origin and port, for example `https://127.0.0.1:9000`. |
| `DOCUMENT_UPLOAD_LOCAL_ACCESS_KEY`, `DOCUMENT_UPLOAD_LOCAL_SECRET_KEY` | Explicit MinIO credentials. |
| `DOCUMENT_UPLOAD_LOCAL_CA_FILE` | Optional local CA bundle path for FastAPI's storage requests. |

The standard API uses path-style URLs for MinIO. The browser uploads directly to the configured endpoint and FastAPI confirms by checking metadata, checksum, and the PDF header. `python -m dev_upload` provides the in-memory quick-start simulator.

The S3 adapter uses `DOCUMENT_UPLOAD_BUCKET` and `DOCUMENT_UPLOAD_REGION` with the AWS SDK credential chain. Real S3 requires a private bucket with conditional-write policy and CORS. Live identity-provider and AWS smoke tests require separate approval.

## Extract text from verified PDFs locally

Configure the standard API and a private TLS MinIO bucket as above. Apply Alembic revision `0003_document_ingestion` by upgrading to head before starting the updated API and worker. The migration queues previously verified documents. Existing objects must be available in the configured bucket for extraction to succeed.

Install Poppler's `pdftoppm`, Tesseract, and its English language data for host runs. Run `tesseract --list-langs` to check for `eng`. From `apps/api`, start the worker in a separate terminal with the same database and MinIO settings as the API.

```sh
uv sync --locked
uv run --locked --env-file ../../.env alembic upgrade head
uv run --locked --env-file ../../.env alembic current
uv run --locked --env-file ../../.env python -m app.extraction_worker
```

The worker defaults to explicit loopback MinIO configuration. Run it on Linux for the parser address-space cap. Build the Linux worker with `docker build --target worker -t enterprise-ai-worker apps/api` from the repository root. The image includes Poppler, Tesseract, and English data and runs the worker as an unprivileged user. For local MinIO, share its network namespace to reach its HTTPS loopback port, mount the CA file, and connect to PostgreSQL using its container-network address and port. Host processes use `POSTGRES_PORT=55432` if port `5432` is occupied.

Sign in as a workspace admin and upload a synthetic text PDF or scan. Upload confirmation shows **Verified**. The **Text extraction** section shows **Queued**, **Running**, **Complete**, or **Failed** for each verified PDF in the active workspace. Page text lives in PostgreSQL. The worker uses embedded text where available and runs English OCR on textless pages with images. OCR handles up to eight such pages per document, renders each at up to 2,400 pixels on its long edge, and shares the parser's 25-second deadline. A successful extraction with zero text pages shows **Complete** with **No text found**. Encrypted or unreadable PDFs show **Failed**.

Select **Retry extraction** for a failed result or **Reprocess** for a complete result with no text. The action queues a new attempt on the same verified upload. This also lets an admin OCR an image-only document that completed with empty text before OCR was available.

### Configure the worker for Amazon S3

Set `DOCUMENT_EXTRACTION_STORAGE=s3`, `DOCUMENT_UPLOAD_BUCKET`, and `DOCUMENT_UPLOAD_REGION`. Unset `DOCUMENT_UPLOAD_LOCAL_*`. Use the standard AWS SDK credential chain, preferably the workload's IAM role. Scope the worker's `s3:GetObject` permission to the document prefix in the configured private bucket and grant the read permissions required by the bucket's encryption policy. The download compares the full object's size and SHA-256 with PostgreSQL before parsing. Amazon S3 configuration is covered by an offline SDK test. Live AWS validation requires separate approval. [Boto3 credentials](https://docs.aws.amazon.com/boto3/latest/guide/credentials.html) · [S3 GetObject](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html)

### Verify the backend and worker independently

Use an isolated, migrated local PostgreSQL database and a private MinIO test bucket. Keep the standalone worker stopped during these tests so the integration checks can control claims deterministically. Run the two checks from `apps/api` with only synthetic fixtures.

```sh
RUN_POSTGRES_INTEGRATION=1 RUN_MINIO_INTEGRATION=1 uv run --locked --env-file ../../.env pytest -q tests/test_extraction_integration.py -k backend
RUN_POSTGRES_INTEGRATION=1 RUN_MINIO_INTEGRATION=1 uv run --locked --env-file ../../.env pytest -q tests/test_extraction_integration.py -k worker
```

After the tests, start the standalone worker and run the browser upload flow against local Keycloak, MinIO, and PostgreSQL. The in-memory `dev_upload` simulator serves the upload flow. Its process-local objects are unavailable to a separate worker.

## Local observability

Start the optional Prometheus and Grafana services with `docker compose --profile observability up --build -d`. Prometheus scrapes the API on the Compose network and publishes its UI at [Prometheus](http://127.0.0.1:9090/). Open [Grafana](http://127.0.0.1:3000/) and select **Enterprise AI API** for request rate, p95 latency, and error rate. The local Grafana user is `admin`. Set `GRAFANA_ADMIN_PASSWORD` to use a different password from the Compose development default `enterprise-ai-local-only`. If port 9090 or 3000 is in use, adjust the host port mapping for the observability service.

The API exposes `/metrics` only when `ENTERPRISE_METRICS_ENABLED=1`. Compose enables it on the local stack. Host runs can set the variable before starting the API. Metric labels use route templates, a bounded set of HTTP methods, and status classes. Keep the scrape endpoint on the internal monitoring network when deploying.

## Semantic search and Gemini answers

Keyword search and extractive answers work with local PostgreSQL, MinIO, and the mock identity provider. For a separately configured semantic deployment, use a Pinecone dense cosine index with 512 dimensions and an AWS identity that can invoke Titan Text Embeddings V2. Set these server-side values in your local environment:

| Variable | Purpose |
| --- | --- |
| `ENTERPRISE_SEMANTIC_ENABLED=1` | Enable the Titan and Pinecone paths. |
| `AWS_REGION` | Region used by the Bedrock runtime. The AWS SDK uses its normal credentials chain. |
| `PINECONE_INDEX_HOST` | The index DNS name without a protocol or path. |
| `PINECONE_API_KEY` | API credential with access to the index. |
| `ENTERPRISE_GEMINI_ENABLED=1`, `GEMINI_API_KEY`, `GEMINI_MODEL` | Optionally enable Google Gemini for questions outside the deterministic grammar. |

Apply migrations, then index a verified, completely extracted test document. From `apps/api`:

```sh
uv run --locked --env-file ../../.env python -m app.document_semantic --workspace "$workspace_id" --document "$document_id"
```

For ongoing indexing in an authorized workspace, pass `--watch` instead of `--document` and keep the command running as a separate process. The workspace is the unit of both indexing and search. Titan receives page chunks at index time and a query at search time. Pinecone stores the vectors with source IDs. PostgreSQL publishes only successfully indexed extraction generations and supplies the current excerpts and original page citations. Use an index dedicated to this application. Reindex each workspace when changing indexes.

**Search by meaning** uses the vector index. When Gemini is also configured, the LangGraph workflow can ask Gemini to choose and review an excerpt for an unrecognized question. Google receives bounded evidence excerpts and the question. The API publishes the original excerpt after evidence and access checks. Keyword search and the deterministic answer path can be used without the optional credentials.

## Answer history and approval queue

Workspace admins can reopen their past questions under **Answer history** and mark an answer as helpful or unhelpful. The latest-answer view restores independently. Under **Approvals**, an admin can submit a document deletion or policy change for review. The queue records the requester, reviewer, timestamp and terminal decision. Document changes require a separate operation. Admins can read recent audit events through `GET /api/documents/approvals/audit` using the same active workspace session. The local regression suite exercises simultaneous decisions and workspace isolation.
