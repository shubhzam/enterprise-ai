# Document upload dataflow

Design for approval · December 2, 2026

## Successful upload

An Acme workspace admin selects a synthetic `employee_handbook.pdf`. In local development, the backend launcher supplies the synthetic admin context. The browser generates one idempotency UUID, hashes the file, and uses the page's origin for FastAPI requests. The signed upload goes directly to the storage endpoint.

```mermaid
sequenceDiagram
    actor Admin as Workspace admin
    participant B as Browser
    participant A as FastAPI via Vite
    participant P as PostgreSQL
    participant S as Private S3

    Admin->>B: Select synthetic employee_handbook.pdf
    B->>B: Check size and compute SHA-256
    B->>A: POST /api/documents/uploads with idempotency key
    A->>A: Require trusted workspace admin context
    A->>P: Insert tenant-owned pending intent
    P-->>A: Commit intent with fixed deadline
    A->>A: Sign create-only PutObject
    A-->>B: 201 with document ID and upload instructions
    B->>S: CORS preflight, then PUT the original File
    S->>S: Enforce signature, checksum, and create-only condition
    S-->>B: 200
    B->>A: POST /api/documents/{id}/complete
    A->>P: Read intent by trusted tenant and document ID
    P-->>A: Saved object key and expected metadata
    A->>S: HeadObject with checksums enabled
    S-->>A: Length, media type, SHA-256, and ETag
    A->>S: GetObject bytes 0–4 with matching ETag
    S-->>A: 206 with PDF signature
    A->>P: Change pending to verified and set verified_at
    P-->>A: Commit verification
    A-->>B: 200 with verified result
    B-->>Admin: Verified
```

### Example values

The example uses a symbolic digest `H` for the canonical Base64 SHA-256 of all 8,432 bytes. IDs and times are illustrative.

| Hop | Data |
| --- | --- |
| Browser → FastAPI | `POST /api/documents/uploads`, `Idempotency-Key: 914ad559-e03b-4f61-847c-ae57bf47db68`, with `filename = employee_handbook.pdf`, `size_bytes = 8432`, and `sha256 = H`. |
| FastAPI → PostgreSQL | Tenant UUID `b6a22500-fbb3-4263-9101-47f1187c616d` and admin actor UUID from the fixture. The new document UUID is `9d040823-ec37-4a2b-8b61-1691ceb3e024`. The row is pending with `created_at = 2026-12-02T20:00:00Z` and `upload_deadline = 2026-12-02T20:05:00Z`. |
| FastAPI → Browser | `201` with the new document UUID, deadline, and a short-lived `PUT` URL for the generated key. |
| Browser → S3 | Body is the original file. JavaScript sets `Content-Type: application/pdf`, `If-None-Match: *`, and `x-amz-checksum-sha256: H`. The user agent sends `Content-Length: 8432`. |
| Browser → FastAPI | Empty `POST /api/documents/9d040823-ec37-4a2b-8b61-1691ceb3e024/complete`. The tenant comes from the backend again. |
| FastAPI → S3 | For `tenants/b6a22500-fbb3-4263-9101-47f1187c616d/documents/9d040823-ec37-4a2b-8b61-1691ceb3e024.pdf`, compare HEAD length `8432`, type `application/pdf`, and checksum `H` to the row. Request the first five bytes using the HEAD ETag as a precondition and check for `%PDF-`. |
| PostgreSQL → FastAPI → Browser | Set the winning transition time to `2026-12-02T20:00:07Z`. Return `200` with `status = verified`, the same document UUID, and `verified_at = 2026-12-02T20:00:07Z`. |

## S3 accepted the object and PostgreSQL failed

```mermaid
sequenceDiagram
    participant B as Browser
    participant A as FastAPI
    participant P as PostgreSQL
    participant S as Private S3

    Note over P,S: Pending intent is durable and object exists
    B->>A: Confirm using the document UUID
    A->>P: Read tenant-scoped pending intent
    P-->>A: Expected object attributes
    A->>S: Verify metadata and PDF header
    S-->>A: Checks pass
    A->>P: Commit verified result
    P--xA: Connection lost during commit
    A-->>B: 503 database_unavailable if response is possible
    B->>A: Retry confirmation with the same document UUID
    A->>P: Read tenant-scoped state
    alt First commit succeeded
        P-->>A: Verified with original timestamp
    else First commit rolled back
        P-->>A: Pending
        A->>S: Verify the same object again
        S-->>A: Checks pass
        A->>P: Commit verified result
        P-->>A: Verified with committed timestamp
    end
    A-->>B: 200 with verified result
```

## Other retry and failure paths

| Case | Browser and API behavior | Persisted result |
| --- | --- | --- |
| Initiation timed out or signing failed after the insert | Retry with the same idempotency key and file metadata. FastAPI reuses the winning row and signs for the remaining time. A changed payload returns `409 idempotency_conflict`. | One intent and one immutable deadline. |
| Duplicate PUT or lost S3 response | Confirm using the same document ID. A replay that reached S3 after the first write can return `412`. The API checks the existing object. | One object key. |
| Confirm called twice or concurrently | Both requests use the tenant-scoped row. One conditional update wins. A concurrent loser reads the winning result. A later confirm returns the saved outcome directly. | One terminal state and one verification timestamp. |
| URL expired and the object exists | Confirm using the saved document ID. FastAPI verifies that object even after the signing window closes. | The original row can become verified. |
| URL expired and S3 reports no object | FastAPI returns `410 upload_window_expired`. The admin can explicitly start a new intent. A PUT that was already in progress can still appear later and can be confirmed using the original document ID. | The old intent remains pending. A new intent has its own key. |
| Object is absent and the window is open | FastAPI returns `409 upload_not_found`. The browser can retry the upload with the same file and intent. | Pending. |
| Different tenant submits the document UUID | The tenant-scoped lookup yields no row. FastAPI returns the generic `404 document_not_found` without querying S3. | The owner's row is untouched. |
| Backend storage timeout, access denial, or incomplete range response | FastAPI returns `503 storage_unavailable`. Retry confirmation using the same document ID. | Pending, with the intent available for recovery. |
| Stored object fails a definitive check | FastAPI commits rejection and returns `409 upload_rejected`. The admin can initiate a corrected file using a new key. | Rejected with a reason for operator review. |

## Verification boundary

Local and automated scenarios use synthetic PDFs, mock AWS calls, and exercise PostgreSQL directly during backend integration verification. The browser can use a simulated storage endpoint to check the request it builds. Real S3 preflight, signed browser headers, and policy enforcement are checked only in a separately approved live smoke test.

[Planning](01-document-upload-planning.md) · [Technical specification](02-document-upload-techspec.md)
