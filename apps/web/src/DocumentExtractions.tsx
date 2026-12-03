import { useEffect, useState } from 'react'

import { documentExtractions, useRetryDocumentExtractionMutation, type ExtractionStatus } from './statusApi'
import { uploadErrorCode, type UploadAuthorization, type UploadScope } from './uploadClient'

const statusLabel: Record<ExtractionStatus, string> = {
  queued: 'Queued', running: 'Running', complete: 'Complete', failed: 'Failed',
}

const statusClass: Record<ExtractionStatus, string> = {
  queued: 'text-slate-600', running: 'text-blue-700', complete: 'text-emerald-700', failed: 'text-red-700',
}

const failureMessage: Record<string, string> = {
  encrypted_pdf: 'The PDF is encrypted.',
  invalid_pdf: 'The PDF structure could not be read.',
  extraction_limit_exceeded: 'The PDF exceeded the extraction limits.',
  source_missing: 'The verified PDF could not be found in storage.',
  source_mismatch: 'The stored PDF differs from the verified upload.',
  storage_unavailable: 'Storage was unavailable during extraction.',
  worker_interrupted: 'The worker stopped before finishing extraction.',
}

const button =
  'rounded-lg border border-slate-300 px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-900'

export function DocumentExtractions({ scope, auth, onAccessFailure }: {
  scope: UploadScope
  auth: UploadAuthorization
  onAccessFailure: () => void
}) {
  const [cursor, setCursor] = useState<string>()
  const [feedback, setFeedback] = useState('')
  const [requeue, { isLoading: retrying }] = useRetryDocumentExtractionMutation()
  const activeScope = { ...scope, contextVersion: auth.context_version }
  const args = { ...activeScope, cursor }
  const { currentData, error, isFetching } = documentExtractions.useQueryState(args)
  const accessFailure = error && 'status' in error &&
    (error.status === 401 || error.status === 403 || error.status === 409)
  const active = !accessFailure && currentData?.items.some(
    ({ extraction_status }) => extraction_status === 'queued' || extraction_status === 'running',
  )
  const { refetch } = documentExtractions.useQuerySubscription(args, {
    pollingInterval: active ? 2_000 : 0,
    refetchOnMountOrArgChange: true,
  })

  useEffect(() => {
    if (accessFailure) onAccessFailure()
  }, [accessFailure, onAccessFailure])

  const page = accessFailure ? undefined : currentData

  async function retry(documentId: string, finishedAt: string) {
    setFeedback('')
    try {
      await requeue({ ...activeScope, auth, documentId, finishedAt }).unwrap()
      setFeedback('Extraction queued.')
    } catch (error) {
      const code = uploadErrorCode(error)
      if (['authentication_required', 'workspace_admin_required', 'workspace_context_changed', 'csrf_invalid'].includes(code)) {
        onAccessFailure()
      }
      setFeedback(code === 'extraction_changed' ? 'The extraction status changed.' : 'Could not queue the extraction.')
    }
  }

  return (
    <section aria-labelledby="extraction-title" className="mt-8 rounded-xl border border-slate-200 bg-white p-5 shadow-xs sm:p-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 id="extraction-title" className="text-xl font-semibold">Text extraction</h2>
        <button type="button" className={button} onClick={() => void refetch()}>Refresh statuses</button>
      </div>
      {error && <p role="status" className="mt-3 text-sm text-slate-600">Extraction statuses could not be refreshed.</p>}
      {feedback && <p role="status" className="mt-3 text-sm text-slate-600">{feedback}</p>}
      {!error && !page && <p role="status" className="mt-3 text-sm text-slate-600">Loading extraction statuses…</p>}
      {page?.items.length === 0 && <p className="mt-3 text-sm text-slate-600">No verified PDFs in this workspace.</p>}
      {page && page.items.length > 0 && (
        <ul aria-label="Document extraction statuses" aria-live="polite" className="mt-3 divide-y divide-slate-200">
          {page.items.map((item) => {
            const action = item.extraction_status === 'failed'
              ? 'Retry extraction'
              : item.extraction_status === 'complete' && item.text_page_count === 0 ? 'Reprocess' : null
            const { finished_at: finishedAt } = item
            return (
              <li key={item.document_id} className="flex flex-wrap items-start justify-between gap-x-4 gap-y-1 py-3">
                <div className="min-w-0 grow">
                  <p className="font-medium wrap-anywhere text-slate-900">{item.filename}</p>
                  {item.extraction_status === 'complete' && (
                    <p className="text-sm text-slate-600">
                      {item.text_page_count === 0 && 'No text found · '}
                      {item.page_count} {item.page_count === 1 ? 'page' : 'pages'}
                    </p>
                  )}
                  {item.extraction_status === 'failed' && (
                    <p className="text-sm text-slate-600">
                      {failureMessage[item.error_code ?? ''] ?? 'Text extraction could not be completed.'}
                    </p>
                  )}
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <span className={`text-sm font-medium ${statusClass[item.extraction_status]}`}>
                    {statusLabel[item.extraction_status]}
                  </span>
                  {action && finishedAt && (
                    <button
                      type="button"
                      className={`${button} disabled:opacity-50`}
                      aria-label={`${action} for ${item.filename}`}
                      disabled={retrying || isFetching}
                      onClick={() => void retry(item.document_id, finishedAt)}
                    >
                      {action}
                    </button>
                  )}
                </div>
              </li>
            )
          })}
        </ul>
      )}
      {page && (cursor || page.next_cursor) && (
        <div className="mt-3 flex flex-wrap gap-2" aria-label="Extraction status pages">
          {cursor && <button type="button" className={button} onClick={() => setCursor(undefined)}>Newest PDFs</button>}
          {page.next_cursor && (
            <button type="button" className={button} onClick={() => setCursor(page.next_cursor ?? undefined)}>
              Older PDFs
            </button>
          )}
        </div>
      )}
    </section>
  )
}
