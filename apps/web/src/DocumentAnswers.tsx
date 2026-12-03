import { useCallback, useEffect, useRef, useState } from 'react'

import { PdfSourceViewer, type Citation, type CitationIssue } from './PdfSourceViewer'
import { workspaceHeaders, type UploadAuthorization } from './uploadClient'

type Answer = {
  question: string
  status: 'answered' | 'insufficient_evidence' | 'stale'
  passages: { text: string; citation: Citation }[]
}

const questionLimit = 400
const button =
  'rounded-lg border border-slate-300 px-3 py-2 text-sm font-medium text-slate-800 hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-900 disabled:opacity-50'

export function DocumentAnswers({ auth, onAccessFailure }: {
  auth: UploadAuthorization
  onAccessFailure: () => void
}) {
  const [draft, setDraft] = useState('')
  const [answer, setAnswer] = useState<Answer | null>(null)
  const [activity, setActivity] = useState<'restoring' | 'asking' | null>('restoring')
  const [message, setMessage] = useState('')
  const [opened, setOpened] = useState<{ citation: Citation; trigger: HTMLButtonElement }>()
  const pending = useRef<{ controller: AbortController; asking: boolean } | null>(null)
  const edited = useRef(false)
  const question = draft.trim()
  const tooLong = Array.from(question).length > questionLimit
  const { csrf_token, context_version } = auth

  const closeSource = useCallback(() => setOpened(undefined), [])
  const accessFailed = useCallback(() => {
    pending.current?.controller.abort()
    pending.current = null
    edited.current = false
    setActivity(null)
    setAnswer(null)
    setDraft('')
    setMessage('')
    closeSource()
    onAccessFailure()
  }, [closeSource, onAccessFailure])

  const load = useCallback(async (submitted?: string) => {
    const asking = submitted !== undefined
    if (pending.current?.asking) return
    pending.current?.controller.abort()
    const controller = new AbortController()
    pending.current = { controller, asking }
    setActivity(asking ? 'asking' : 'restoring')
    setMessage('')
    try {
      const response = await fetch(asking ? '/api/documents/answers' : '/api/documents/answers/latest', {
        method: asking ? 'POST' : 'GET',
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
        headers: asking
          ? { ...workspaceHeaders({ csrf_token, context_version }), 'Content-Type': 'application/json' }
          : { 'X-Workspace-Context': context_version },
        body: asking ? JSON.stringify({ question: submitted }) : undefined,
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(5_000)]),
      })
      if (controller.signal.aborted) return
      if (response.status === 401 || response.status === 403) {
        accessFailed()
        return
      }
      if (response.status === 409) {
        const error = await response.json()
        if (controller.signal.aborted) return
        if (error.code === 'answer_evidence_changed') {
          setMessage('A source changed while answering. Ask again.')
        } else {
          accessFailed()
        }
        return
      }
      if (response.status === 413 || response.status === 422) {
        setMessage('Enter a question up to 400 characters.')
        return
      }
      if (!response.ok) throw new Error('Document answers unavailable')
      const { result }: { result: Answer | null } = await response.json()
      if (controller.signal.aborted) return
      setAnswer(result)
      if (result?.status !== 'answered') closeSource()
      if (!asking && !edited.current) setDraft(result?.question ?? '')
    } catch {
      if (controller.signal.aborted) return
      if (!asking) {
        setAnswer(null)
        closeSource()
      }
      setMessage(asking ? 'Could not answer the question. Try again.' : 'Could not load the saved answer.')
    } finally {
      if (pending.current?.controller === controller) {
        pending.current = null
        setActivity(null)
      }
    }
  }, [accessFailed, closeSource, context_version, csrf_token])

  useEffect(() => {
    const refresh = () => void load()
    const restore = (event: PageTransitionEvent) => {
      if (event.persisted) refresh()
    }
    refresh()
    window.addEventListener('focus', refresh)
    window.addEventListener('pageshow', restore)
    return () => {
      pending.current?.controller.abort()
      pending.current = null
      window.removeEventListener('focus', refresh)
      window.removeEventListener('pageshow', restore)
    }
  }, [load])

  const citationUnavailable = useCallback((_citation: Citation, issue: CitationIssue) => {
    closeSource()
    if (issue === 'stale') {
      setAnswer(null)
      void load()
    } else {
      setMessage('The original PDF page could not be found.')
    }
  }, [closeSource, load])

  return (
    <section aria-labelledby="answers-title" className="mt-8 rounded-xl border border-slate-200 bg-white p-5 shadow-xs sm:p-6">
      <h2 id="answers-title" className="text-xl font-semibold">Ask documents</h2>
      <form className="mt-3" onSubmit={(event) => {
        event.preventDefault()
        if (question && !tooLong && !activity) void load(question)
      }}>
        <label htmlFor="answer-question" className="text-sm font-medium">Question</label>
        <div className="mt-1 flex flex-wrap items-start gap-2">
          <textarea
            id="answer-question"
            rows={2}
            autoComplete="off"
            value={draft}
            onChange={(event) => {
              edited.current = true
              setDraft(event.target.value)
            }}
            aria-invalid={tooLong || undefined}
            aria-describedby={tooLong ? 'answer-question-limit' : undefined}
            className="min-w-40 grow rounded-lg border border-slate-300 px-3 py-2 text-sm"
          />
          <button type="submit" className={button} disabled={!question || tooLong || activity !== null}>Ask</button>
        </div>
        {tooLong && <p id="answer-question-limit" className="mt-2 text-sm text-slate-700">Use 400 characters or fewer.</p>}
      </form>
      <div role="status" className="text-sm text-slate-700">
        {activity === 'asking' && <p className="mt-3">Looking for an answer…</p>}
        {activity === 'restoring' && !answer && <p className="mt-3">Loading the saved answer…</p>}
        {message && <p className="mt-3">{message}</p>}
      </div>
      {answer && (
        <div aria-live="polite" className="mt-4 border-t border-slate-200 pt-4">
          {question !== answer.question && <p className="mb-2 text-sm font-medium">{answer.question}</p>}
          {answer.status === 'insufficient_evidence' && (
            <p>I couldn’t find enough evidence in this workspace’s documents to answer that question.</p>
          )}
          {answer.status === 'stale' && <p>A cited page changed. Ask the question again for current evidence.</p>}
          {answer.status === 'answered' && (
            <ul aria-label="Answer" className="space-y-3">
              {answer.passages.map(({ text, citation }) => (
                <li key={`${citation.document_id}/${citation.page_number}`}>
                  <blockquote className="whitespace-pre-line wrap-anywhere">{text}</blockquote>
                  <button
                    type="button"
                    disabled={activity === 'asking'}
                    className={`${button} mt-2 text-start wrap-anywhere`}
                    onClick={(event) => {
                      setMessage('')
                      setOpened({ citation, trigger: event.currentTarget })
                    }}
                  >
                    {citation.filename} · page {citation.page_number}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
      {opened && (
        <PdfSourceViewer
          hit={opened.citation}
          trigger={opened.trigger}
          contextVersion={context_version}
          returnLabel="Back to answer"
          onClose={closeSource}
          onAccessFailure={accessFailed}
          onCitationIssue={citationUnavailable}
        />
      )}
    </section>
  )
}
