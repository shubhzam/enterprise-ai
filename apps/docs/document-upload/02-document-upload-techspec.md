# Document upload techspec

Design for approval · December 2, 2026

## 1. Versions and APIs

Versions below come from the scaffold lockfiles and Compose configuration, with the proposed AWS dependency listed separately. Relevant official documentation was checked on December 2, 2026.

| Component | Target and use | Official references |
| --- | --- | --- |
| Python and FastAPI | Python 3.13.18, FastAPI 0.165.0, and Pydantic 2.14.4. Use FastAPI dependencies for trusted identity and Pydantic for the JSON contract. | [Python](https://www.python.org/downloads/release/python-31318/), [FastAPI release](https://fastapi.tiangolo.com/release-notes/#01650-2026-11-18), [Dependencies](https://fastapi.tiangolo.com/tutorial/dependencies/), [Pydantic changelog](https://docs.pydantic.dev/latest/changelog/) |
| PostgreSQL and migrations | PostgreSQL 18.7, SQLAlchemy 2.1.9, Psycopg 3.3.9, and Alembic 1.20.1. Reuse the async database engine and explicit Alembic command. | [PostgreSQL 18.7](https://www.postgresql.org/docs/18/release-18-7.html), [SQLAlchemy asyncio](https://docs.sqlalchemy.org/en/21/orm/extensions/asyncio.html), [Psycopg dialect](https://docs.sqlalchemy.org/en/21/dialects/postgresql.html#psycopg), [Psycopg 3.3.9](https://pypi.org/project/psycopg-binary/3.3.9/), [Alembic](https://alembic.sqlalchemy.org/en/latest/autogenerate.html) |
| AWS | Add Boto3 1.44.18 and resolve its Botocore dependency in `uv.lock`. Use `generate_presigned_url`, `HeadObject` with checksum mode, and a ranged `GetObject`. | [Boto3 release](https://pypi.org/project/boto3/1.44.18/), [Presigning](https://docs.aws.amazon.com/boto3/latest/reference/services/s3/client/generate_presigned_url.html), [PutObject](https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutObject.html), [HeadObject](https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html), [GetObject](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html) |
| Web | Node.js 24 LTS, React 19.3.1, Redux Toolkit 2.16.0, and Vite 8.4.0. Use Web Crypto SHA-256, Fetch for the upload, and RTK Query for confirmation. | [Node.js 24](https://nodejs.org/en/blog/release/v24.20.0), [React](https://github.com/react/react/releases/tag/v19.3.1), [Redux Toolkit](https://github.com/reduxjs/redux-toolkit/releases/tag/v2.16.0), [RTK Query mutations](https://redux.js.org/toolkit/rtk-query/usage/mutations), [Vite release](https://github.com/vitejs/vite/releases/tag/v8.4.0), [Vite proxy](https://vite.dev/config/server-options#server-proxy), [Web Crypto](https://w3c.github.io/webcrypto/#SubtleCrypto-method-digest), [Fetch](https://fetch.spec.whatwg.org/#http-network-or-cache-fetch) |

## 2. Identity and access

Both routes require a workspace admin. A FastAPI dependency returns a backend-established actor UUID, active tenant UUID, and admin grant for that tenant. Requests supply document metadata, a retry key, or a document UUID. Actor and tenant fields are absent from the request contract. The route authorizes first and scopes every document read and update by tenant. Missing or foreign documents return the same `404` to an authorized workspace admin. A foreign request performs no S3 call.

A separate local launcher binds the API to loopback and injects one fixed synthetic actor and tenant selected at process start. The browser cannot change fixture identity. Automated tests override the dependency with two tenant admins, a same-tenant colleague, a non-admin, or an anonymous caller. The normal entry point denies access when no trusted identity provider is configured. Local user or workspace records and production sign-in are outside this design.

## 3. HTTP contract

All defined responses carry `Cache-Control: no-store` and a server-generated `X-Request-ID`. Error responses have a stable `code`. An error tied to an already-disclosed intent can include `document_id`. Use a generic body for all document `404` responses.

### Initiate

`POST /api/documents/uploads` requires an `Idempotency-Key` header containing a browser-generated UUID and a JSON body with these fields.

| Field | Validation |
| --- | --- |
| `filename` | A basename of at most 255 UTF-8 bytes with a case-insensitive `.pdf` suffix and a nonempty stem. Reject control characters and path separators. Preserve the accepted name for display. |
| `size_bytes` | A strict integer from 5 through 10,485,760 inclusive. |
| `sha256` | Canonical standard Base64 encoding of exactly 32 digest bytes, including normal padding. |

Reject extra JSON fields. FastAPI sets the expected media type to `application/pdf`. The browser hashes the exact file bytes before initiation. An identical retry uses the original key, filename, length, and digest. Selecting a new file or explicitly restarting uses a new key.

| Outcome | HTTP status and body |
| --- | --- |
| New intent committed and signed | `201` with `document_id`, `status: pending`, `upload_deadline`, and `upload` |
| Identical replay during the active window | `200` with the same pending response shape and document UUID. The newly signed URL uses the remaining window. |
| Identical replay after verification | `200` with `document_id`, `status: verified`, and the original `verified_at` |
| Changed fields under the same key | `409 idempotency_conflict` |
| Identical replay of a rejected intent | `409 upload_rejected` |
| Identical replay after its signing window ends, while pending | `410 upload_window_expired` with `document_id`. Confirmation can still recover an object. |

`upload` provides the HTTPS `url`, `method: PUT`, nominal signature `expires_at`, and the three headers the browser sets. The browser supplies `Content-Type: application/pdf`, `If-None-Match: *`, and `x-amz-checksum-sha256: <sha256>` per the response. The user agent sets the signed `Content-Length` from the fixed-length `File` body. The nominal signature expiry is at or before the stored upload deadline. Temporary role credentials can shorten actual validity. [SigV4 query authentication](https://docs.aws.amazon.com/AmazonS3/latest/developerguide/sigv4-query-string-auth.html), [S3 URL expiry](https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-presigned-url.html), [Fetch network algorithm](https://fetch.spec.whatwg.org/#http-network-or-cache-fetch)

### Confirm

`POST /api/documents/{document_id}/complete` accepts an empty body. FastAPI obtains the bucket, object key, expected metadata, and checksum from backend configuration and the scoped document row.

| Outcome | HTTP status and body |
| --- | --- |
| Verified and committed, or already verified | `200` with `document_id`, `status: verified`, and the original `verified_at` |
| Document absent or belongs to another tenant | `404 document_not_found` |
| S3 reports the object absent and the window is open | `409 upload_not_found`, intent pending |
| S3 reports the object absent and the window has ended | `410 upload_window_expired`, intent pending |
| Definite mismatch committed, or previously rejected | `409 upload_rejected`, intent rejected |

Both routes use `401 authentication_required` for missing identity, `403 workspace_admin_required` for insufficient access, `422 invalid_request` for validation errors, and `503 database_unavailable` or `503 storage_unavailable` for recoverable infrastructure failures. A database commit with an ambiguous outcome returns `503` when a response is possible. The next request resolves the outcome by reading PostgreSQL.

## 4. PostgreSQL schema and transaction boundaries

Create the first explicit Alembic revision for `documents`. Use the existing synchronous migration environment and document the local `alembic upgrade head` command.

| Columns or constraint | Definition |
| --- | --- |
| `id`, `tenant_id`, `created_by`, `idempotency_key` | Backend-generated UUID primary key and required UUID ownership and retry fields. The fixture supplies tenant and actor IDs from trusted context. |
| `object_key`, `filename`, `expected_content_type` | Unique generated object key and required display name and media type. Store `application/pdf` as the expected type. Use a stable bucket configuration per database environment. |
| `expected_size_bytes`, `expected_sha256` | Required integer with the size check above and `bytea` checked to exactly 32 bytes. |
| `status`, `created_at`, `upload_deadline`, `verified_at`, `rejection_reason` | Require the state, creation timestamp, and deadline. Allow a nullable verification timestamp and rejection reason. Use `timestamptz` for timestamps and check that the deadline follows creation. Pending rows have neither result field. Verified rows have only a verification timestamp. Rejected rows have only an allowed rejection reason. |
| Unique `(tenant_id, created_by, idempotency_key)` | Serializes repeated initiation attempts for the same actor and tenant. |

Initiation runs `INSERT ... ON CONFLICT DO NOTHING RETURNING ...` and reads the winning row if another request inserted it. Use PostgreSQL's default Read Committed isolation so the subsequent read can see the committed winner. Compare the request fields before signing and close the transaction first. An intent has a single deadline five minutes after creation. No later request extends it. Set `ExpiresIn` to whole seconds within the remaining window and check the generated SigV4 issue time plus expiry before returning the URL. [PostgreSQL INSERT](https://www.postgresql.org/docs/18/sql-insert.html), [Read Committed](https://www.postgresql.org/docs/18/transaction-iso.html)

Confirmation reads the scoped row, returns any stored terminal outcome, and releases the DB connection before S3 I/O. After a definitive result, use a short transaction with an update filtered by `tenant_id`, `id`, and `status = 'pending'`, returning the new row. A concurrent loser reads the winning state. Set `verified_at` using database time on the winning update. Respond with a terminal outcome after its commit. Missing objects and infrastructure errors cause no state transition. [PostgreSQL constraints](https://www.postgresql.org/docs/18/ddl-constraints.html), [Concurrent UPDATE behavior](https://www.postgresql.org/docs/18/transaction-iso.html)

## 5. S3 contract

1. In a configured general-purpose bucket, generate the key `tenants/<tenant_uuid>/documents/<document_uuid>.pdf`. Sign a single `PutObject` with `ContentLength`, `ContentType`, `ChecksumSHA256`, and `IfNoneMatch="*"` using SigV4. An offline signer test with synthetic credentials checks the signed header names, method, object address, and expiry. S3 enforces exact length through the signed header and verifies SHA-256 against the received bytes. A conditional replay can return `412`, and a conflicting write can return `409`. [S3 conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html), [S3 checksum handling](https://docs.aws.amazon.com/AmazonS3/latest/userguide/checking-object-integrity-upload.html)
2. Call `HeadObject(ChecksumMode="ENABLED")` with the persisted key. Require matching `ContentLength`, `ContentType`, and `ChecksumSHA256`. A missing or different expected checksum is a mismatch. Treat ETag as an opaque condition for the next read.
3. Request `GetObject(Range="bytes=0-4", IfMatch=<head_etag>)` and close the returned stream in all paths. Require `206`, `ContentRange` covering bytes 0 through 4 of the expected length, and exactly five bytes. Reject the object if those bytes differ from `%PDF-`. Store `object_mismatch` or `invalid_pdf_header` for a definite rejection. A failed or inconsistent range read is a storage failure and stays pending. [S3 HeadObject](https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html), [S3 GetObject range and preconditions](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html)
4. Use a dedicated private bucket with Block Public Access, bucket-owner-enforced object ownership, SSE-S3, and HTTPS. Require create-only conditional writes on the document prefix. Give the backend IAM role prefix-scoped `s3:PutObject` and `s3:GetObject`, plus `s3:ListBucket` on the dedicated bucket so a missing object can produce `404` on HEAD. The browser receives only the signed PUT capability. Map a HEAD `403`, a timeout, or an unexpected storage response to `503 storage_unavailable`. Keep delete permission off the application role, and keep the verified prefix free of broad age-based expiration. [Conditional bucket policy](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes-enforce.html), [HeadObject permission behavior](https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html)
5. Allow only the configured web origins and `PUT` in S3 CORS, with the three browser-set headers above. The initial local origin is `http://127.0.0.1:5173`. The browser uses the upload response status and needs no exposed response headers. Keep AWS credentials and bucket configuration server-side. [S3 CORS configuration](https://docs.aws.amazon.com/AmazonS3/latest/userguide/ManageCorsUsing.html)

Use one configured Boto3 client per process and bounded worker-thread capacity for blocking SDK work, including streaming and closing the range body. Use a two-second connect timeout, three-second read timeout, and one total SDK attempt initially. Keep signing and verification outside DB transactions. Apply bounded database operation deadlines and keep the existing health and readiness contracts. [Botocore configuration](https://docs.aws.amazon.com/botocore/latest/reference/config.html)

## 6. Browser behavior

Route both FastAPI calls through the same-origin Vite development proxy. Keep the presigned URL in local function memory by using a small Fetch call for initiation. Confirm with an RTK Query mutation. Use Fetch with the `File` body, `credentials: "omit"`, `redirect: "error"`, and `referrerPolicy: "no-referrer"` for the S3 PUT. Display preparing, uploading, verifying, and the final outcome. Prevent overlapping submissions for the same active intent.

After a successful, timed-out, or ambiguous PUT, confirm with FastAPI. S3's conditional-write `409` and `412` responses and a potentially expired URL also lead to confirmation. Recoverable API errors offer a retry using the same document UUID. If S3 reports no object while the window is active, retry the same upload and re-initiate with the same key when a fresh URL is needed. After expiry, confirm any existing object before offering a new intent. Keep the active idempotency key and any known document UUID in tab session storage so a refresh can recover confirmation. Re-select the original file when a retry needs the bytes. Keep the file, checksum, URL, and signed headers out of persistent browser storage.

## 7. Observability

Emit structured results for initiation, verification, and infrastructure failure. Include request ID, document UUID when known, operation, outcome, and elapsed time. Capture dependency and a sanitized error category for recoverable failures. Keep credentials, URLs and query strings, signed headers, filenames, digests, request bodies, and file bytes out of application logs and client telemetry. Record the creator and terminal result in PostgreSQL for reconciliation.

## 8. Verification gates

| Gate | Evidence required |
| --- | --- |
| Backend HTTP and storage adapter | Synthetic successful upload; signed header and deadline contract; duplicate init with identical and changed metadata; reused document ID after signing failure; duplicate and concurrent confirmations; expiry with and without a stored object; clear missing/mismatch and storage failure outcomes; unauthorized, non-admin, same-tenant, and cross-tenant access. Assert foreign requests perform no S3 calls. |
| Local PostgreSQL | Apply Alembic on a fresh local database. Exercise concurrent initiation and confirmation against PostgreSQL, stable verification time, rollback and retry after S3 verification, and confirmation after a simulated lost commit response. Re-run existing readiness integration checks. Use `POSTGRES_PORT=55432` if the default host port is occupied. |
| Web after backend gate | Verify the upload, expiry, ambiguity and recovery paths with a synthetic PDF and simulated storage. Test the web flow and build with Node.js 24. Use a local HTTP storage test double where needed to inspect what Fetch sends. |
| Separately approved live S3 smoke test | Prove browser-generated signed length, real S3 CORS and permissions, expiry, conditional replay rejection, SHA-256 acceptance and mismatch handling, and the backend's checksum and range verification. Use only synthetic documents. |

Automated tests mock AWS calls. Paid provisioning and live-provider tests require separate approval.

[Planning](01-document-upload-planning.md) · [Dataflow](03-document-upload-dataflow.md)
