import { Fragment, useEffect } from 'react'
import { Link } from 'react-router-dom'
import { useResource, invalidate, useHeartbeat } from '../api/live'
import type { ActivitySnapshot, Details, History, Job, Status, Usage, Repository } from '../api/types'
import { Heading, Action, Feedback, stamp, Elapsed } from '../components/Common'
import { RunningTime } from '../components/Activity'
import { JobTable } from './Jobs'
import { ResourceUsagePanel } from './ResourceUsage'

const phases = {
  starting: '▶︎',
  idle: '○',
  'lightweight polling': '↻',
  'targeted context': '⊙',
  reconciliation: '⇄',
  'job execution': '⚙︎',
  'rate-limit cooldown': '◷',
  paused: 'Ⅱ',
  failed: '!',
  stopping: '▷',
  stopped: '■',
}
function ActiveJob({ id, label, job }: { id: number; label: string | null; job?: Job }) {
  const resource = useResource<ActivitySnapshot>(
    `jobs/${id}/activity?limit=0`,
    'job.activity.changed jobs.changed',
    id,
  )
  const details = useResource<Details>(job ? '' : `jobs/${id}`)
  const activity = resource.data
  const title = job?.title || details.data?.title
  return (
    <div className="active-job-summary">
      <Link to={'/jobs/' + id}>{label || `Job #${id}`}</Link>
      {title && <div className="text-body text-break">{title}</div>}
      {activity?.current && (
        <small className="text-body-secondary text-break">{activity.current.summary}</small>
      )}
      {activity?.attempt?.status === 'running' && (
        <small className="text-body-secondary">
          Elapsed <RunningTime start={activity.attempt.started_at} />
        </small>
      )}
      {resource.error && <small className="text-warning-emphasis">Activity unavailable</small>}
    </div>
  )
}
function Summary({
  status: s,
  repos,
  activeJob,
}: {
  status: Status
  repos: Repository[]
  activeJob?: Job
}) {
  const phase = s.paused ? 'paused' : s.phase
  return (
    <>
      <Heading title="Dashboard" subtitle="Worker activity and repository discovery">
        <Action path="polls" topic="worker.changed" disabled={s.poll_requested}>
          Poll now
        </Action>
        <Action
          path="worker"
          topic="worker.changed"
          method="PATCH"
          body={{ paused: !(s.paused || s.pause_pending) }}
          secondary
        >
          {s.paused || s.pause_pending ? 'Resume' : 'Pause'}
        </Action>
        <button className="btn btn-outline-secondary" onClick={() => invalidate('sync')}>
          Refresh
        </button>
      </Heading>
      {s.pause_pending && (
        <p className="alert alert-warning">
          Pause pending. The active job will finish before the worker pauses.
        </p>
      )}
      {s.poll_requested && <p className="alert alert-info">A poll is queued.</p>}
      <div className="row row-cols-1 row-cols-sm-2 row-cols-lg-4 g-3 stats text-body-secondary mb-3">
        <div>
          <article className="card h-100 mb-0">
            Worker
            <div className="phases" role="img" aria-label={'Worker state: ' + phase}>
              {Object.entries(phases).map(([name, icon]) => (
                <span
                  key={name}
                  title={name[0].toUpperCase() + name.slice(1)}
                  className={phase === name ? 'active' : ''}
                >
                  {icon}
                </span>
              ))}
            </div>
            <small className="d-block">
              {s.running ? 'Running' : 'Unavailable'} · {phase}
            </small>
            {s.app_server && (
              <small
                className={
                  'd-block ' +
                  (s.app_server.state === 'connected'
                    ? 'text-success-emphasis'
                    : 'text-warning-emphasis')
                }
              >
                Codex · {s.app_server.state}
              </small>
            )}
          </article>
        </div>
        <div>
          <article className="card h-100 mb-0">
            Active jobs<strong>{s.active_job ? 1 : 0}</strong>
            {s.active_job ? (
              <ActiveJob id={s.active_job} label={s.active} job={activeJob} />
            ) : (
              <small>None</small>
            )}
          </article>
        </div>
        <div>
          <article className="card h-100 mb-0">
            Queued jobs<strong>{s.queue.queued || 0}</strong>
            <small>{s.queue.failed || 0} failed</small>
          </article>
        </div>
        <div>
          <article className="card h-100 mb-0">
            Registered repositories<strong>{repos.length}</strong>
            <small>{repos.filter((repo) => repo.state === 'ready').length} ready</small>
          </article>
        </div>
      </div>
    </>
  )
}
function Activity({ status: s }: { status: Status }) {
  const heartbeat = useHeartbeat()
  const { latest, current, started, pending } = s.reconciliation
  const rate = s.rate_limit
  return (
    <details className="card">
      <summary>Current activity</summary>
      <dl>
        <dt>Active job</dt>
        <dd>{s.active_job ? <Link to={'/jobs/' + s.active_job}>{s.active}</Link> : 'None'}</dd>
        {s.app_server && (
          <>
            <dt>Codex App Server</dt>
            <dd>
              <span
                className={
                  'badge ' + (s.app_server.state === 'connected' ? 'text-bg-success' : 'text-bg-warning')
                }
              >
                {s.app_server.state}
              </span>{' '}
              {s.app_server.version && 'CLI ' + s.app_server.version}
              {s.app_server.started_at ? (
                <>
                  {' '}
                  · <Elapsed start={s.app_server.started_at} /> uptime
                </>
              ) : (
                s.app_server.uptime_seconds != null && ' · ' + s.app_server.uptime_seconds + 's uptime'
              )}
              {s.app_server.last_error && (
                <div className="text-danger-emphasis">{s.app_server.last_error}</div>
              )}
            </dd>
            {s.app_server.active_turns?.map((turn) => (
              <Fragment key={turn.thread_id}>
                <dt>Codex thread</dt>
                <dd className="text-break">{turn.thread_id}</dd>
                <dt>Codex turn</dt>
                <dd className="text-break">{turn.turn_id || 'Starting'}</dd>
              </Fragment>
            ))}
          </>
        )}
        <dt>Heartbeat</dt>
        <dd>{stamp(Math.max(heartbeat, s.heartbeat || 0))}</dd>
        <dt>Last poll</dt>
        <dd>{stamp(s.last_poll)}</dd>
        <dt>Next scheduled poll</dt>
        <dd>{stamp(s.next_poll)}</dd>
        <dt>Next responsibility check</dt>
        <dd>{stamp(s.next_responsibility)}</dd>
        <dt>Next notification check</dt>
        <dd>{stamp(s.next_notification)}</dd>
        <dt>Reconciliation repository</dt>
        <dd>{current || 'None'}</dd>
        <dt>Operation</dt>
        <dd>
          {s.reconciliation_operation || 'Idle'}
          {current && <progress aria-label="Reconciliation in progress" />}
        </dd>
        <dt>Elapsed</dt>
        <dd>
          <Elapsed start={started} />
        </dd>
        <dt>Pending reconciliations</dt>
        <dd>{pending.join(', ') || 'None'}</dd>
        <dt>Latest reconciliation result</dt>
        <dd>
          {latest
            ? latest.name +
              ' · ' +
              latest.reconciliation_result +
              ' · ' +
              stamp(latest.reconciliation_finished)
            : 'Never'}{' '}
          {latest?.reconciliation_result_error}
        </dd>
        <dt>GitHub API</dt>
        <dd>
          {rate
            ? rate.remaining + ' of ' + rate.limit + ' requests remaining · resets ' + stamp(rate.reset)
            : 'Rate limit unavailable'}
        </dd>
        <dt>Rate-limit cooldown until</dt>
        <dd>{stamp(s.rate_limited_until)}</dd>
      </dl>
    </details>
  )
}
function CodexUsage() {
  const resource = useResource<Usage>('usage', 'usage.refresh')
  useEffect(() => {
    const timer = setInterval(() => invalidate('usage.refresh'), 60000)
    return () => clearInterval(timer)
  }, [])
  const usage = resource.data?.usage
  let buckets = usage?.rateLimitsByLimitId || {}
  const fallback = usage?.rateLimits
  if (!Object.keys(buckets).length && fallback) buckets = { [fallback.limitId || 'codex']: fallback }
  return (
    <section className="card">
      <h2>Codex usage</h2>
      <Feedback resource={resource} />
      {resource.data?.error && <p className="alert alert-warning">{resource.data.error}</p>}
      {Object.entries(buckets).map(
        ([id, bucket]) =>
          bucket && (
            <div key={id}>
              <h3>{bucket.limitName || id}</h3>
              <div className="row g-3">
                {[300, 10080].map((duration) => {
                  const limit = [bucket.primary, bucket.secondary].find(
                    (window) => window?.windowDurationMins === duration,
                  )
                  const label = duration === 300 ? '5-hour' : 'Weekly'
                  const percent = limit?.usedPercent
                  return (
                    <div key={duration} className="col-md-6">
                      <div className="between">
                        <strong>{label} limit</strong>
                        {Number.isFinite(percent) ? percent + '% used' : 'Usage unavailable'}
                      </div>
                      {Number.isFinite(percent) && (
                        <progress aria-label={id + ' ' + label + ' usage'} value={percent} max="100" />
                      )}
                      <small>
                        Next reset{' '}
                        {limit?.resetsAt
                          ? new Date(limit.resetsAt * 1000).toLocaleString(undefined, {
                              month: 'short',
                              day: 'numeric',
                              year: 'numeric',
                              hour: 'numeric',
                              minute: 'numeric',
                              second: 'numeric',
                              timeZoneName: 'short',
                            })
                          : 'unavailable'}
                      </small>
                    </div>
                  )
                })}
              </div>
            </div>
          ),
      )}
    </section>
  )
}
export function Dashboard() {
  const worker = useResource<Status>('status', 'worker.changed jobs.changed repositories.changed')
  const repositories = useResource<Repository[]>('repositories', 'repositories.changed')
  const history = useResource<History>('jobs?limit=8', 'jobs.changed')
  const s = worker.data
  const repos = repositories.data || []
  const errors = [
    ...Object.entries(s?.errors || {}),
    ...repos.filter((r) => r.error).map((r) => [r.name, r.error]),
  ]
  return (
    <>
      <Feedback resource={worker} />
      <Feedback resource={repositories} />
      {s && (
        <Summary
          status={s}
          repos={repos}
          activeJob={history.data?.items.find((job) => job.id === s.active_job)}
        />
      )}
      <ResourceUsagePanel />
      <CodexUsage />
      <section className="card">
        <h2>Recent errors</h2>
        {s && !s.recent_errors.length && !errors.length ? (
          <p className="text-body-secondary">No current errors.</p>
        ) : (
          <ul className="text-danger-emphasis">
            {s?.recent_errors.map((job) => (
              <li key={job.id}>
                <Link to={'/jobs/' + job.id}>Job #{job.id}</Link> {job.error}
              </li>
            ))}
            {errors.map(([scope, error]) => (
              <li key={scope}>
                <strong>{scope}</strong> {error}
              </li>
            ))}
          </ul>
        )}
      </section>
      <section className="card">
        <div className="between">
          <h2>Recent jobs</h2>
          <Link to="/jobs">View all jobs</Link>
        </div>
        <Feedback resource={history} />
        {history.data && <JobTable history={history.data} />}
      </section>
      {s && <Activity status={s} />}
    </>
  )
}
