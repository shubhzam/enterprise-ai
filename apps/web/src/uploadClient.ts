const MAX_BYTES = 10 * 1024 * 1024
const METADATA_TIMEOUT_MS = 12_000
const UPLOAD_TIMEOUT_MS = 120_000
const INTENT_KEY = 'enterprise-ai.active-upload'
const UUID = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i

export type UploadIntent = {
  idempotencyKey: string
  documentId?: string
}

export type VerifiedUpload = {
  document_id: string
  status: 'verified'
  verified_at: string
}

type PendingUpload = {
  document_id: string
  status: 'pending'
  upload_deadline: string
  upload: { url: string; method: 'PUT'; headers: Record<string, string>; expires_at: string }
}

type UploadMetadata = { filename: string; size_bytes: number; sha256: string }

export class UploadApiError extends Error {
  readonly documentId?: string

  constructor(code: string, documentId?: string) {
    super(code)
    this.documentId = documentId
  }
}

export function readIntent(storage?: Storage): UploadIntent | null {
  try {
    const raw = (storage ?? window.sessionStorage).getItem(INTENT_KEY)
    const intent = raw === null ? null : JSON.parse(raw)
    if (intent && isUuid(intent.idempotencyKey)) {
      return {
        idempotencyKey: intent.idempotencyKey,
        documentId: isUuid(intent.documentId) ? intent.documentId : undefined,
      }
    }
  } catch {
    // The active intent is still usable in memory if browser storage is unavailable.
  }
  return null
}

export function saveIntent(intent: UploadIntent | null, storage?: Storage) {
  try {
    const session = storage ?? window.sessionStorage
    if (intent) {
      session.setItem(INTENT_KEY, JSON.stringify({
        idempotencyKey: intent.idempotencyKey,
        documentId: intent.documentId,
      }))
    } else {
      session.removeItem(INTENT_KEY)
    }
  } catch {
    // The UI can still retry using the active intent in memory.
  }
}

function isUuid(value: unknown): value is string {
  return typeof value === 'string' && UUID.test(value)
}

function field(value: unknown, key: string): unknown {
  return typeof value === 'object' && value !== null && key in value
    ? (value as Record<string, unknown>)[key]
    : undefined
}

export function uploadErrorCode(error: unknown): string {
  if (error instanceof UploadApiError) return error.message
  const code = field(field(error, 'data'), 'code')
  return typeof code === 'string' ? code : 'request_failed'
}

export async function uploadMetadata(file: File): Promise<UploadMetadata> {
  if (!/\.pdf$/i.test(file.name) || !file.name.slice(0, -4).trim()) {
    throw new UploadApiError('invalid_file_type')
  }
  if (file.size < 5 || file.size > MAX_BYTES) {
    throw new UploadApiError('invalid_file_size')
  }
  const digest = await crypto.subtle.digest('SHA-256', await file.arrayBuffer())
  const sha256 = btoa(String.fromCharCode(...new Uint8Array(digest)))
  return { filename: file.name, size_bytes: file.size, sha256 }
}

export async function initiateUpload(metadata: UploadMetadata, idempotencyKey: string) {
  const response = await fetch('/api/documents/uploads', {
    method: 'POST',
    headers: {
      Accept: 'application/json',
      'Content-Type': 'application/json',
      'Idempotency-Key': idempotencyKey,
    },
    body: JSON.stringify(metadata),
    cache: 'no-store',
    signal: AbortSignal.timeout(METADATA_TIMEOUT_MS),
  })
  const data: unknown = await response.json().catch(() => undefined)
  const documentId = field(data, 'document_id')
  if (!response.ok) {
    const code = field(data, 'code')
    throw new UploadApiError(
      typeof code === 'string' ? code : 'request_failed',
      isUuid(documentId) ? documentId : undefined,
    )
  }
  const status = field(data, 'status')
  if (!isUuid(documentId) || (status !== 'pending' && status !== 'verified')) {
    throw new UploadApiError('request_failed')
  }
  return data as PendingUpload | VerifiedUpload
}

export async function sendFile(file: File, upload: PendingUpload['upload']) {
  try {
    await fetch(upload.url, {
      method: upload.method,
      headers: upload.headers,
      body: file,
      credentials: 'omit',
      redirect: 'error',
      referrerPolicy: 'no-referrer',
      signal: AbortSignal.timeout(UPLOAD_TIMEOUT_MS),
    })
  } catch {
    // A transport failure can hide a successful write. Confirmation resolves the outcome.
  }
}
