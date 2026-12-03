import assert from 'node:assert/strict'
import { createHash, randomUUID } from 'node:crypto'
import test from 'node:test'

import {
  clearActorIntents,
  initiateUpload,
  readIntent,
  saveIntent,
  sendFile,
  UploadApiError,
  uploadErrorCode,
  uploadMetadata,
} from '../src/uploadClient.ts'

const pdf = new File(['%PDF-1.7\nsynthetic'], 'employee_handbook.pdf', { type: 'application/pdf' })
const auth = { csrf_token: 'test-csrf-token', context_version: randomUUID() }

test('hashes the original bytes and enforces the PDF selection and size limits', async () => {
  const sha256 = createHash('sha256').update(new Uint8Array(await pdf.arrayBuffer())).digest('base64')
  assert.deepEqual(await uploadMetadata(pdf), { filename: pdf.name, size_bytes: pdf.size, sha256 })
  await assert.rejects(uploadMetadata(new File(['%PDF-'], 'notes.txt')), /invalid_file_type/)
  await assert.rejects(uploadMetadata(new File([], 'empty.pdf')), /invalid_file_size/)
  await assert.rejects(
    uploadMetadata(new File([new Uint8Array(10 * 1024 * 1024 + 1)], 'oversized.pdf')),
    /invalid_file_size/,
  )
})

test('initiation sends the retry key and exposes an expired intent for confirmation', async (t) => {
  const documentId = randomUUID()
  const idempotencyKey = randomUUID()
  const metadata = await uploadMetadata(pdf)
  const fetch = t.mock.method(globalThis, 'fetch', async () => {
    return Response.json({ code: 'upload_window_expired', document_id: documentId }, { status: 410 })
  })
  await assert.rejects(initiateUpload(metadata, idempotencyKey, auth), (error: unknown) => {
    assert.ok(error instanceof UploadApiError)
    assert.equal(uploadErrorCode(error), 'upload_window_expired')
    assert.equal(error.documentId, documentId)
    return true
  })
  const [url, options] = fetch.mock.calls[0].arguments as unknown as [string, RequestInit]
  assert.equal(url, '/api/documents/uploads')
  assert.equal(options.method, 'POST')
  assert.equal(new Headers(options.headers).get('Idempotency-Key'), idempotencyKey)
  assert.equal(new Headers(options.headers).get('X-CSRF-Token'), auth.csrf_token)
  assert.equal(new Headers(options.headers).get('X-Workspace-Context'), auth.context_version)
  assert.equal(options.credentials, 'same-origin')
  assert.deepEqual(JSON.parse(options.body as string), metadata)
})

test('sends the File with the signed browser headers and tolerates a lost PUT response', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => {
    throw new TypeError('Connection lost after sending bytes')
  })
  const { sha256 } = await uploadMetadata(pdf)
  const upload = {
    url: 'https://storage.invalid/signed',
    method: 'PUT' as const,
    expires_at: '2026-12-02T20:05:00Z',
    headers: { 'Content-Type': 'application/pdf', 'If-None-Match': '*', 'x-amz-checksum-sha256': sha256 },
  }
  await sendFile(pdf, upload)
  const [url, options] = fetch.mock.calls[0].arguments as unknown as [string, RequestInit]
  assert.equal(url, upload.url)
  assert.equal(options.method, 'PUT')
  assert.equal(options.body, pdf)
  assert.equal(options.credentials, 'omit')
  assert.equal(options.redirect, 'error')
  assert.equal(options.referrerPolicy, 'no-referrer')
  assert.deepEqual(options.headers, upload.headers)
  assert.equal(new Headers(options.headers).has('Content-Length'), false)
})

test('tab recovery keeps only the document and retry key for each actor and workspace', () => {
  const values = new Map<string, string>([['enterprise-ai.active-upload', '{}']])
  const storage = {
    get length() { return values.size },
    key: (index: number) => [...values.keys()][index] ?? null,
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, next: string) => { values.set(key, next) },
    removeItem: (key: string) => { values.delete(key) },
  } as Storage
  const scope = { actorId: randomUUID(), workspaceId: randomUUID() }
  const otherWorkspace = { ...scope, workspaceId: randomUUID() }
  const otherActor = { ...scope, actorId: randomUUID() }
  assert.equal(readIntent(scope, storage), null)
  const intent = { idempotencyKey: randomUUID(), documentId: randomUUID() }
  const extra = { ...intent, url: 'https://storage.invalid/signed' }
  saveIntent(scope, extra, storage)
  assert.deepEqual(readIntent(scope, storage), intent)
  assert.equal(readIntent(otherWorkspace, storage), null)
  assert.equal(readIntent(otherActor, storage), null)
  assert.equal([...values.values()].some((value) => value.includes(extra.url)), false)
  saveIntent(otherWorkspace, intent, storage)
  saveIntent(otherActor, intent, storage)
  clearActorIntents(scope.actorId, storage)
  assert.equal(readIntent(scope, storage), null)
  assert.equal(readIntent(otherWorkspace, storage), null)
  assert.deepEqual(readIntent(otherActor, storage), intent)
  saveIntent(otherActor, null, storage)
  assert.equal(values.size, 0)
})
