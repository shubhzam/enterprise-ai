# Enterprise AI copilot

Build the copilot in this repository with React and FastAPI. Preserve workspace authorization and original PDF citations across every milestone. Verify with synthetic PDFs and local services first. Live provider testing needs configured test resources and explicit authorization to send synthetic content.

## Architecture and delivery

| Stage | Scope |
| --- | --- |
| Current PDF workflow | Workspace sign-in and live admin authorization, S3-compatible verified uploads, page extraction and OCR, PostgreSQL search, cited extractive answers, and the original PDF viewer. |
| Conversation history | Save successful and abstaining answers per actor and workspace in PostgreSQL, list recent questions, and reopen answers with current evidence checks. Preserve the latest-answer behavior. |
| Semantic ingestion and retrieval | Chunk extracted pages with stable source offsets, generate Titan V2 embeddings, and index them in Pinecone within tenant scope. Treat PostgreSQL as authoritative for document eligibility and extraction generation. |
| Grounded chat | Use a conditional LangGraph workflow and Gemini. Bound evidence and conversation context, validate source support and live access before returning, and abstain when the evidence is insufficient. |
| Review and operations | Add approval decisions for sensitive requests and record audit events. Keep execution separate from approvals. Instrument the pipeline with Prometheus and Grafana and verify a reproducible CI workflow. |

## Conversation history acceptance

Backfill the previously saved latest answer. Append only outcomes that pass authorization and evidence validation. Preserve the latest result and append the history entry within the same transaction. Read history with live workspace-admin checks and both workspace and actor filters. Bound lists to ten question summaries per page. Reopen a specific answer only after confirming its citation evidence is current. Test migration, scope, concurrent submissions, cursor behavior and citation staleness with local fixtures.

## Semantic indexing contract

Index an explicitly selected verified document after extraction. Split page text into bounded excerpts with deterministic offsets. Store embeddings in a workspace-specific Pinecone namespace, using stable IDs derived from document, page, offsets, and the extraction generation. Publish the index generation in PostgreSQL only after all batches succeed. Repeating a partial job must be safe. For semantic search, authorize the active workspace before provider calls, then authorize again before fetching current page text. Discard results for other workspaces, unverified PDFs, and stale extraction versions. Return passages from PostgreSQL with original page citations.
