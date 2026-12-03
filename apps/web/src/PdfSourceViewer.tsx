import type { PDFDocumentLoadingTask, PDFDocumentProxy, RenderTask } from 'pdfjs-dist'
import workerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'
import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'

export type Citation = {
  document_id: string
  filename: string
  page_number: number
  extraction_finished_at: string
}

export type CitationIssue = 'stale' | 'missing'

const controls =
  'rounded-lg border border-slate-300 px-3 py-2 text-sm font-medium text-slate-800 hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-900 disabled:opacity-50'
const maximumCanvasEdge = 1800

export function PdfSourceViewer({
  hit, trigger, contextVersion, returnLabel = 'Back to results', onClose, onAccessFailure, onCitationIssue,
}: {
  hit: Citation
  trigger: HTMLButtonElement
  contextVersion: string
  returnLabel?: string
  onClose: () => void
  onAccessFailure: () => void
  onCitationIssue: (hit: Citation, issue: CitationIssue) => void
}) {
  const titleId = useId()
  const dialog = useRef<HTMLDialogElement>(null)
  const surface = useRef<HTMLDivElement>(null)
  const [pdf, setPdf] = useState<PDFDocumentProxy>()
  const [page, setPage] = useState(hit.page_number)
  const [loadError, setLoadError] = useState('')
  const [renderedPage, setRenderedPage] = useState<number>()
  const [pageError, setPageError] = useState<number>()

  useLayoutEffect(() => {
    const element = dialog.current!
    const { scrollX, scrollY } = window
    element.showModal()
    return () => {
      element.close()
      if (trigger.isConnected) {
        window.scrollTo(scrollX, scrollY)
        trigger.focus({ preventScroll: true })
      }
    }
  }, [trigger])

  useEffect(() => {
    const controller = new AbortController()
    let loadingTask: PDFDocumentLoadingTask | undefined

    async function load() {
      try {
        const response = await fetch(`/api/documents/${hit.document_id}/source/${hit.page_number}`, {
          credentials: 'same-origin',
          cache: 'no-store',
          redirect: 'error',
          headers: {
            'X-Workspace-Context': contextVersion,
            'X-Extraction-Finished-At': hit.extraction_finished_at,
          },
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(15_000)]),
        })
        if (controller.signal.aborted) return
        if (response.status === 409) {
          const error = await response.json()
          if (controller.signal.aborted) return
          if (error.code === 'search_result_stale') {
            onCitationIssue(hit, 'stale')
            return
          }
        }
        if (response.status === 401 || response.status === 403 || response.status === 409) {
          onAccessFailure()
          return
        }
        if (response.status === 404) {
          onCitationIssue(hit, 'missing')
          return
        }
        if (response.status !== 200 || response.headers.get('Content-Type') !== 'application/pdf') {
          throw new Error('PDF source unavailable')
        }

        const data = await response.arrayBuffer()
        const { getDocument, GlobalWorkerOptions } = await import('pdfjs-dist')
        if (controller.signal.aborted) return
        GlobalWorkerOptions.workerSrc = workerUrl
        loadingTask = getDocument({
          data: new Uint8Array(data),
          isEvalSupported: false,
          enableXfa: false,
          canvasMaxAreaInBytes: 16 * 1024 * 1024,
          stopAtErrors: true,
        })
        const document = await loadingTask.promise
        if (controller.signal.aborted) return
        if (hit.page_number > document.numPages) throw new Error('Cited page missing from PDF')
        setPdf(document)
      } catch {
        if (!controller.signal.aborted) setLoadError('Could not open the original PDF. Try reopening it.')
      }
    }

    void load()
    return () => {
      controller.abort()
      void loadingTask?.destroy().catch(() => {})
    }
  }, [contextVersion, hit, onAccessFailure, onCitationIssue])

  useEffect(() => {
    const target = surface.current
    if (!pdf || !target) return
    let cancelled = false
    let renderTask: RenderTask | undefined

    async function render(document: PDFDocumentProxy, container: HTMLDivElement) {
      try {
        const sourcePage = await document.getPage(page)
        if (cancelled) return
        const size = sourcePage.getViewport({ scale: 1 })
        const viewport = sourcePage.getViewport({ scale: maximumCanvasEdge / Math.max(size.width, size.height) })
        const canvas = window.document.createElement('canvas')
        canvas.width = Math.max(1, Math.ceil(viewport.width))
        canvas.height = Math.max(1, Math.ceil(viewport.height))
        canvas.className = 'mx-auto block h-auto max-w-full border border-slate-200 bg-white'
        canvas.setAttribute('role', 'img')
        canvas.setAttribute('aria-label', `Original PDF page ${page}`)
        renderTask = sourcePage.render({ canvas, viewport })
        await renderTask.promise
        if (cancelled) return
        container.replaceChildren(canvas)
        setRenderedPage(page)
      } catch {
        if (!cancelled) setPageError(page)
      }
    }

    void render(pdf, target)
    return () => {
      cancelled = true
      renderTask?.cancel()
      target.replaceChildren()
    }
  }, [page, pdf])

  function navigate(next: number) {
    setPageError(undefined)
    setRenderedPage(undefined)
    setPage(next)
  }

  return (
    <dialog
      ref={dialog}
      aria-labelledby={titleId}
      onCancel={(event) => {
        event.preventDefault()
        onClose()
      }}
      className="fixed inset-0 m-auto max-h-[calc(100dvh-2rem)] w-[calc(100%-2rem)] max-w-4xl overflow-auto rounded-xl border border-slate-200 bg-white p-4 text-slate-900 shadow-xl backdrop:bg-slate-950/50 sm:p-6"
    >
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 id={titleId} className="text-lg font-semibold wrap-anywhere">{hit.filename}</h3>
          <p className="text-sm text-slate-600">Page {page}{pdf ? ` of ${pdf.numPages}` : ''}</p>
        </div>
        <button type="button" className={controls} onClick={onClose}>{returnLabel}</button>
      </header>
      {pdf && (
        <nav aria-label="PDF pages" className="mt-3 flex gap-2">
          <button type="button" className={controls} disabled={page <= 1} onClick={() => navigate(page - 1)}>
            Previous PDF page
          </button>
          <button type="button" className={controls} disabled={page >= pdf.numPages} onClick={() => navigate(page + 1)}>
            Next PDF page
          </button>
        </nav>
      )}
      <div role="status" className="mt-3 text-sm text-slate-700">
        {loadError || (pageError === page ? 'Could not render this PDF page.' : '')}
        {!loadError && pageError !== page && renderedPage !== page && 'Loading PDF page…'}
      </div>
      <div ref={surface} className="mt-3" />
    </dialog>
  )
}
