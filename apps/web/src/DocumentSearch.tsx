import { useCallback, useEffect, useRef, useState } from 'react'

import { PdfSourceViewer, type Citation, type CitationIssue } from './PdfSourceViewer'
import { workspaceHeaders, type UploadAuthorization } from './uploadClient'

type SearchPage = {
  items: (Citation & { snippet: string })[]
  next_page: number | null
  limit_reached: boolean
}

type SearchMode = 'keyword' | 'semantic'
type SearchView = { query: string; page: number; mode: SearchMode } & (
  { status: 'loading' } | { status: 'ready'; result: SearchPage } | { status: 'error'; message: string }
)

const queryLimit = 200
const button =
  'rounded-lg border border-slate-300 px-3 py-2 text-sm font-medium text-slate-800 hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-900 disabled:opacity-50'

export function DocumentSearch({ auth, onAccessFailure }: {
  auth: UploadAuthorization
  onAccessFailure: () => void
}) {
  const [draft, setDraft] = useState('')
  const [view, setView] = useState<SearchView>()
  const [opened, setOpened] = useState<{ hit: Citation; trigger: HTMLButtonElement }>()
  const [sourceIssue, setSourceIssue] = useState<{ hit: Citation; reason: CitationIssue }>()
  const pending = useRef<AbortController | null>(null)
  const query = draft.trim()
  const tooLong = Array.from(query).length > queryLimit
  const nextPage = view?.status === 'ready' ? view.result.next_page : null

  useEffect(() => () => pending.current?.abort(), [])

  const closeSource = useCallback(() => setOpened(undefined), [])
  const sourceAccessFailed = useCallback(() => {
    closeSource()
    setView(undefined)
    onAccessFailure()
  }, [closeSource, onAccessFailure])
  const citationUnavailable = useCallback((hit: Citation, reason: CitationIssue) => {
    setSourceIssue({ hit, reason })
    closeSource()
  }, [closeSource])

  async function search(query: string, page: number, mode: SearchMode = 'keyword') {
    pending.current?.abort()
    const controller = new AbortController()
    pending.current = controller
    setSourceIssue(undefined)
    const position = { query, page, mode }
    setView({ ...position, status: 'loading' })

    try {
      const response = await fetch(mode === 'semantic' ? '/api/documents/search/semantic' : '/api/documents/search', {
        method: 'POST',
        credentials: 'same-origin',
        cache: 'no-store',
        headers: { ...workspaceHeaders(auth), 'Content-Type': 'application/json' },
        body: JSON.stringify({ query, page }),
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(mode === 'semantic' ? 9_000 : 5_000)]),
      })
      if (controller.signal.aborted) return
      if ([401, 403, 409].includes(response.status)) {
        setView(undefined)
        onAccessFailure()
        return
      }
      if (response.status === 413 || response.status === 422) {
        setView({ ...position, status: 'error', message: 'Enter a search term up to 200 characters.' })
        return
      }
      if (response.status === 503 && mode === 'semantic') {
        setView({ ...position, status: 'error', message: 'Search by meaning is unavailable. Try keyword search.' })
        return
      }
      if (!response.ok) throw new Error('Document search failed')
      const result: SearchPage = await response.json()
      if (!controller.signal.aborted) setView({ ...position, status: 'ready', result })
    } catch {
      if (controller.signal.aborted) return
      setView({ ...position, status: 'error', message: 'Search is temporarily unavailable. Try again.' })
    } finally {
      if (pending.current === controller) pending.current = null
    }
  }

  return (
    <section aria-labelledby="search-title" className="mt-8 rounded-xl border border-slate-200 bg-white p-5 shadow-xs sm:p-6">
      <h2 id="search-title" className="text-xl font-semibold">Search documents</h2>
      <form className="mt-3" onSubmit={(event) => {
        event.preventDefault()
        if (query && !tooLong) void search(query, 1)
      }}>
        <label htmlFor="document-query" className="text-sm font-medium">Search PDF text</label>
        <div className="mt-1 flex flex-wrap items-center gap-2">
          <input
            id="document-query"
            type="search"
            autoComplete="off"
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            aria-invalid={tooLong || undefined}
            aria-describedby={tooLong ? 'document-query-limit' : undefined}
            className="min-w-36 grow rounded-lg border border-slate-300 px-3 py-2 text-sm"
          />
          <button type="submit" className={button} disabled={!query || tooLong}>Search</button>
          <button type="button" className={button} disabled={!query || tooLong}
            onClick={() => void search(query, 1, 'semantic')}>Search by meaning</button>
        </div>
        {tooLong && <p id="document-query-limit" className="mt-2 text-sm text-slate-700">Use 200 characters or fewer.</p>}
      </form>
      <div aria-live="polite" aria-atomic="true">
        {view?.status === 'loading' && <p className="mt-3 text-sm text-slate-600">Searching documents…</p>}
        {view?.status === 'error' && <p className="mt-3 text-sm text-slate-700">{view.message}</p>}
        {view?.status === 'ready' && (
          <p className="mt-3 text-sm text-slate-600">
            {view.result.items.length
              ? `${view.result.items.length} matching ${view.result.items.length === 1 ? 'page' : 'pages'}`
              : 'No matching pages.'}
          </p>
        )}
      </div>
      {view?.status === 'ready' && (
        <>
          {view.result.items.length > 0 && (
            <ul aria-label="Matching PDF pages" className="mt-2 divide-y divide-slate-200">
              {view.result.items.map((hit) => (
                <li key={`${hit.document_id}/${hit.page_number}`} className="py-3">
                  <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
                    <p className="font-medium wrap-anywhere text-slate-900">{hit.filename}</p>
                    <p className="text-sm text-slate-600">Page {hit.page_number}</p>
                  </div>
                  <p className="mt-1 text-sm wrap-anywhere text-slate-700">{hit.snippet}</p>
                  <button type="button" className={`${button} mt-2`} onClick={(event) => {
                    setSourceIssue(undefined)
                    setOpened({ hit, trigger: event.currentTarget })
                  }}>
                    Open page {hit.page_number}
                  </button>
                  {sourceIssue?.hit === hit && (
                    <div className="mt-2 flex flex-wrap items-center gap-2 text-sm text-slate-700">
                      <p role="status">
                        {sourceIssue.reason === 'stale'
                          ? 'This search result is out of date.'
                          : 'The original PDF or cited page is unavailable.'}
                      </p>
                      {sourceIssue.reason === 'stale' && (
                        <button type="button" className={button} onClick={() => void search(view.query, view.page, view.mode)}>
                          Search again
                        </button>
                      )}
                    </div>
                  )}
                </li>
              ))}
            </ul>
          )}
          {view.result.limit_reached && <p className="mt-2 text-sm text-slate-600">Refine your search to see more matches.</p>}
          {(view.page > 1 || nextPage !== null) && (
            <nav aria-label="Search result pages" className="mt-3 flex flex-wrap gap-2">
              {view.page > 1 && (
                <button type="button" className={button} onClick={() => void search(view.query, view.page - 1)}>
                  Previous
                </button>
              )}
              {nextPage !== null && (
                <button type="button" className={button} onClick={() => void search(view.query, nextPage)}>
                  Next
                </button>
              )}
            </nav>
          )}
        </>
      )}
      {opened && (
        <PdfSourceViewer
          hit={opened.hit}
          trigger={opened.trigger}
          contextVersion={auth.context_version}
          onClose={closeSource}
          onAccessFailure={sourceAccessFailed}
          onCitationIssue={citationUnavailable}
        />
      )}
    </section>
  )
}
