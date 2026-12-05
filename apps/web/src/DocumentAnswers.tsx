import { useCallback, useEffect, useRef, useState } from 'react'

import { DocumentAnswerHistory } from './DocumentAnswerHistory'
import { PdfSourceViewer, type Citation, type CitationIssue } from './PdfSourceViewer'
import { workspaceHeaders, type UploadAuthorization } from './uploadClient'

type Answer = {
  id: string
  question: string
  status: 'answered' | 'insufficient_evidence' | 'stale'
  passages: { text: string; citation: Citation }[]
  feedback: 'helpful' | 'unhelpful' | null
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
  const [historyRevision, setHistoryRevision] = useState(0)
  const [rating, setRating] = useState(false)
  const [opened, setOpened] = useState<{ citation: Citation; trigger: HTMLButtonElement }>()
  const pending = useRef<{ controller: AbortController; asking: boolean } | null>(null)
  const edited = useRef(false)
  const viewedHistory = useRef<string | undefined>(undefined)
  const pendingFeedback = useRef<AbortController | null>(null)
  const question = draft.trim()
  const tooLong = Array.from(question).length > questionLimit
  const { csrf_token, context_version } = auth

  const closeSource = useCallback(() => setOpened(undefined), [])
  const accessFailed = useCallback(() => {
    pending.current?.controller.abort()
    pending.current = null
    pendingFeedback.current?.abort()
    setRating(false)
    edited.current = false
    viewedHistory.current = undefined
    setActivity(null)
    setAnswer(null)
    setDraft('')
    setMessage('')
    closeSource()
    onAccessFailure()
  }, [closeSource, onAccessFailure])

  const load = useCallback(async (submitted?: string, savedId?: string, restoreDraft = false) => {
    const asking = submitted !== undefined
    if (pending.current?.asking) return
    pending.current?.controller.abort()
    const controller = new AbortController()
    pending.current = { controller, asking }
    setActivity(asking ? 'asking' : 'restoring')
    setMessage('')
    try {
      const endpoint = asking ? '/api/documents/answers' : savedId
        ? `/api/documents/answers/history/${encodeURIComponent(savedId)}`
        : '/api/documents/answers/latest'
      const response = await fetch(endpoint, {
        method: asking ? 'POST' : 'GET',
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
        headers: asking
          ? { ...workspaceHeaders({ csrf_token, context_version }), 'Content-Type': 'application/json' }
          : { 'X-Workspace-Context': context_version },
        body: asking ? JSON.stringify({ question: submitted }) : undefined,
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(asking ? 15_000 : 5_000)]),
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
      viewedHistory.current = savedId
      setAnswer(result)
      if (result?.status !== 'answered' || restoreDraft) closeSource()
      if (!asking && (restoreDraft || !edited.current)) setDraft(result?.question ?? '')
      if (asking) setHistoryRevision(revision => revision + 1)
    } catch {
      if (controller.signal.aborted) return
      if (!asking && !restoreDraft) {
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
    const refresh = () => void load(undefined, viewedHistory.current)
    const restore = (event: PageTransitionEvent) => {
      if (event.persisted) refresh()
    }
    refresh()
    window.addEventListener('focus', refresh)
    window.addEventListener('pageshow', restore)
    return () => {
      pending.current?.controller.abort()
      pendingFeedback.current?.abort()
      pending.current = null
      window.removeEventListener('focus', refresh)
      window.removeEventListener('pageshow', restore)
    }
  }, [load])

  async function sendFeedback(id: string, feedback: 'helpful' | 'unhelpful') {
    if (pendingFeedback.current) return
    const controller = new AbortController()
    pendingFeedback.current = controller
    setRating(true)
    setMessage('')
    try {
      const response = await fetch(`/api/documents/answers/history/${encodeURIComponent(id)}/feedback`, {
        method: 'POST',
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
        headers: { ...workspaceHeaders(auth), 'Content-Type': 'application/json' },
        body: JSON.stringify({ feedback }),
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(5_000)]),
      })
      if (controller.signal.aborted) return
      if ([401, 403, 409].includes(response.status)) {
        accessFailed()
        return
      }
      if (!response.ok) throw new Error('Feedback unavailable')
      setAnswer(current => current?.id === id ? { ...current, feedback } : current)
    } catch {
      if (!controller.signal.aborted) setMessage('Could not save feedback. Try again.')
    } finally {
      pendingFeedback.current = null
      if (!controller.signal.aborted) setRating(false)
    }
  }

  const citationUnavailable = useCallback((_citation: Citation, issue: CitationIssue) => {
    closeSource()
    if (issue === 'stale') {
      setAnswer(null)
      void load(undefined, viewedHistory.current)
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
          {viewedHistory.current && (
            <button type="button" className={button} disabled={activity !== null}
              onClick={() => void load(undefined, undefined, true)}>Back to latest answer</button>
          )}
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
          {answer.status !== 'stale' && (
            <div aria-label="Answer feedback" className="mt-3 flex gap-2">
              <button type="button" className={button} aria-pressed={answer.feedback === 'helpful'}
                disabled={rating} onClick={() => void sendFeedback(answer.id, 'helpful')}>Helpful</button>
              <button type="button" className={button} aria-pressed={answer.feedback === 'unhelpful'}
                disabled={rating} onClick={() => void sendFeedback(answer.id, 'unhelpful')}>Not helpful</button>
            </div>
          )}
        </div>
      )}
      <DocumentAnswerHistory contextVersion={context_version} revision={historyRevision}
        onOpen={id => void load(undefined, id, true)} onAccessFailure={accessFailed} />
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
