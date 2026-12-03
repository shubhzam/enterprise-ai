import { configureStore } from '@reduxjs/toolkit'
import { createApi, fetchBaseQuery } from '@reduxjs/toolkit/query/react'

import { workspaceHeaders, type UploadAuthorization, type UploadScope, type VerifiedUpload } from './uploadClient'

export type ExtractionStatus = 'queued' | 'running' | 'complete' | 'failed'

type ExtractionStatusPage = {
  items: {
    document_id: string
    filename: string
    verified_at: string
    extraction_status: ExtractionStatus
    page_count: number | null
    text_page_count: number | null
    error_code: string | null
    finished_at: string | null
  }[]
  next_cursor: string | null
}

type ExtractionScope = UploadScope & { contextVersion: string }

function extractionTag({ actorId, workspaceId, contextVersion }: ExtractionScope) {
  return { type: 'Extraction' as const, id: `${actorId}/${workspaceId}/${contextVersion}` }
}

const statusApi = createApi({
  reducerPath: 'statusApi',
  tagTypes: ['Extraction'],
  baseQuery: fetchBaseQuery({
    baseUrl: '/',
    headers: { Accept: 'application/json' },
    timeout: 5_000,
  }),
  endpoints: (build) => ({
    health: build.query<unknown, void>({
      query: () => ({ url: 'health', validateStatus: (response) => response.status === 200 }),
    }),
    readiness: build.query<unknown, void>({
      query: () => ({ url: 'ready', validateStatus: (response) => response.status === 200 }),
    }),
    documentExtractions: build.query<ExtractionStatusPage, ExtractionScope & { cursor?: string }>({
      query: ({ contextVersion, cursor }) => ({
        url: 'api/documents/extractions',
        params: cursor ? { cursor } : undefined,
        headers: { 'X-Workspace-Context': contextVersion },
        credentials: 'same-origin',
        cache: 'no-store',
      }),
      keepUnusedDataFor: 0,
      providesTags: (_result, _error, scope) => [extractionTag(scope)],
    }),
    retryDocumentExtraction: build.mutation<
      { document_id: string; extraction_status: 'queued' },
      ExtractionScope & { auth: UploadAuthorization; documentId: string; finishedAt: string }
    >({
      query: ({ auth, documentId, finishedAt }) => ({
        url: `api/documents/${documentId}/extraction/retry`,
        method: 'POST',
        headers: workspaceHeaders(auth),
        credentials: 'same-origin',
        cache: 'no-store',
        body: { finished_at: finishedAt },
      }),
      invalidatesTags: (_result, _error, scope) => [extractionTag(scope)],
    }),
    completeDocumentUpload: build.mutation<VerifiedUpload, { documentId: string; headers: ReturnType<typeof workspaceHeaders> }>({
      query: ({ documentId, headers }) => ({
        url: `api/documents/${documentId}/complete`,
        method: 'POST',
        headers,
        credentials: 'same-origin',
        cache: 'no-store',
        timeout: 12_000,
      }),
    }),
  }),
})

export const {
  useHealthQuery, useReadinessQuery, useCompleteDocumentUploadMutation, useRetryDocumentExtractionMutation,
} = statusApi
export const documentExtractions = statusApi.endpoints.documentExtractions

export const store = configureStore({
  reducer: { [statusApi.reducerPath]: statusApi.reducer },
  middleware: (defaultMiddleware) => defaultMiddleware().concat(statusApi.middleware),
})
