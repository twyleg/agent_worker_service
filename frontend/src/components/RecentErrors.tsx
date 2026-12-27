import { useState } from 'react'
import { Link } from 'react-router-dom'
import type { Repository, Status } from '../api/types'
import { stamp, timestampDate } from './Common'

interface RecentError {
  key: string
  label: string
  message: string
  recordedAt: number | null
  jobId?: number
}

const storageKey = 'agent-worker-dismissed-errors'

function storedDismissals(): string[] {
  try {
    const saved: unknown = JSON.parse(localStorage.getItem(storageKey) ?? '[]')
    return Array.isArray(saved) ? saved.filter((key) => typeof key === 'string') : []
  } catch {
    return []
  }
}

function recentErrors(status?: Status, repositories?: Repository[]): RecentError[] {
  const entries: RecentError[] = []
  for (const job of status?.recent_errors ?? []) {
    entries.push({
      key: JSON.stringify(['job', job.id, job.event_id, job.recorded_at]),
      label: 'Job #' + job.id,
      message: job.error,
      recordedAt: job.recorded_at,
      jobId: job.id,
    })
  }
  for (const [scope, message] of Object.entries(status?.errors ?? {})) {
    const recordedAt = status?.error_timestamps?.[scope] ?? null
    entries.push({
      key: JSON.stringify(['worker', scope, recordedAt]),
      label: scope,
      message,
      recordedAt,
    })
  }
  for (const repo of repositories ?? []) {
    if (!repo.error) continue
    entries.push({
      key: JSON.stringify(['repository', repo.github_id ?? repo.name, repo.error_recorded_at]),
      label: repo.name,
      message: repo.error,
      recordedAt: repo.error_recorded_at,
    })
  }
  return entries.sort((a, b) => (b.recordedAt ?? 0) - (a.recordedAt ?? 0))
}

export function RecentErrors({
  status,
  repositories,
}: {
  status?: Status
  repositories?: Repository[]
}) {
  const [dismissed, setDismissed] = useState(() => new Set(storedDismissals()))
  const visible = recentErrors(status, repositories).filter((entry) => !dismissed.has(entry.key))

  function dismiss(entries: RecentError[]) {
    const next = new Set([...storedDismissals(), ...dismissed, ...entries.map((entry) => entry.key)])
    setDismissed(next)
    try {
      localStorage.setItem(storageKey, JSON.stringify([...next]))
    } catch {
      // Dismissals still work on the open dashboard when browser storage is unavailable.
    }
  }

  return (
    <section className="card" aria-labelledby="recent-errors-heading">
      <div className="between flex-wrap gap-2">
        <h2 id="recent-errors-heading" className="mb-0">
          Recent errors
        </h2>
        <button
          type="button"
          className="btn btn-sm btn-outline-secondary"
          disabled={!visible.length}
          onClick={() => dismiss(visible)}
        >
          Clear all
        </button>
      </div>
      {visible.length > 0 ? (
        <ul className="list-unstyled mb-0 mt-2">
          {visible.map((entry) => {
            const date = timestampDate(entry.recordedAt)
            return (
              <li
                key={entry.key}
                className="d-flex justify-content-between align-items-start gap-2 border-top py-2"
              >
                <div className="text-break">
                  {date ? (
                    <time className="d-block small text-body-secondary" dateTime={date.toISOString()}>
                      {stamp(entry.recordedAt)}
                    </time>
                  ) : (
                    <small className="d-block text-body-secondary">Time unavailable</small>
                  )}
                  <div className="text-danger-emphasis">
                    {entry.jobId == null ? (
                      <strong>{entry.label}</strong>
                    ) : (
                      <Link to={'/jobs/' + entry.jobId}>{entry.label}</Link>
                    )}{' '}
                    {entry.message}
                  </div>
                </div>
                <button
                  type="button"
                  className="btn btn-sm btn-outline-secondary"
                  aria-label={'Dismiss error for ' + entry.label}
                  onClick={() => dismiss([entry])}
                >
                  Dismiss
                </button>
              </li>
            )
          })}
        </ul>
      ) : (
        status && repositories && <p className="text-body-secondary mt-2 mb-0">No recent errors.</p>
      )}
    </section>
  )
}
