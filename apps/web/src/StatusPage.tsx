import { WorkspacePanel } from './WorkspacePanel'
import { healthStatus, readinessStatus, type ProbeStatus } from './probeStatus'
import { useHealthQuery, useReadinessQuery } from './statusApi'

const statusColor: Record<ProbeStatus, string> = {
  checking: 'bg-sky-400',
  success: 'bg-emerald-400',
  unavailable: 'bg-rose-400',
  unknown: 'bg-slate-500',
}

function ServiceStatus({ label, status, success }: { label: string; status: ProbeStatus; success: string }) {
  const value = { checking: 'Checking…', success, unavailable: 'Unavailable', unknown: 'Unknown' }[status]

  return (
    <p role="status" aria-label={label} className="flex items-center gap-2 text-xs">
      <span aria-hidden="true" className={`size-2 rounded-full ${statusColor[status]}`} />
      <span className="app-muted">{label}</span>
      <span className="font-semibold">{value}</span>
    </p>
  )
}

export function StatusPage() {
  const health = useHealthQuery(undefined, { refetchOnMountOrArgChange: true })
  const readiness = useReadinessQuery(undefined, { refetchOnMountOrArgChange: true })
  const apiStatus = healthStatus(health)
  const databaseStatus = readinessStatus(readiness)

  return (
    <>
      <header className="app-header">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-4 px-5 py-4 sm:px-8">
          <div className="flex items-center gap-3 font-semibold tracking-tight">
            <span aria-hidden="true" className="app-brand grid size-9 place-items-center rounded-xl text-sm">EA</span>
            Enterprise AI
          </div>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2" aria-label="Service status">
            <ServiceStatus label="API" status={apiStatus} success="Healthy" />
            <ServiceStatus label="Database" status={databaseStatus} success="Ready" />
            <button
              type="button"
              onClick={() => {
                void health.refetch()
                void readiness.refetch()
              }}
              disabled={apiStatus === 'checking' || databaseStatus === 'checking'}
              className="app-button"
            >
              Refresh
            </button>
          </div>
        </div>
      </header>
      <main className="mx-auto max-w-7xl px-5 py-7 sm:px-8 sm:py-10">
        <WorkspacePanel />
      </main>
    </>
  )
}
