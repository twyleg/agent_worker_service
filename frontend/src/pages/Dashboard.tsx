import { Fragment } from 'react'
import { Link } from 'react-router-dom'
import { useResource, invalidate, useHeartbeat } from '../api/live'
import type { ActiveExecution, ActivitySnapshot, History, Status, Repository } from '../api/types'
import { Heading, Action, Feedback, stamp, Elapsed } from '../components/Common'
import { CodexUsagePanel, type UsageResource } from '../components/CodexUsage'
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
function ActiveJob({ job }: { job: ActiveExecution }) {
  const resource = useResource<ActivitySnapshot>(
    `jobs/${job.job_id}/activity?limit=0`,
    'job.activity.changed jobs.changed',
    job.job_id,
  )
  const activity =
    job.phase === 'executing' ? (resource.data?.current?.summary ?? job.current_activity) : null
  const phase = {
    preparing: 'Preparing checkout',
    executing: 'Running',
    publishing: 'Publishing',
    'publication cooldown': 'Waiting for GitHub API cooldown',
  }[job.phase]
  return (
    <li className="active-job-summary border-top py-2">
      <div>
        <Link to={'/jobs/' + job.job_id}>
          {job.repository} {job.kind === 'review' && 'PR '}#{job.issue}
        </Link>
        {job.title && <div className="text-break">{job.title}</div>}
      </div>
      <div className="text-body-secondary">
        {job.model || 'Codex default'} · {job.reasoning_effort || 'Default effort'}
        {activity && (
          <div className="active-job-action" title={activity}>
            {activity}
          </div>
        )}
      </div>
      <div className="text-body-secondary">
        <div>
          {phase}
          {['cancelled', 'superseded'].includes(job.state) && ' · ' + job.state}
        </div>
        <small>
          Elapsed <RunningTime start={job.started_at} />
        </small>
      </div>
    </li>
  )
}
function Summary({ status: s, repos }: { status: Status; repos: Repository[] }) {
  const { active_count, max_concurrent_jobs, available_slots, active_jobs } = s.execution
  const phase = s.paused ? 'paused' : s.phase
  const indicator = phase === 'software update draining' ? 'stopping' : phase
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
          Pause requested. {active_count} active {active_count === 1 ? 'job remains' : 'jobs remain'}.
          The worker will pause after publication and cleanup.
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
                  className={indicator === name ? 'active' : ''}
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
            Active jobs
            <strong>
              {active_count} / {max_concurrent_jobs}
            </strong>
            <small>
              {available_slots} execution {available_slots === 1 ? 'slot' : 'slots'} available
            </small>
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
      {active_jobs.length > 0 && (
        <section className="card" aria-label="Active executions">
          <ul className="list-unstyled mb-0">
            {active_jobs.map((job) => (
              <ActiveJob key={job.job_id} job={job} />
            ))}
          </ul>
        </section>
      )}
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
export function Dashboard({ usage }: { usage: UsageResource }) {
  const worker = useResource<Status>('status', 'worker.changed jobs.changed repositories.changed')
  const repositories = useResource<Repository[]>('repositories', 'repositories.changed')
  const history = useResource<History>(
    'jobs?limit=8',
    'jobs.changed worker.changed repositories.changed configuration.changed',
  )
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
      {s && <Summary status={s} repos={repos} />}
      <ResourceUsagePanel />
      <CodexUsagePanel resource={usage} />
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
