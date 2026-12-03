import { workspaceHeaders, type UploadAuthorization } from './uploadClient'

export type Workspace = { id: string; name: string; role: 'admin' | 'member' }

export type SessionView = UploadAuthorization & {
  actor_id: string
  active_workspace: Workspace | null
  workspaces: Workspace[]
  expires_at: string
}

export class IdentityApiError extends Error {
  constructor(readonly status: number) {
    super('Workspace session request failed')
  }
}

async function requestIdentity(
  path: string, signal: AbortSignal, init: RequestInit = {},
) {
  return fetch('/api/auth/' + path, {
    credentials: 'same-origin',
    cache: 'no-store',
    ...init,
    signal: AbortSignal.any([signal, AbortSignal.timeout(8_000)]),
  })
}

export async function readSession(signal: AbortSignal): Promise<SessionView | null> {
  const response = await requestIdentity('session', signal)
  if (response.status === 401) return null
  if (!response.ok) throw new IdentityApiError(response.status)
  return response.json()
}

export async function selectWorkspace(
  session: SessionView, workspaceId: string, signal: AbortSignal,
): Promise<SessionView> {
  const response = await requestIdentity('workspace', signal, {
    method: 'POST',
    headers: { ...workspaceHeaders(session), 'Content-Type': 'application/json' },
    body: JSON.stringify({ workspace_id: workspaceId }),
  })
  if (!response.ok) throw new IdentityApiError(response.status)
  return response.json()
}

export async function endSession(session: SessionView, signal: AbortSignal) {
  const response = await requestIdentity('logout', signal, {
    method: 'POST',
    headers: { 'X-CSRF-Token': session.csrf_token },
  })
  if (!response.ok) throw new IdentityApiError(response.status)
}
