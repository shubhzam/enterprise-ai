import { configureStore } from '@reduxjs/toolkit'
import { createApi, fetchBaseQuery } from '@reduxjs/toolkit/query/react'

const statusApi = createApi({
  reducerPath: 'statusApi',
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
  }),
})

export const { useHealthQuery, useReadinessQuery } = statusApi

export const store = configureStore({
  reducer: { [statusApi.reducerPath]: statusApi.reducer },
  middleware: (defaultMiddleware) => defaultMiddleware().concat(statusApi.middleware),
})
