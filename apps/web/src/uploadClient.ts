const MAX_BYTES = 10 * 1024 * 1024
const METADATA_TIMEOUT_MS = 12_000
const UPLOAD_TIMEOUT_MS = 120_000
const INTENT_KEY = 'enterprise-ai.active-upload'
const UUID = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i

export type UploadIntent = {
  idempotencyKey: string
  documentId?: string
}

export type UploadScope = { actorId: string; workspaceId: string }
export type UploadAuthorization = { csrf_token: string; context_version: string }

export function workspaceHeaders(auth: UploadAuthorization) {
  return { 'X-CSRF-Token': auth.csrf_token, 'X-Workspace-Context': auth.context_version }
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

function intentKey({ actorId, workspaceId }: UploadScope) {
  return [INTENT_KEY, actorId, workspaceId].join('.')
}

export function readIntent(scope: UploadScope, storage?: Storage): UploadIntent | null {
  try {
    const raw = (storage ?? window.sessionStorage).getItem(intentKey(scope))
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

export function saveIntent(scope: UploadScope, intent: UploadIntent | null, storage?: Storage) {
  try {
    const session = storage ?? window.sessionStorage
    if (intent) {
      session.setItem(intentKey(scope), JSON.stringify({
        idempotencyKey: intent.idempotencyKey,
        documentId: intent.documentId,
      }))
    } else {
      session.removeItem(intentKey(scope))
    }
  } catch {
    // The UI can still retry using the active intent in memory.
  }
}

export function clearActorIntents(actorId: string, storage?: Storage) {
  try {
    const session = storage ?? window.sessionStorage
    const prefix = `${INTENT_KEY}.${actorId}.`
    for (let index = session.length - 1; index >= 0; index -= 1) {
      const key = session.key(index)
      if (key?.startsWith(prefix)) session.removeItem(key)
    }
    session.removeItem(INTENT_KEY)
  } catch {
    // Browser storage can be unavailable.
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

export async function initiateUpload(
  metadata: UploadMetadata, idempotencyKey: string, auth: UploadAuthorization, signal?: AbortSignal,
) {
  const timeout = AbortSignal.timeout(METADATA_TIMEOUT_MS)
  const response = await fetch('/api/documents/uploads', {
    method: 'POST',
    headers: {
      Accept: 'application/json',
      'Content-Type': 'application/json',
      'Idempotency-Key': idempotencyKey,
      ...workspaceHeaders(auth),
    },
    body: JSON.stringify(metadata),
    cache: 'no-store',
    credentials: 'same-origin',
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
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

export async function sendFile(file: File, upload: PendingUpload['upload'], signal?: AbortSignal) {
  const timeout = AbortSignal.timeout(UPLOAD_TIMEOUT_MS)
  try {
    await fetch(upload.url, {
      method: upload.method,
      headers: upload.headers,
      body: file,
      credentials: 'omit',
      redirect: 'error',
      referrerPolicy: 'no-referrer',
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    })
  } catch {
    // A transport failure can hide a successful write. Confirmation resolves the outcome.
  }
}
