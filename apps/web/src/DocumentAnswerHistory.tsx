import { useEffect, useRef, useState } from 'react'

type HistoryItem = { id: string; question: string; updated_at: string }
type HistoryPage = { items: HistoryItem[]; next_cursor: string | null }

export function DocumentAnswerHistory({ contextVersion, revision, onOpen, onAccessFailure }: {
  contextVersion: string
  revision: number
  onOpen: (id: string) => void
  onAccessFailure: () => void
}) {
  const [expanded, setExpanded] = useState(false)
  const [page, setPage] = useState<HistoryPage>()
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(false)
  const [loadedRevision, setLoadedRevision] = useState(revision)
  const pending = useRef<AbortController | null>(null)

  useEffect(() => () => pending.current?.abort(), [])

  async function load(before?: string) {
    pending.current?.abort()
    const controller = new AbortController()
    pending.current = controller
    setLoading(true)
    setError(false)
    try {
      const query = before ? `?before=${encodeURIComponent(before)}` : ''
      const response = await fetch(`/api/documents/answers/history${query}`, {
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
        headers: { 'X-Workspace-Context': contextVersion },
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(5_000)]),
      })
      if (controller.signal.aborted) return
      if ([401, 403, 409].includes(response.status)) {
        onAccessFailure()
        return
      }
      if (!response.ok) throw new Error('History unavailable')
      const result: HistoryPage = await response.json()
      if (controller.signal.aborted) return
      setPage(current => before && current
        ? { items: [...current.items, ...result.items], next_cursor: result.next_cursor }
        : result)
      if (!before) setLoadedRevision(revision)
    } catch {
      if (!controller.signal.aborted) setError(true)
    } finally {
      if (pending.current === controller) {
        pending.current = null
        setLoading(false)
      }
    }
  }

  const needsRefresh = loadedRevision !== revision

  return (
    <details className="mt-4 border-t app-divider pt-3" onToggle={event => {
      setExpanded(event.currentTarget.open)
      if (event.currentTarget.open) void load()
    }}>
      <summary className="w-fit cursor-pointer text-sm font-medium">Answer history</summary>
      {expanded && (
        <div className="mt-3 text-sm">
          {loading && <p role="status">Loading answer history…</p>}
          {error && <p role="status">Could not load answer history.</p>}
          {(error || needsRefresh) && (
            <button type="button" className="app-link mt-2 hover:underline" disabled={loading}
              onClick={() => void load()}>Refresh history</button>
          )}
          {page?.items.length === 0 && <p>No saved answers yet.</p>}
          {!!page?.items.length && (
            <ul aria-label="Saved questions" className="mt-2 space-y-2">
              {page.items.map(item => (
                <li key={item.id} className="flex flex-wrap items-baseline gap-x-2">
                  <button type="button" className="app-link text-start wrap-anywhere hover:underline" onClick={() => onOpen(item.id)}>
                    {item.question}
                  </button>
                  <time className="text-xs app-muted" dateTime={item.updated_at}>
                    {new Date(item.updated_at).toLocaleString()}
                  </time>
                </li>
              ))}
            </ul>
          )}
          {page?.next_cursor && !needsRefresh && (
            <button type="button" className="app-link mt-3 hover:underline" disabled={loading} onClick={() => {
              if (page.next_cursor) void load(page.next_cursor)
            }}>Load older answers</button>
          )}
        </div>
      )}
    </details>
  )
}
