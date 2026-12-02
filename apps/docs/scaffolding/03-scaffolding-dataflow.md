# Scaffolding dataflow

Worked example using the full Compose stack.

## Scenario

An Acme developer starts the local stack. Before a teammate begins testing in the browser, the developer checks whether the API can reach its database. The page opens at `http://127.0.0.1:5173/`. The browser uses the page’s origin. Vite resolves the internal `api` service name, and FastAPI connects to `db:5432`.

```mermaid
sequenceDiagram
    participant B as Browser and RTK Query
    participant V as Vite at port 5173
    participant A as FastAPI service
    participant P as PostgreSQL service
    par Liveness
        B->>V: GET /health
        V->>A: GET /health
        A-->>V: 200 ok
        V-->>B: 200 ok
    and Readiness
        B->>V: GET /ready
        V->>A: GET /ready
        A->>P: Authenticate and run SELECT 1
        alt Database returns 1
            P-->>A: One row with integer 1
            A-->>V: 200 ready
            V-->>B: 200 ready
        else Connection or query fails
            P--xA: Driver error or deadline
            A-->>V: 503 not_ready
            V-->>B: 503 not_ready
        end
    end
```

## Successful check

| Hop | Example data |
| --- | --- |
| Browser → Vite | `GET /health` and `GET /ready` with `Accept: application/json`. Both request bodies are empty. |
| Vite → FastAPI | `GET http://api:8000/health` and `GET http://api:8000/ready`. Paths pass through unchanged. |
| FastAPI → PostgreSQL | Connect to `db:5432` as `enterprise_ai`, targeting database `enterprise_ai`. Execute `SELECT 1` with zero parameters. The response contains one scalar integer, `1`. |
| FastAPI → Vite → browser | `/health` returns `200 {"status":"ok"}`. `/ready` returns `200 {"status":"ready","checks":{"postgresql":"available"}}`. Each carries a distinct `X-Request-ID` and `Cache-Control: no-store`. |
| RTK Query → React | Each request moves from pending to fulfilled. The page shows “API healthy” and “Database ready”. |

## PostgreSQL restart

The developer stops `db` while FastAPI and Vite stay up, then clicks Refresh. The liveness handler still returns `200`. The readiness handler attempts a fresh connection and receives a driver error. Vite forwards the `503` and its JSON body. RTK Query exposes the numeric error status and response data. The page displays “API healthy” and “Database unavailable”.

```http
HTTP/1.1 503 Service Unavailable
Content-Type: application/json
Cache-Control: no-store
X-Request-ID: 8fda252b-bb91-4603-855a-6dfb25c0dd40

{"status":"not_ready","checks":{"postgresql":"unavailable"}}
```

```json
{"event":"readiness_failed","dependency":"postgresql","reason":"database_error","duration_ms":24,"request_id":"8fda252b-bb91-4603-855a-6dfb25c0dd40"}
```

The developer uses the request ID to find the corresponding warning, starts `db`, and refreshes after PostgreSQL accepts connections. The next readiness response returns `200` and the page recovers. Each probe describes the state at the time of its own request.

Metrics, persistent workflow state, and model I/O are n/a.
