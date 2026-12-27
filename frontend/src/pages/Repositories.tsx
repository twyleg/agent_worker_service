import { useLayoutEffect, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { write } from '../api/client'
import { useResource, invalidate } from '../api/live'
import type { Repository, Status, Config } from '../api/types'
import { Action, Elapsed, Feedback, Heading, stamp, State, useAction } from '../components/Common'

const headings = [
  'Repository',
  'Visibility',
  'Permissions',
  'Monitoring status',
  'Enable monitoring',
  'Allow unrestricted execution',
  'Last seen',
  'Last reconciliation',
  'Reconciliation status',
]
const statuses = {
  all: 'All',
  monitored: 'Monitored',
  blacklisted: 'Blacklisted',
  insufficient: 'Insufficient permissions',
  blocked: 'Blocked',
  inaccessible: 'No longer accessible',
}
function cells(repo: Repository) {
  const permissions = repo.permissions
    ? Object.keys(repo.permissions)
        .filter((key) => repo.permissions?.[key])
        .join(', ') || 'None'
    : 'Unknown'
  return [
    repo.name,
    repo.visibility || 'Unknown',
    permissions,
    repo.state + (repo.blacklisted ? ' · Blacklisted' : ''),
    repo.blacklisted ? 'No' : 'Yes',
    repo.unrestricted ? 'Yes' : 'No',
    repo.discovered_at ? stamp(repo.discovered_at) : 'Pending',
    repo.last_reconciliation ? stamp(repo.last_reconciliation) : 'Never',
    repo.reconciliation_status === 'succeeded' ? 'Completed (succeeded)' : repo.reconciliation_status,
  ]
}
function matches(repo: Repository, params: URLSearchParams, filters: Record<number, string>) {
  const status = params.get('status')
  if (status === 'monitored' && (repo.state !== 'ready' || repo.blacklisted)) return false
  if (status === 'blacklisted' && !repo.blacklisted) return false
  if (['insufficient', 'inaccessible', 'blocked'].includes(status || '') && repo.state !== status)
    return false
  if (!repo.name.toLowerCase().includes((params.get('search') || '').toLowerCase())) return false
  const values = cells(repo)
  values[3] += ' ' + repo.error
  values[8] += ' ' + repo.reconciliation_error
  return values.every((value, index) =>
    value.toLowerCase().includes(filters[index]?.trim().toLowerCase() || ''),
  )
}
function Toggle({
  repo,
  execution = false,
  allowed = true,
}: {
  repo: Repository
  execution?: boolean
  allowed?: boolean
}) {
  const enabled = execution ? !!repo.unrestricted : !repo.blacklisted
  const base = repo.github_id ? 'repository-identities/' + repo.github_id : 'repositories/' + repo.name
  const path = base + (execution ? '/unrestricted' : '/monitoring')
  const { busy, run, error } = useAction()
  return (
    <td className="text-center">
      <input
        type="checkbox"
        checked={enabled}
        disabled={busy || (!allowed && !enabled)}
        aria-label={headings[execution ? 5 : 4] + ' for ' + repo.name}
        title={!allowed ? 'Unrestricted execution is disabled for this instance' : undefined}
        onChange={() =>
          run(async () => {
            await write(path, { enabled: !enabled }, 'PATCH')
            invalidate('repositories.changed')
          })
        }
      />
      {error}
    </td>
  )
}
function ReconciliationLog({ text }: { text: string }) {
  const view = useRef<HTMLPreElement>(null)
  const follow = useRef(true)
  useLayoutEffect(() => {
    const el = view.current!
    if (follow.current) el.scrollTop = el.scrollHeight
  }, [text])
  return (
    <>
      <h3 className="mt-3">Reconciliation log</h3>
      <pre
        ref={view}
        className="log"
        tabIndex={0}
        onScroll={(event) => {
          const el = event.currentTarget
          follow.current = el.scrollHeight - el.scrollTop - el.clientHeight <= 8
        }}
      >
        {text}
      </pre>
    </>
  )
}
function Row({
  repo,
  worker,
  allowed,
  hidden,
}: {
  repo: Repository
  worker?: Status
  allowed: boolean
  hidden: boolean
}) {
  const [expanded, set] = useState(false)
  const values = cells(repo)
  const running = repo.reconciliation_status === 'running'
  const queued = repo.reconciliation_status === 'queued'
  const operation = worker?.reconciliation_repository === repo.name && worker.reconciliation_operation
  const error = repo.reconciliation_error || repo.reconciliation_result_error
  const detailsId = 'details-' + (repo.github_id || repo.name)
  return (
    <>
      <tr hidden={hidden}>
        <td>
          <button
            className="btn btn-sm border me-2"
            aria-label={'Details for ' + repo.name}
            aria-expanded={expanded}
            aria-controls={detailsId}
            onClick={() => set(!expanded)}
          >
            <i className={'bi bi-chevron-' + (expanded ? 'down' : 'right')} />
          </button>
          {repo.name_reused ? (
            repo.name + ' (GitHub ID ' + repo.github_id + ')'
          ) : (
            <a href={'https://github.com/' + repo.name}>{repo.name}</a>
          )}
        </td>
        <td>{values[1]}</td>
        <td>{values[2]}</td>
        <td title={repo.error}>
          <State value={repo.state}>{values[3]}</State>
        </td>
        <Toggle repo={repo} />
        <Toggle repo={repo} execution allowed={allowed} />
      </tr>
      <tr id={detailsId} hidden={!expanded || hidden}>
        <td colSpan={6} className="p-3 bg-body-tertiary">
          {expanded && (
            <>
              <div className="row small">
                <div className="col-6">
                  <dl>
                    <dt>Last seen</dt>
                    <dd>{values[6]}</dd>
                    {repo.error && (
                      <>
                        <dt>Monitoring error</dt>
                        <dd>{repo.error}</dd>
                      </>
                    )}
                    <dt>Last successful reconciliation</dt>
                    <dd>{values[7]}</dd>
                  </dl>
                </div>
                <div className="col-6">
                  <dl>
                    <dt>Reconciliation status</dt>
                    <dd>
                      <State value={repo.reconciliation_status}>{values[8]}</State>
                    </dd>
                    <dt>Operation</dt>
                    <dd>
                      {running
                        ? operation || 'Starting or finishing reconciliation'
                        : queued
                          ? 'Waiting for worker'
                          : '—'}
                    </dd>
                    <dt>Elapsed</dt>
                    <dd>
                      {running ? (
                        <Elapsed start={repo.reconciliation_started} />
                      ) : !queued && repo.reconciliation_started && repo.reconciliation_finished ? (
                        Math.max(
                          0,
                          Math.floor(repo.reconciliation_finished - repo.reconciliation_started),
                        ) + ' seconds'
                      ) : (
                        '—'
                      )}
                    </dd>
                    <dt>Latest reconciliation result</dt>
                    <dd>
                      {repo.reconciliation_result
                        ? repo.reconciliation_result + ' · ' + stamp(repo.reconciliation_finished)
                        : 'Never'}
                    </dd>
                    {error && (
                      <>
                        <dt>Reconciliation error</dt>
                        <dd className="text-danger-emphasis">{error}</dd>
                      </>
                    )}
                  </dl>
                  {running && <progress aria-label={'Reconciliation in progress for ' + repo.name} />}
                  {!!repo.github_id && repo.state === 'ready' && !repo.blacklisted && (
                    <Action
                      path={'repository-identities/' + repo.github_id + '/reconciliation'}
                      topic="repositories.changed"
                      disabled={running || queued}
                    >
                      Reconcile
                    </Action>
                  )}
                </div>
              </div>
              {repo.reconciliation_log && <ReconciliationLog text={repo.reconciliation_log} />}
            </>
          )}
        </td>
      </tr>
    </>
  )
}
export function Repositories() {
  const [params, set] = useSearchParams()
  const [filters, filter] = useState<Record<number, string>>({})
  const repos = useResource<Repository[]>('repositories', 'repositories.changed')
  const worker = useResource<Status>('status', 'worker.changed repositories.changed')
  const config = useResource<Config>('config', 'configuration.changed')
  function input(index: number) {
    return (
      <input
        className="form-control form-control-sm"
        type="search"
        aria-label={'Filter ' + headings[index]}
        placeholder={index === 4 || index === 5 ? 'Yes / No' : headings[index]}
        value={filters[index] || ''}
        onChange={(event) => filter({ ...filters, [index]: event.target.value })}
      />
    )
  }
  const rows = repos.data?.map((repo) => ({ repo, hidden: !matches(repo, params, filters) }))
  return (
    <>
      <Heading title="Repositories" subtitle="Repositories accessible to the machine account">
        <Action path="repositories/refresh" topic="repositories.changed">
          Refresh repositories
        </Action>
      </Heading>
      <form
        key={params.toString()}
        className="filters"
        onSubmit={(event) => {
          event.preventDefault()
          const form = new FormData(event.currentTarget)
          set({ search: String(form.get('search')), status: String(form.get('status')) })
        }}
      >
        <label>
          Search
          <input className="form-control" name="search" defaultValue={params.get('search') || ''} />
        </label>
        <label>
          Status
          <select className="form-select" name="status" defaultValue={params.get('status') || 'all'}>
            {Object.entries(statuses).map(([key, title]) => (
              <option key={key} value={key}>
                {title}
              </option>
            ))}
          </select>
        </label>
        <button className="btn btn-primary">Filter</button>
      </form>
      <Feedback resource={repos} />
      <Feedback resource={worker} />
      <Feedback resource={config} />
      <section className="card">
        <p>
          Last successful discovery:{' '}
          {worker.data?.last_repository_discovery
            ? stamp(worker.data.last_repository_discovery)
            : 'Pending'}
        </p>
        <div className="table-responsive">
          <table className="table inventory align-middle">
            <thead>
              <tr>
                {headings.slice(0, 6).map((label, index) => (
                  <th key={label} aria-label={label} title={label}>
                    {index < 4 ? (
                      label
                    ) : (
                      <i className={index === 4 ? 'bi bi-play-fill' : 'bi bi-unlock'} />
                    )}
                  </th>
                ))}
              </tr>
              <tr>
                {headings.slice(0, 6).map((label, index) => (
                  <th key={label}>{input(index)}</th>
                ))}
              </tr>
              <tr>
                <td colSpan={6}>
                  <details>
                    <summary className="fs-6 fw-normal text-body-secondary">Additional filters</summary>
                    <div className="filters">
                      {headings.slice(6).map((label, index) => (
                        <label key={label}>
                          {label}
                          {input(index + 6)}
                        </label>
                      ))}
                    </div>
                  </details>
                </td>
              </tr>
            </thead>
            <tbody>
              {rows?.map(({ repo, hidden }) => (
                <Row
                  key={repo.github_id || repo.name}
                  repo={repo}
                  hidden={hidden}
                  worker={worker.data}
                  allowed={!!config.data?.identity.allow_unrestricted}
                />
              ))}
              {rows && rows.every((row) => row.hidden) && (
                <tr>
                  <td colSpan={6}>No matching repositories.</td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
    </>
  )
}
