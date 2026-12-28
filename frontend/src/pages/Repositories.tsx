import { useLayoutEffect, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { write } from '../api/client'
import { useResource, invalidate } from '../api/live'
import type { Repository, Status, Config, RecoveryStatus } from '../api/types'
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
  monitored: 'Monitored',
  blacklisted: 'Blacklisted',
  insufficient: 'Insufficient permissions',
  blocked: 'Blocked',
  inaccessible: 'No longer accessible',
}
const visibilityOptions = ['public', 'private', 'Unknown']
const permissionOptions = ['admin', 'maintain', 'push', 'triage', 'pull', 'None', 'Unknown']

function permissionsFor(repo: Repository): string[] {
  if (!repo.permissions) return ['Unknown']
  const permissions = Object.keys(repo.permissions).filter((key) => repo.permissions?.[key])
  return permissions.length ? permissions : ['None']
}

const protectionLabels = { enabled: 'Enabled', missing: 'Missing', unknown: 'Unknown' }
const recoveryLabels: Record<RecoveryStatus, string> = {
  requested: 'Reset requested',
  waiting: 'Waiting for active jobs',
  resetting: 'Resetting discovery state',
  reconciling: 'Reconciling repository',
  completed: 'Recovery completed',
  failed: 'Recovery failed',
}

function RepositoryAdmission({ repo }: { repo: Repository }) {
  const agentOwned = repo.ownership === 'agent'
  const ownership = agentOwned ? 'Agent-owned' : repo.ownership === 'external' ? 'External' : 'Unknown'
  const protection = protectionLabels[repo.branch_protection] ?? 'Unknown'
  const permissions = repo.permissions?.admin
    ? 'Administrator'
    : repo.permissions?.push
      ? 'Write'
      : permissionsFor(repo).join(', ')
  const admission = repo.blacklisted
    ? 'Monitoring disabled'
    : repo.state === 'ready'
      ? 'Ready'
      : 'Blocked'
  return (
    <dl>
      <dt>Ownership</dt>
      <dd>{ownership}</dd>
      <dt>Owner</dt>
      <dd>{repo.owner_login || 'Unknown'}</dd>
      <dt>Permissions</dt>
      <dd>
        {permissions}
        {agentOwned && ' (administrator privileges allowed)'}
      </dd>
      <dt>Branch protection</dt>
      <dd>{agentOwned ? 'Not required (agent-owned repository)' : protection}</dd>
      {agentOwned && (
        <>
          <dt>Observed branch protection</dt>
          <dd>{protection}</dd>
        </>
      )}
      <dt>Admission</dt>
      <dd>{admission}</dd>
      {repo.error && (
        <>
          <dt>Reason</dt>
          <dd>{repo.error}</dd>
        </>
      )}
    </dl>
  )
}

function monitoringStates(repo: Repository): string[] {
  if (repo.state === 'ready') return [repo.blacklisted ? 'blacklisted' : 'monitored']
  return repo.blacklisted ? [repo.state, 'blacklisted'] : [repo.state]
}

function matchesSelection(selected: string[], values: string[]) {
  return !selected.length || selected.some((value) => values.includes(value))
}

function cells(repo: Repository) {
  return [
    repo.name,
    repo.visibility || 'Unknown',
    permissionsFor(repo).join(', '),
    repo.state + (repo.blacklisted ? ' · Blacklisted' : ''),
    repo.blacklisted ? 'No' : 'Yes',
    repo.unrestricted ? 'Yes' : 'No',
    repo.discovered_at ? stamp(repo.discovered_at) : 'Pending',
    repo.last_reconciliation ? stamp(repo.last_reconciliation) : 'Never',
    repo.reconciliation_status === 'succeeded' ? 'Completed (succeeded)' : repo.reconciliation_status,
  ]
}
function matchesText(repo: Repository, filters: Record<number, string>) {
  const values = cells(repo)
  values[8] += ' ' + repo.reconciliation_error
  return values.every((value, index) =>
    value.toLowerCase().includes(filters[index]?.trim().toLowerCase() || ''),
  )
}

function ChecklistFilter({
  label,
  options,
  selected,
  onChange,
  labels,
}: {
  label: string
  options: string[]
  selected: string[]
  onChange: (selection: string[]) => void
  labels?: Record<string, string>
}) {
  const selectionLabel = selected.length ? selected.length + ' selected' : 'All'
  return (
    <details className="column-filter">
      <summary
        className="form-control form-control-sm dropdown-toggle"
        aria-label={'Filter ' + label + ': ' + selectionLabel}
      >
        {selectionLabel}
      </summary>
      <div className="column-filter-options border rounded p-2" role="group" aria-label={label}>
        {options.map((option) => (
          <label key={option} className="d-flex align-items-baseline gap-2">
            <input
              type="checkbox"
              checked={selected.includes(option)}
              onChange={(event) =>
                onChange(
                  event.target.checked
                    ? [...selected, option]
                    : selected.filter((value) => value !== option),
                )
              }
            />
            {labels && Object.hasOwn(labels, option) ? labels[option] : option}
          </label>
        ))}
      </div>
    </details>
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
        {text.replace(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00(?= )/gm, (timestamp) =>
          stamp(timestamp, timestamp),
        )}
      </pre>
    </>
  )
}
function Investigations({ repo }: { repo: Repository }) {
  const pending = repo.investigations ?? []
  return (
    <section className="small text-break">
      <h3 className="h6">Pending investigations ({pending.length})</h3>
      {pending.length > 0 && (
        <ul className="mb-3">
          {pending.map(({ kind, number, blocking, error }) => {
            const resource = kind === 'pull' ? 'Pull request' : 'Issue'
            const url = `https://github.com/${repo.name}/${kind === 'pull' ? 'pull' : 'issues'}/${number}`
            return (
              <li key={kind + '-' + number}>
                {repo.name_reused ? (
                  `${resource} #${number}`
                ) : (
                  <a href={url}>
                    {resource} #{number}
                  </a>
                )}
                {' · '}
                {kind === 'closure'
                  ? 'Closure check'
                  : kind === 'pull'
                    ? 'Pull request context'
                    : 'Issue context'}
                {' · '}
                {blocking ? 'Blocks jobs for this resource' : 'Does not block execution'}
                {error && <div className="text-danger-emphasis">{error}</div>}
              </li>
            )
          })}
        </ul>
      )}
    </section>
  )
}

function ReconciliationActions({ repo, busy }: { repo: Repository; busy: boolean }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const recovery = repo.recovery_status
  const recovering = !!recovery && recovery !== 'completed' && recovery !== 'failed'
  const path = 'repository-identities/' + repo.github_id + '/reconciliation'
  return (
    <>
      <div className="d-flex flex-wrap gap-2">
        <Action
          path={path}
          topic="repositories.changed"
          disabled={busy || recovering || recovery === 'failed'}
        >
          Reconcile
        </Action>
        <button
          className="btn btn-outline-danger"
          disabled={recovering}
          onClick={() => dialog.current?.showModal()}
        >
          Reset and reconcile
        </button>
      </div>
      <p className="text-body-secondary mt-2">
        Reconcile synchronizes discovery state with GitHub. Reset and reconcile clears cached discovery
        state first.
      </p>
      <dialog
        ref={dialog}
        className="bg-body text-body border rounded shadow p-3"
        style={{ maxWidth: 'min(36rem, 95vw)' }}
        aria-labelledby={`reset-${repo.github_id}`}
      >
        <h3 id={`reset-${repo.github_id}`} className="h5">
          Reset discovery for {repo.name}?
        </h3>
        <p>
          Pending investigations and cached discovery information will be cleared and discovery state
          will be rebuilt from GitHub.
        </p>
        <p>Job history, execution results, Codex sessions and local checkouts will be preserved.</p>
        <p>
          Active jobs will finish before the reset. New jobs for this repository will be blocked until
          recovery succeeds.
        </p>
        <div className="d-flex flex-wrap gap-2">
          <form method="dialog">
            <button type="submit" className="btn btn-secondary" autoFocus>
              Cancel
            </button>
          </form>
          <Action
            path={path + '?reset=true'}
            topic="repositories.changed"
            disabled={recovering}
            onSuccess={() => dialog.current?.close()}
          >
            Confirm reset
          </Action>
        </div>
      </dialog>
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
  const recovery = repo.recovery_status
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
          {repo.ownership === 'agent' && (
            <span className="badge text-bg-secondary ms-2">Agent-owned</span>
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
              <div className="row small text-break">
                <div className="col-12 col-sm-6">
                  <RepositoryAdmission repo={repo} />
                  <dl>
                    <dt>Last seen</dt>
                    <dd>{values[6]}</dd>
                    <dt>Last successful reconciliation</dt>
                    <dd>{values[7]}</dd>
                  </dl>
                </div>
                <div className="col-12 col-sm-6">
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
                    {recovery && (
                      <>
                        <dt>Discovery recovery</dt>
                        <dd role="status">{recoveryLabels[recovery]}</dd>
                      </>
                    )}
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
                    <ReconciliationActions repo={repo} busy={running || queued} />
                  )}
                </div>
              </div>
              <Investigations repo={repo} />
              {repo.reconciliation_log && <ReconciliationLog text={repo.reconciliation_log} />}
            </>
          )}
        </td>
      </tr>
    </>
  )
}
export function Repositories() {
  const [params, setParams] = useSearchParams()
  const [otherTextFilters, setOtherTextFilters] = useState<Record<number, string>>({})
  const [visibility, setVisibility] = useState<string[]>([])
  const [permissions, setPermissions] = useState<string[]>([])
  const repos = useResource<Repository[]>('repositories', 'repositories.changed')
  const worker = useResource<Status>('status', 'worker.changed repositories.changed')
  const config = useResource<Config>('config', 'configuration.changed')

  const inventory = repos.data ?? []
  const visibilityValues = [
    ...new Set([
      ...visibilityOptions,
      ...inventory.map((repo) => repo.visibility || 'Unknown'),
      ...visibility,
    ]),
  ]
  const permissionValues = [
    ...new Set([...permissionOptions, ...inventory.flatMap(permissionsFor), ...permissions]),
  ]
  const monitoringValues = [
    ...new Set([...Object.keys(statuses), ...inventory.flatMap(monitoringStates)]),
  ]
  const monitoring = params.getAll('status').filter((status) => status !== 'all')
  const search = params.get('search') ?? ''
  const textFilters: Record<number, string> = { ...otherTextFilters, 0: search }

  function updateQuery(key: string, values: string[]) {
    const next = new URLSearchParams(params)
    next.delete(key)
    for (const value of values) next.append(key, value)
    setParams(next, { replace: true })
  }

  function input(index: number) {
    if (index === 1) {
      return (
        <ChecklistFilter
          label={headings[index]}
          options={visibilityValues}
          selected={visibility}
          onChange={setVisibility}
        />
      )
    }
    if (index === 2) {
      return (
        <ChecklistFilter
          label={headings[index]}
          options={permissionValues}
          selected={permissions}
          onChange={setPermissions}
        />
      )
    }
    if (index === 3) {
      return (
        <ChecklistFilter
          label={headings[index]}
          options={[...new Set([...monitoringValues, ...monitoring])]}
          selected={monitoring}
          onChange={(selection) => updateQuery('status', selection)}
          labels={statuses}
        />
      )
    }
    return (
      <input
        className="form-control form-control-sm"
        type="search"
        aria-label={'Filter ' + headings[index]}
        placeholder={index === 4 || index === 5 ? 'Yes / No' : headings[index]}
        value={textFilters[index] || ''}
        onChange={(event) => {
          const value = event.target.value
          if (index === 0) {
            updateQuery('search', value ? [value] : [])
          } else {
            setOtherTextFilters({ ...otherTextFilters, [index]: value })
          }
        }}
      />
    )
  }
  const rows = repos.data?.map((repo) => ({
    repo,
    hidden: !(
      matchesSelection(visibility, [repo.visibility || 'Unknown']) &&
      matchesSelection(permissions, permissionsFor(repo)) &&
      matchesSelection(monitoring, monitoringStates(repo)) &&
      matchesText(repo, textFilters)
    ),
  }))
  return (
    <>
      <Heading title="Repositories" subtitle="Repositories accessible to the machine account">
        <Action path="repositories/refresh" topic="repositories.changed">
          Refresh repositories
        </Action>
      </Heading>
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
