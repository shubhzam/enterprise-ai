type ProbeResult = {
  isFetching: boolean
  isUninitialized: boolean
  data?: unknown
  error?: unknown
}

export type ProbeStatus = 'checking' | 'success' | 'unavailable' | 'unknown'

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function matchesReadiness(value: unknown, status: string, database: string): boolean {
  return (
    isRecord(value) &&
    value.status === status &&
    isRecord(value.checks) &&
    value.checks.postgresql === database
  )
}

export function healthStatus(result: ProbeResult): ProbeStatus {
  if (result.isFetching || result.isUninitialized) return 'checking'
  if (result.error === undefined && isRecord(result.data) && result.data.status === 'ok') {
    return 'success'
  }
  return 'unknown'
}

export function readinessStatus(result: ProbeResult): ProbeStatus {
  if (result.isFetching || result.isUninitialized) return 'checking'
  if (result.error === undefined && matchesReadiness(result.data, 'ready', 'available')) {
    return 'success'
  }
  if (
    isRecord(result.error) &&
    result.error.status === 503 &&
    matchesReadiness(result.error.data, 'not_ready', 'unavailable')
  ) {
    return 'unavailable'
  }
  return 'unknown'
}
