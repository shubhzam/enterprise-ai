import { useEffect, useRef, useState, type FormEvent } from 'react'

import {
  initiateUpload,
  readIntent,
  saveIntent,
  sendFile,
  UploadApiError,
  uploadErrorCode,
  uploadMetadata,
  workspaceHeaders,
  type UploadAuthorization,
  type UploadIntent,
  type UploadScope,
} from './uploadClient'
import { useCompleteDocumentUploadMutation } from './statusApi'

type Stage = 'idle' | 'preparing' | 'uploading' | 'verifying' | 'verified' | 'retry' | 'expired' | 'restart'

const stageMessage: Partial<Record<Stage, string>> = {
  preparing: 'Preparing file…',
  uploading: 'Uploading…',
  verifying: 'Verifying upload…',
  verified: 'Verified',
}

const errors: Record<string, { stage: Stage; message: string }> = {
  invalid_file_type: { stage: 'retry', message: 'Choose a PDF file.' },
  invalid_file_size: { stage: 'retry', message: 'Choose a nonempty PDF up to 10 MiB.' },
  invalid_request: { stage: 'retry', message: 'Check that the file has a valid PDF filename and size.' },
  idempotency_conflict: {
    stage: 'retry',
    message: 'This upload uses a different file. Choose the original file or start a new upload.',
  },
  upload_not_found: { stage: 'retry', message: 'The file has not reached storage. Retry the upload.' },
  upload_window_expired: {
    stage: 'expired',
    message: 'The upload window expired. Check for an upload in progress or start a new upload.',
  },
  upload_rejected: {
    stage: 'restart',
    message: 'The stored file failed verification. Start a new upload with a valid PDF.',
  },
  document_not_found: { stage: 'restart', message: 'This upload could not be found. Start a new upload.' },
  authentication_required: { stage: 'retry', message: 'Sign in again to continue this upload.' },
  workspace_admin_required: { stage: 'retry', message: 'Workspace admin access is required.' },
  workspace_context_changed: { stage: 'retry', message: 'Your active workspace has changed.' },
  csrf_invalid: { stage: 'retry', message: 'Refresh your workspace and try again.' },
}

const accessFailures = new Set([
  'authentication_required', 'workspace_admin_required', 'workspace_context_changed', 'csrf_invalid',
])

const retryLater = { stage: 'retry' as const, message: 'Upload could not be confirmed. Try again.' }
const secondaryButton =
  'rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-900 disabled:opacity-50'

export function DocumentUpload({ auth, scope, onAccessFailure, onVerified }: {
  auth: UploadAuthorization
  scope: UploadScope
  onAccessFailure: () => void
  onVerified: (documentId: string) => void
}) {
  const [intent, setIntent] = useState(() => readIntent(scope))
  const [file, setFile] = useState<File | null>(null)
  const [stage, setStage] = useState<Stage>('idle')
  const [message, setMessage] = useState('')
  const [complete] = useCompleteDocumentUploadMutation()
  const active = useRef<AbortController | null>(null)
  const fileInput = useRef<HTMLInputElement>(null)
  const busy = stage === 'preparing' || stage === 'uploading' || stage === 'verifying'

  useEffect(() => () => active.current?.abort(), [])

  function retain(next: UploadIntent | null) {
    setIntent(next)
    saveIntent(scope, next)
  }

  function showVerified(documentId: string) {
    retain(null)
    setStage('verified')
    onVerified(documentId)
  }

  async function verify(documentId: string, signal: AbortSignal) {
    signal.throwIfAborted()
    setStage('verifying')
    const pending = complete({ documentId, headers: workspaceHeaders(auth) })
    signal.addEventListener('abort', pending.abort, { once: true })
    try {
      const result = await pending.unwrap()
      signal.throwIfAborted()
      if (result.status !== 'verified') throw new UploadApiError('request_failed')
      showVerified(result.document_id)
    } finally {
      signal.removeEventListener('abort', pending.abort)
    }
  }

  async function run(operation: (signal: AbortSignal) => Promise<void>) {
    if (active.current) return
    const controller = new AbortController()
    active.current = controller
    setMessage('')
    try {
      await operation(controller.signal)
    } catch (error) {
      if (controller.signal.aborted) return
      const code = uploadErrorCode(error)
      const feedback = errors[code] ?? retryLater
      setStage(feedback.stage)
      setMessage(feedback.message)
      if (accessFailures.has(code)) onAccessFailure()
    } finally {
      active.current = null
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!file) return
    const selected = file
    void run(async (signal) => {
      setStage('preparing')
      const metadata = await uploadMetadata(selected)
      signal.throwIfAborted()
      const current = intent ?? { idempotencyKey: crypto.randomUUID() }
      retain(current)
      const upload = await initiateUpload(metadata, current.idempotencyKey, auth, signal).catch(async (error: unknown) => {
        signal.throwIfAborted()
        if (
          error instanceof UploadApiError &&
          error.message === 'upload_window_expired' &&
          error.documentId
        ) {
          retain({ ...current, documentId: error.documentId })
          await verify(error.documentId, signal)
          return null
        }
        throw error
      })
      signal.throwIfAborted()
      if (!upload) return
      if (upload.status === 'verified') {
        showVerified(upload.document_id)
        return
      }
      retain({ ...current, documentId: upload.document_id })
      setStage('uploading')
      await sendFile(selected, upload.upload, signal)
      await verify(upload.document_id, signal)
    })
  }

  function startNew() {
    retain(null)
    setFile(null)
    setStage('idle')
    setMessage('')
    if (fileInput.current) {
      fileInput.current.value = ''
      fileInput.current.focus()
    }
  }

  const documentId = intent?.documentId
  const statusText = stageMessage[stage] ?? (message || (intent ? 'An upload is available to resume.' : ''))

  return (
    <section aria-labelledby="upload-title" className="mt-8 rounded-xl border border-slate-200 bg-white p-5 shadow-xs sm:p-6">
      <h2 id="upload-title" className="text-xl font-semibold">Document upload</h2>
      <p id="upload-help" className="mt-1 text-sm text-slate-600">
        Choose a PDF up to 10 MiB. Use a synthetic document in local development.
      </p>
      <form onSubmit={submit} className="mt-5 space-y-4">
        <label htmlFor="upload-file" className="block text-sm font-medium">PDF file</label>
        <input
          ref={fileInput}
          id="upload-file"
          type="file"
          accept=".pdf,application/pdf"
          aria-describedby="upload-help"
          disabled={busy || stage === 'verified'}
          onChange={(event) => setFile(event.target.files?.[0] ?? null)}
          className="block w-full text-sm text-slate-700 file:mr-3 file:rounded-lg file:border-0 file:bg-slate-100 file:px-4 file:py-2 file:font-medium file:text-slate-900 disabled:opacity-60"
        />
        <div className="flex flex-wrap gap-2">
          <button
            type="submit"
            disabled={!file || busy || stage === 'expired' || stage === 'restart' || stage === 'verified'}
            className="rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-900 disabled:opacity-50"
          >
            {intent ? 'Retry upload' : 'Upload PDF'}
          </button>
          {documentId && stage !== 'restart' && (
            <button
              type="button"
              className={secondaryButton}
              disabled={busy}
              onClick={() => void run((signal) => verify(documentId, signal))}
            >
              Check verification
            </button>
          )}
          {(intent || stage === 'verified') && (
            <button type="button" className={secondaryButton} disabled={busy} onClick={startNew}>
              Start new upload
            </button>
          )}
        </div>
        <p role="status" aria-label="Upload status" className={`min-h-5 text-sm ${stage === 'verified' ? 'font-semibold text-emerald-700' : 'text-slate-700'}`}>
          {statusText}
        </p>
      </form>
    </section>
  )
}
