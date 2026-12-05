import { useCallback, useEffect, useRef, useState } from 'react'

import { documentExtractions } from './statusApi'
import { workspaceHeaders, type UploadAuthorization, type UploadScope } from './uploadClient'

type Action = 'delete_document' | 'modify_policy'
type ApprovalStatus = 'pending' | 'approved' | 'rejected'
type Approval = {
  id: string
  document_id: string
  action: Action
  reason: string
  status: ApprovalStatus
}
const actions = { delete_document: 'Delete document', modify_policy: 'Modify policy' }
const endpoint = '/api/documents/approvals'
const control = 'rounded border border-slate-300 px-2 py-1 disabled:opacity-50'

export function DocumentApprovals({ auth, scope, onAccessFailure }: {
  auth: UploadAuthorization
  scope: UploadScope
  onAccessFailure: () => void
}) {
  const [expanded, setExpanded] = useState(false)
  const [status, setStatus] = useState<ApprovalStatus>('pending')
  const [items, setItems] = useState<Approval[] | null>(null)
  const [cursor, setCursor] = useState<string>()
  const [documentId, setDocumentId] = useState('')
  const [action, setAction] = useState<Action>('delete_document')
  const [reason, setReason] = useState('')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const pending = useRef<AbortController | null>(null)
  const lastRequest = useRef<{ key: string; id: string } | null>(null)
  const { csrf_token, context_version } = auth
  const docs = documentExtractions.useQuery({ ...scope, contextVersion: context_version, cursor }, { skip: !expanded })

  const send = useCallback(async (url: string, body?: object) => {
    pending.current?.abort()
    const controller = new AbortController()
    pending.current = controller
    setBusy(true)
    setMessage('')
    try {
      const response = await fetch(url, {
        method: body ? 'POST' : 'GET',
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
        headers: body
          ? { ...workspaceHeaders({ csrf_token, context_version }), 'Content-Type': 'application/json' }
          : { 'X-Workspace-Context': context_version },
        body: body ? JSON.stringify(body) : undefined,
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(5_000)]),
      })
      const data = await response.json()
      if (controller.signal.aborted) return
      if ([401, 403].includes(response.status) || data.code === 'workspace_context_changed') {
        setItems(null)
        onAccessFailure()
      } else if (response.ok) {
        return data
      } else {
        setMessage(data.code === 'approval_changed' ? 'The request changed. Refresh the queue.' : 'Request could not be completed.')
      }
    } catch {
      if (!controller.signal.aborted) setMessage('Approvals are unavailable. Try again.')
    } finally {
      if (pending.current === controller) {
        pending.current = null
        setBusy(false)
      }
    }
  }, [csrf_token, context_version, onAccessFailure])

  const refresh = useCallback(async () => {
    const data: Approval[] | undefined = await send(`${endpoint}?status=${status}`)
    if (data) setItems(data)
  }, [send, status])

  useEffect(() => {
    if (expanded) void refresh()
    return () => pending.current?.abort()
  }, [expanded, refresh])

  async function submit() {
    const fields = { document_id: documentId, action, reason: reason.trim() }
    const key = JSON.stringify(fields)
    if (lastRequest.current?.key !== key) lastRequest.current = { key, id: crypto.randomUUID() }
    const request: Approval | undefined = await send(endpoint, { ...fields, id: lastRequest.current.id })
    if (request) {
      lastRequest.current = null
      setReason('')
      setStatus('pending')
      if (status === 'pending') await refresh()
      setMessage('Request submitted for review.')
    }
  }

  async function decide(id: string, decision: 'approved' | 'rejected') {
    const approval: Approval | undefined = await send(`${endpoint}/${encodeURIComponent(id)}/decision`, { decision })
    if (approval) {
      await refresh()
      setMessage('Decision recorded.')
    }
  }

  return (
    <section aria-labelledby="approvals-title" className="mt-8 rounded-xl border border-slate-200 bg-white p-5 shadow-xs sm:p-6">
      <h2 id="approvals-title" className="text-xl font-semibold">Approvals</h2>
      <details className="mt-3" onToggle={event => setExpanded(event.currentTarget.open)}>
        <summary className="w-fit cursor-pointer text-sm font-medium">Review document changes</summary>
        <p className="mt-2 text-sm text-slate-600">Approval records a decision. Apply document changes separately.</p>
        <form className="mt-3 grid max-w-md gap-2 text-sm" onSubmit={event => {
          event.preventDefault()
          if (!busy && documentId && reason.trim()) void submit()
        }}>
          <label className="grid gap-1">Document
            <select className={control} value={documentId} onChange={event => setDocumentId(event.target.value)}>
              <option value="">Choose a verified PDF</option>
              {docs.currentData?.items.map(doc => (
                <option key={doc.document_id} value={doc.document_id}>{doc.filename}</option>
              ))}
            </select>
          </label>
          {docs.currentData?.next_cursor && (
            <button type="button" className="w-fit underline" onClick={() => {
              setDocumentId('')
              setCursor(docs.currentData?.next_cursor ?? undefined)
            }}>Find older PDFs</button>
          )}
          {cursor && <button type="button" className="w-fit underline" onClick={() => {
            setDocumentId('')
            setCursor(undefined)
          }}>Show newest PDFs</button>}
          <label className="grid gap-1">Requested action
            <select className={control} value={action} onChange={event => setAction(event.target.value as Action)}>
              {Object.entries(actions).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
          </label>
          <label className="grid gap-1">Reason
            <textarea className={control} value={reason} maxLength={500} rows={2}
              onChange={event => setReason(event.target.value)} />
          </label>
          <button className={`${control} w-fit`} disabled={busy || !documentId || !reason.trim()}>Request approval</button>
        </form>
        <div className="mt-4 flex items-end gap-2 text-sm">
          <label className="grid gap-1">Queue status
            <select className={control} value={status} disabled={busy} onChange={event => {
              setItems(null)
              setStatus(event.target.value as ApprovalStatus)
            }}>
              <option value="pending">Pending</option>
              <option value="approved">Approved</option>
              <option value="rejected">Rejected</option>
            </select>
          </label>
          <button type="button" className={control} disabled={busy} onClick={() => void refresh()}>Refresh queue</button>
        </div>
        {message && <p className="mt-2 text-sm" role="status">{message}</p>}
        {items?.length === 0 && <p className="mt-2 text-sm">No {status} requests.</p>}
        <ul className="mt-2 divide-y divide-slate-200">
          {items?.map(item => (
            <li key={item.id} className="space-y-1 py-2 text-sm">
              <p className="font-medium">{actions[item.action]} · {
                docs.currentData?.items.find(doc => doc.document_id === item.document_id)?.filename ?? item.document_id
              }</p>
              <p className="whitespace-pre-line wrap-anywhere">{item.reason}</p>
              {item.status === 'pending' && <div className="flex gap-2">
                <button type="button" className={control} disabled={busy} onClick={() => void decide(item.id, 'approved')}>Approve</button>
                <button type="button" className={control} disabled={busy} onClick={() => void decide(item.id, 'rejected')}>Reject</button>
              </div>}
            </li>
          ))}
        </ul>
      </details>
    </section>
  )
}
