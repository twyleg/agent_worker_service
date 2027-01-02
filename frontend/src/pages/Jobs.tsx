import { Fragment, useState, type KeyboardEvent } from 'react'
import { Link, useSearchParams, useParams } from 'react-router-dom'
import type { History, Details, Job } from '../api/types'
import { useResource } from '../api/live'
import { Action, Heading, State, stamp, Feedback } from '../components/Common'
import { Log } from '../components/Log'
import { ActivityPanel, ChangesPanel } from '../components/Activity'
import { Statistics } from '../components/Statistics'
import { useActivity } from '../api/activity'
function Github({ job }: { job: Job }) {
  if (!job.issue_url)
    return (
      <>
        {job.repo} #{job.issue} · Repository name reassigned
      </>
    )
  return (
    <>
      <a href={'https://github.com/' + job.repo}>{job.repo}</a> <a href={job.issue_url}>#{job.issue}</a>
      {job.pull_url && job.pull_url !== job.issue_url && (
        <>
          {' '}
          · <a href={job.pull_url}>Pull request</a>
        </>
      )}
    </>
  )
}
export function JobTable({ history }: { history: History }) {
  return (
    <div className="table-responsive">
      <table className="table">
        <thead>
          <tr>
            <th>Job</th>
            <th>Repository / issue</th>
            <th>Kind</th>
            <th>State</th>
          </tr>
        </thead>
        <tbody>
          {history.items.map((job) => (
            <tr key={job.id}>
              <td>
                <Link to={'/jobs/' + job.id}>#{job.id}</Link>
              </td>
              <td>
                <Github job={job} />
                <small>
                  <Link className="text-body-secondary" to={'/jobs/' + job.id}>
                    {job.title}
                  </Link>
                </small>
              </td>
              <td>{job.kind}</td>
              <td>
                <State value={job.state} />
                {job.state === 'queued' && job.scheduling_reason && (
                  <small className="d-block text-body-secondary">{job.scheduling_reason}</small>
                )}
              </td>
            </tr>
          ))}
          {!history.items.length && (
            <tr>
              <td colSpan={4}>No jobs yet.</td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  )
}
export function Jobs() {
  const [params, set] = useSearchParams()
  const query = new URLSearchParams({ limit: '30' })
  for (const key of ['repo', 'state', 'offset', 'kind'])
    if (params.get(key)) query.set(key, params.get(key)!)
  const resource = useResource<History>(
    'jobs?' + query,
    'jobs.changed worker.changed repositories.changed configuration.changed',
  )
  const history = resource.data
  function page(offset: number) {
    const next = new URLSearchParams(params)
    next.set('offset', String(Math.max(offset, 0)))
    return '?' + next
  }
  return (
    <>
      <Heading title="Job history" />
      <form
        className="filters card d-flex flex-row"
        key={params.toString()}
        onSubmit={(event) => {
          event.preventDefault()
          const values = new FormData(event.currentTarget)
          const next = new URLSearchParams()
          values.forEach((value, key) => {
            if (value) next.set(key, String(value))
          })
          set(next)
        }}
      >
        <label>
          Repository
          <input
            className="form-control"
            name="repo"
            placeholder="owner/repo"
            defaultValue={params.get('repo') || ''}
          />
        </label>
        <label>
          State
          <select className="form-select" name="state" defaultValue={params.get('state') || ''}>
            <option value="">All states</option>
            {'queued running failed waiting review reviewed done recovered cancelled superseded'
              .split(' ')
              .map((value) => (
                <option key={value}>{value}</option>
              ))}
          </select>
        </label>
        <button className="btn btn-primary">Filter</button>
      </form>
      <Feedback resource={resource} />
      {history && (
        <section className="card">
          <p>{history.total} jobs</p>
          <JobTable history={history} />
          <div className="d-flex gap-4">
            {history.offset > 0 && <Link to={page(history.offset - history.limit)}>Previous</Link>}
            {history.offset + history.limit < history.total && (
              <Link to={page(history.offset + history.limit)}>Next</Link>
            )}
          </div>
        </section>
      )}
    </>
  )
}
function Execution({ job }: { job: Details }) {
  const retry = job.execution?.publication_retry
  const config = job.execution?.configuration
  const attempt = job.execution?.attempts?.at(-1)
  return (
    <section className="card">
      <dl className="job-information">
        <dt>Repository</dt>
        <dd>{job.repo}</dd>
        <dt>Kind</dt>
        <dd>{job.kind}</dd>
        <dt>State</dt>
        <dd>
          <State value={job.state} />
        </dd>
        <dt>GitHub</dt>
        <dd>
          <Github job={job} />
        </dd>
        {config &&
          (['model', 'reasoning_effort'] as const).map((field) => {
            const label = field === 'model' ? 'Model' : 'Reasoning effort'
            const option = config[field]
            const effective =
              field === 'model' ? attempt?.effective_model : attempt?.effective_reasoning_effort
            return (
              <Fragment key={field}>
                <dt>{label}</dt>
                <dd>
                  <span>
                    {option.requested?.map((value) => value || '(empty)').join(', ') ||
                      option.value ||
                      'Codex default'}
                  </span>
                  <small className="d-block text-body-secondary">{option.source}</small>
                  {effective && effective !== option.value && (
                    <small className="d-block text-body-secondary">Effective {effective}</small>
                  )}
                </dd>
              </Fragment>
            )
          })}
        {attempt && !config && (
          <>
            <dt>Effective model</dt>
            <dd>{attempt.effective_model || 'Unknown'}</dd>
            <dt>Effective reasoning effort</dt>
            <dd>{attempt.effective_reasoning_effort || 'Unknown'}</dd>
          </>
        )}
        {config?.error && config.error !== job.error && (
          <>
            <dt>Configuration error</dt>
            <dd>{config.error}</dd>
          </>
        )}
        {retry && (
          <>
            <dt>Failed publication attempts</dt>
            <dd>{retry.failed_attempts} of {retry.max_attempts}</dd>
            {retry.next_retry_at && (
              <>
                <dt>Next publication retry</dt>
                <dd>{stamp(retry.next_retry_at)}</dd>
              </>
            )}
            <dt>Last publication error</dt>
            <dd className="text-break">{retry.last_error}</dd>
          </>
        )}
        {job.error && job.error !== retry?.last_error && (
          <>
            <dt>Error</dt>
            <dd className="text-danger-emphasis">{job.error}</dd>
          </>
        )}
      </dl>
    </section>
  )
}
const tabs = ['Activity', 'Changes', 'Statistics', 'Raw Logs'] as const
type JobTab = (typeof tabs)[number]

function JobWorkspace({ job }: { job: Details }) {
  const [tab, setTab] = useState<JobTab>('Activity')
  const [visited, setVisited] = useState<JobTab[]>(['Activity'])
  const [attempt, setAttempt] = useState<number | undefined>()
  const activity = useActivity(job.id, attempt)
  const snapshot = activity.data
  function select(next: JobTab) {
    setTab(next)
    setVisited((previous) => (previous.includes(next) ? previous : [...previous, next]))
  }
  function keyboard(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const next =
      event.key === 'ArrowRight'
        ? (index + 1) % tabs.length
        : event.key === 'ArrowLeft'
          ? (index + tabs.length - 1) % tabs.length
          : event.key === 'Home'
            ? 0
            : event.key === 'End'
              ? tabs.length - 1
              : undefined
    if (next == null) return
    event.preventDefault()
    select(tabs[next])
    document.getElementById(`job-tab-${next}`)?.focus()
  }
  return (
    <>
      <div className="d-flex flex-wrap justify-content-between gap-2 mb-3 align-items-end">
        <div className="nav nav-tabs job-tabs" role="tablist" aria-label="Job execution">
          {tabs.map((name, index) => (
            <button
              key={name}
              className={'nav-link' + (tab === name ? ' active' : '')}
              id={`job-tab-${index}`}
              type="button"
              role="tab"
              aria-controls={`job-panel-${index}`}
              aria-selected={tab === name}
              tabIndex={tab === name ? 0 : -1}
              onClick={() => select(name)}
              onKeyDown={(event) => keyboard(event, index)}
            >
              {name}
            </button>
          ))}
        </div>
        {snapshot && snapshot.attempts.length > 1 && (tab === 'Activity' || tab === 'Changes') && (
          <label className="d-flex align-items-center gap-2">
            Attempt
            <select
              className="form-select form-select-sm w-auto mt-0"
              value={attempt || ''}
              onChange={(event) =>
                setAttempt(event.target.value ? Number(event.target.value) : undefined)
              }
            >
              <option value="">Latest ({snapshot.attempts[0].number})</option>
              {snapshot.attempts.map((item) => (
                <option key={item.number} value={item.number}>
                  {item.number} · {item.status}
                </option>
              ))}
            </select>
          </label>
        )}
      </div>
      {tabs.map((name, index) => (
        <div
          key={name}
          id={`job-panel-${index}`}
          role="tabpanel"
          aria-labelledby={`job-tab-${index}`}
          hidden={tab !== name}
        >
          {name === 'Activity' && (
            <ActivityPanel id={job.id} job={job} resource={activity} visible={tab === name} />
          )}
          {name === 'Changes' && visited.includes(name) && (
            <ChangesPanel
              key={attempt || snapshot?.attempt?.number || 'latest'}
              id={job.id}
              attempt={attempt || snapshot?.attempt?.number}
            />
          )}
          {name === 'Statistics' && <Statistics job={job} />}
          {name === 'Raw Logs' && visited.includes(name) && <Log id={job.id} visible={tab === name} />}
        </div>
      ))}
    </>
  )
}

export function JobDetails() {
  const id = Number(useParams().id)
  const resource = useResource<Details>(
    Number.isSafeInteger(id) ? 'jobs/' + id : '',
    'jobs.changed repositories.changed',
    id,
  )
  const job = resource.data
  if (!Number.isSafeInteger(id)) return <h1>Job not found</h1>
  return (
    <>
      <Link to="/jobs">← Job history</Link>
      <Feedback resource={resource} />
      {job && (
        <>
          <Heading title={'Job #' + id} subtitle={job.title}>
            {job.retryable && (
              <Action path={'jobs/' + id + '/retries'} topic="jobs.changed">
                Retry job
              </Action>
            )}
          </Heading>
          <Execution job={job} />
          <JobWorkspace key={id} job={job} />
          <section className="card">
            <h2>State transitions</h2>
            <div className="table-responsive">
              <table className="table">
                <thead>
                  <tr>
                    <th>Time</th>
                    <th>State</th>
                    <th>Details</th>
                  </tr>
                </thead>
                <tbody>
                  {job.transitions.map((event, index) => (
                    <tr key={index}>
                      <td>{stamp(event.recorded_at)}</td>
                      <td>{event.state}</td>
                      <td>{event.error}</td>
                    </tr>
                  ))}
                  {!job.transitions.length && (
                    <tr>
                      <td colSpan={3}>No recorded transitions.</td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </section>
          {job.context.comments?.length ? (
            <details className="card">
              <summary>Comments ({job.context.comments.length})</summary>
              {job.context.comments.map((comment, index) => (
                <div key={index}>
                  <strong>{comment.user?.login}</strong>
                  <pre>{comment.body}</pre>
                </div>
              ))}
            </details>
          ) : null}
          <details className="card">
            <summary>GitHub context</summary>
            <pre>{JSON.stringify(job.context, null, 2)}</pre>
          </details>
        </>
      )}
    </>
  )
}
