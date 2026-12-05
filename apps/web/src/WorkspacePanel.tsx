import { useCallback, useEffect, useRef, useState } from 'react'

import { DocumentAnswers } from './DocumentAnswers'
import { DocumentApprovals } from './DocumentApprovals'
import { DocumentExtractions } from './DocumentExtractions'
import { DocumentSearch } from './DocumentSearch'
import { DocumentUpload } from './DocumentUpload'
import { endSession, IdentityApiError, readSession, selectWorkspace, type SessionView } from './identityClient'
import { clearActorIntents } from './uploadClient'

const button =
  'rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-800 hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-900 disabled:opacity-50'
const panel =
  'mt-8 rounded-xl border border-slate-200 bg-white p-5 shadow-xs sm:p-6'

function loginMessage() {
  const result = new URL(window.location.href).searchParams.get('signin')
  if (result === 'access_unavailable') return 'This account has no access to Enterprise AI.'
  if (result === 'sign_in_unavailable') return 'Sign-in is temporarily unavailable. Try again.'
  if (result === 'sign_in_failed') return 'Sign-in did not complete. Try again.'
  return ''
}

export function WorkspacePanel() {
  const [session, setSession] = useState<SessionView | null>()
  const [message, setMessage] = useState(loginMessage)
  const [check, setCheck] = useState<'checking' | 'available' | 'unavailable'>('checking')
  const [updating, setUpdating] = useState(false)
  const [lastVerified, setLastVerified] = useState('')
  const request = useRef<AbortController | null>(null)
  const changing = useRef(false)

  const refresh = useCallback(async () => {
    if (changing.current) return
    request.current?.abort()
    const controller = new AbortController()
    request.current = controller
    try {
      const current = await readSession(controller.signal)
      if (controller.signal.aborted) return
      setSession(current)
      setCheck('available')
    } catch {
      if (controller.signal.aborted) return
      setCheck('unavailable')
    }
  }, [])

  const onAccessFailure = useCallback(() => void refresh(), [refresh])

  useEffect(() => {
    void refresh()
    const onFocus = () => void refresh()
    window.addEventListener('focus', onFocus)
    const url = new URL(window.location.href)
    if (url.searchParams.has('signin')) {
      url.searchParams.delete('signin')
      window.history.replaceState(null, '', url)
    }
    return () => {
      request.current?.abort()
      window.removeEventListener('focus', onFocus)
    }
  }, [refresh])

  const expiresAt = session?.expires_at
  useEffect(() => {
    if (!expiresAt) return
    const timer = window.setTimeout(() => void refresh(), Math.max(0, Date.parse(expiresAt) - Date.now()))
    return () => window.clearTimeout(timer)
  }, [expiresAt, refresh])

  async function change(action: (signal: AbortSignal) => Promise<SessionView | null>, failure: string) {
    if (changing.current) return
    changing.current = true
    setUpdating(true)
    setMessage('')
    request.current?.abort()
    const controller = new AbortController()
    request.current = controller
    let recheck = false
    try {
      const next = await action(controller.signal)
      if (!controller.signal.aborted) {
        setSession(next)
        setCheck('available')
      }
    } catch (error) {
      if (controller.signal.aborted) return
      recheck = error instanceof IdentityApiError && [401, 403, 404, 409].includes(error.status)
      if (recheck) setCheck('checking')
      setMessage(failure)
    } finally {
      changing.current = false
      if (!controller.signal.aborted) {
        setUpdating(false)
        if (recheck) void refresh()
      }
    }
  }

  const workspace = session?.active_workspace
  const checked = check === 'available'
  const scope = session && workspace ? { actorId: session.actor_id, workspaceId: workspace.id } : null
  const sessionKey = session ? `${session.actor_id}/${session.context_version}` : ''

  return (
    <>
      <section aria-labelledby="workspace-title" className={panel}>
        <h2 id="workspace-title" className="text-xl font-semibold">Workspace</h2>
        {check === 'checking' && <p className="mt-3 text-sm text-slate-600" role="status">Checking sign-in…</p>}
        {check === 'unavailable' && (
          <div className="mt-3 flex flex-wrap items-center gap-3">
            <p className="text-sm text-slate-600" role="status">Workspace access could not be confirmed.</p>
            <button type="button" onClick={() => void refresh()} className={button}>Check again</button>
          </div>
        )}
        {session === null && checked && (
          <form action="/api/auth/login" method="post" className="mt-3">
            <button type="submit" className={button}>Sign in</button>
          </form>
        )}
        {session && (
          <div className="mt-3 flex flex-wrap items-end justify-between gap-4">
            {session.workspaces.length ? (
              <label className="flex flex-col gap-1 text-sm font-medium">
                Active workspace
                <select
                  className="min-w-52 rounded-lg border border-slate-300 bg-white px-3 py-2"
                  value={workspace?.id ?? ''}
                  disabled={updating || !checked}
                  onChange={(event) => {
                    const target = event.target.value
                    void change((signal) => selectWorkspace(session, target, signal), 'Could not change workspace.')
                  }}
                >
                  <option value="" disabled>Choose a workspace</option>
                  {session.workspaces.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.name} · {item.role === 'admin' ? 'Admin' : 'Member'}
                    </option>
                  ))}
                </select>
              </label>
            ) : <p className="text-sm text-slate-600">You have no active workspace memberships.</p>}
            <button
              type="button"
              className={button}
              disabled={updating}
              onClick={() => void change(async (signal) => {
                await endSession(session, signal)
                clearActorIntents(session.actor_id)
                return null
              }, 'Could not sign out. Try again.')}
            >
              Sign out
            </button>
          </div>
        )}
        {workspace?.role === 'member' && (
          <p className="mt-3 text-sm text-slate-600">Workspace admins can upload documents.</p>
        )}
        {message && <p className="mt-3 text-sm text-slate-700" role="status">{message}</p>}
      </section>
      {checked && !updating && session && scope && workspace?.role === 'admin' && (
        <>
          <DocumentUpload
            key={sessionKey}
            auth={session}
            scope={scope}
            onAccessFailure={onAccessFailure}
            onVerified={setLastVerified}
          />
          <DocumentExtractions
            key={`${sessionKey}/${lastVerified}`}
            scope={scope}
            auth={session}
            onAccessFailure={onAccessFailure}
          />
          <DocumentSearch key={`${sessionKey}/${workspace.id}`} auth={session} onAccessFailure={onAccessFailure} />
          <DocumentAnswers key={`answers/${sessionKey}/${workspace.id}`} auth={session} onAccessFailure={onAccessFailure} />
          <DocumentApprovals key={`approvals/${sessionKey}/${workspace.id}`}
            auth={session} scope={scope} onAccessFailure={onAccessFailure} />
        </>
      )}
    </>
  )
}
