import { useCallback, useEffect, useRef, useState } from 'react'

import { DocumentAnswers } from './DocumentAnswers'
import { DocumentApprovals } from './DocumentApprovals'
import { DocumentExtractions } from './DocumentExtractions'
import { DocumentSearch } from './DocumentSearch'
import { DocumentUpload } from './DocumentUpload'
import { endSession, IdentityApiError, readSession, selectWorkspace, type SessionView } from './identityClient'
import { clearActorIntents } from './uploadClient'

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
    <div className="grid items-start gap-6 lg:grid-cols-[230px_minmax(0,1fr)]">
      <aside className="grid gap-3 lg:sticky lg:top-6">
        <section aria-labelledby="workspace-title" className="app-panel">
          <h2 id="workspace-title" className="text-xl font-semibold">Workspace</h2>
          {check === 'checking' && <p className="mt-3 text-sm app-muted" role="status">Checking sign-in…</p>}
          {check === 'unavailable' && (
            <div className="mt-3 flex flex-wrap items-center gap-3">
              <p className="text-sm app-muted" role="status">Workspace access could not be confirmed.</p>
              <button type="button" onClick={() => void refresh()} className="app-button">Check again</button>
            </div>
          )}
          {session === null && checked && (
            <form action="/api/auth/login" method="post" className="mt-3">
              <button type="submit" className="app-button app-primary">Sign in</button>
            </form>
          )}
          {session && (
            <div className="mt-4 grid gap-3">
              {session.workspaces.length ? (
                <label className="flex flex-col gap-1 text-sm font-medium">
                  Active workspace
                  <select
                    className="app-field w-full"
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
              ) : <p className="text-sm app-muted">You have no active workspace memberships.</p>}
              <button
                type="button"
                className="app-button w-fit"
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
            <p className="mt-3 text-sm app-muted">Workspace admins can upload documents.</p>
          )}
          {message && <p className="mt-3 text-sm app-muted" role="status">{message}</p>}
        </section>
        {checked && !updating && workspace?.role === 'admin' && (
          <nav aria-label="Workspace tools" className="grid grid-cols-2 gap-1 text-sm lg:grid-cols-1">
            <a className="app-nav-link" href="#answers">Ask documents</a>
            <a className="app-nav-link" href="#search">Search documents</a>
            <a className="app-nav-link" href="#documents">Manage PDFs</a>
            <a className="app-nav-link" href="#approvals">Approvals</a>
          </nav>
        )}
      </aside>
      <div className="grid min-w-0 gap-5">
        <header className="pb-1">
          <h1 className="text-3xl font-semibold tracking-tight sm:text-4xl">Document workspace</h1>
          <p className="app-muted mt-2 text-sm">Ask questions and open the original PDF behind each citation.</p>
        </header>
        {checked && !updating && session && scope && workspace?.role === 'admin' && (
          <>
            <DocumentAnswers key={`answers/${sessionKey}/${workspace.id}`} auth={session} onAccessFailure={onAccessFailure} />
            <DocumentSearch key={`${sessionKey}/${workspace.id}`} auth={session} onAccessFailure={onAccessFailure} />
            <div id="documents" className="grid items-start gap-5 xl:grid-cols-2">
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
            </div>
            <DocumentApprovals key={`approvals/${sessionKey}/${workspace.id}`}
              auth={session} scope={scope} onAccessFailure={onAccessFailure} />
          </>
        )}
        {checked && session === null && (
          <p className="app-panel app-muted text-sm">Sign in to search and manage your workspace PDFs.</p>
        )}
      </div>
    </div>
  )
}
