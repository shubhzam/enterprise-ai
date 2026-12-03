import { WorkspacePanel } from './WorkspacePanel'
import { healthStatus, readinessStatus, type ProbeStatus } from './probeStatus'
import { useHealthQuery, useReadinessQuery } from './statusApi'

const statusColor: Record<ProbeStatus, string> = {
  checking: 'bg-sky-500',
  success: 'bg-emerald-600',
  unavailable: 'bg-red-600',
  unknown: 'bg-slate-500',
}

function StatusCard({ label, status, success }: { label: string; status: ProbeStatus; success: string }) {
  const value = { checking: 'Checking…', success, unavailable: 'Unavailable', unknown: 'Unknown' }[status]

  return (
    <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-xs">
      <h2 className="text-sm font-medium text-slate-600">{label}</h2>
      <p role="status" aria-label={label} className="mt-2 flex items-center gap-2 text-lg font-semibold">
        <span aria-hidden="true" className={`size-2 rounded-full ${statusColor[status]}`} />
        {value}
      </p>
    </section>
  )
}

export function StatusPage() {
  const health = useHealthQuery(undefined, { refetchOnMountOrArgChange: true })
  const readiness = useReadinessQuery(undefined, { refetchOnMountOrArgChange: true })
  const apiStatus = healthStatus(health)
  const databaseStatus = readinessStatus(readiness)

  function refresh() {
    void health.refetch()
    void readiness.refetch()
  }

  return (
    <main className="mx-auto max-w-3xl px-5 py-14 text-slate-900 sm:py-20">
      <header className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <h1 className="text-3xl font-semibold tracking-tight">Service status</h1>
        <button
          type="button"
          onClick={refresh}
          disabled={apiStatus === 'checking' || databaseStatus === 'checking'}
          className="rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-900 disabled:bg-slate-500"
        >
          Refresh
        </button>
      </header>
      <div className="grid gap-4 sm:grid-cols-2">
        <StatusCard label="API" status={apiStatus} success="Healthy" />
        <StatusCard label="Database" status={databaseStatus} success="Ready" />
      </div>
      <WorkspacePanel />
    </main>
  )
}
