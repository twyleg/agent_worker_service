import { useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useResource, invalidate } from '../api/live'
import type { Software, Slot, Ref, Status } from '../api/types'
import { Action, Feedback, stamp } from '../components/Common'
const stages: Record<string, string> = {
  requested: 'Update requested',
  staging: 'Installing candidate',
  draining: 'Waiting for active work and publication to finish',
  stopping: 'Stopping the service',
  activating: 'Activating installation',
  verifying: 'Restarting and validating the new installation',
  rolling_back: 'Restoring the previous installation',
  rolled_back: 'Previous installation restored',
  recovery_required: 'Manual recovery required',
  failed: 'Update failed',
  succeeded: 'Update completed',
}
function installation(slot: Slot | null, fallback: string) {
  return slot
    ? 'Slot ' +
        slot.slot.toUpperCase() +
        ' · ' +
        slot.version +
        ' · ' +
        (slot.commit || 'Unknown commit')
    : fallback
}
function Commit({ sha }: { sha: string }) {
  return (
    <a
      target="_blank"
      rel="noopener noreferrer"
      href={'https://github.com/twyleg/agent_worker_service/commit/' + sha}
    >
      <code>{sha}</code>
    </a>
  )
}
function Confirmation({ rollback, body }: { rollback?: boolean; body: object }) {
  const [confirmed, set] = useState(false)
  return (
    <div className="filters mt-3">
      <label>
        <input type="checkbox" checked={confirmed} onChange={(event) => set(event.target.checked)} />{' '}
        {rollback
          ? 'I confirm restoring the retained compatible version.'
          : 'I confirm installation of this exact commit.'}
      </label>
      <Action
        disabled={!confirmed}
        secondary={rollback}
        path={rollback ? 'software/rollback' : 'software/install'}
        body={{ ...body, confirmed }}
        onSuccess={() => set(false)}
        topic="software.changed"
      >
        {rollback ? 'Restore previous version' : 'Install selected version'}
      </Action>
    </div>
  )
}
function VersionSelector() {
  const [params] = useSearchParams()
  const [source, setSource] = useState(params.get('source') === 'branches' ? 'branches' : 'tags')
  const [loaded, load] = useState(params.has('source'))
  const [selection, select] = useState(params.get('selected') || '')
  const refs = useResource<Ref[]>(loaded ? 'software/refs?source=' + source : '', 'refs.refresh')
  const selected = refs.data?.find((item) => item.sha + ':' + item.ref === selection)
  return (
    <section className="card">
      <h2>Install a version</h2>
      <div className="filters mb-3">
        <label>
          Version source
          <select
            className="form-select"
            value={source}
            onChange={(event) => {
              setSource(event.target.value)
              select('')
              load(false)
            }}
          >
            <option value="tags">GitHub releases / tags</option>
            <option value="branches">Development branches</option>
          </select>
        </label>
        <button
          className="btn btn-outline-secondary"
          onClick={() => {
            load(true)
            select('')
            invalidate('refs.refresh')
          }}
        >
          Load / refresh refs
        </button>
      </div>
      {loaded && <Feedback resource={refs} />}
      {loaded &&
        refs.data &&
        (!refs.data.length ? (
          <p>No refs returned by GitHub.</p>
        ) : (
          <label>
            Available {source}
            <select
              className="form-select"
              value={selection}
              onChange={(event) => select(event.target.value)}
            >
              <option value="">Choose a version</option>
              {refs.data.map((item) => (
                <option key={item.ref} value={item.sha + ':' + item.ref}>
                  {item.ref} · {item.sha.slice(0, 12)}
                </option>
              ))}
            </select>
          </label>
        ))}
      {loaded && selection && refs.data && !selected && (
        <p role="alert">The selected ref moved. Select its current commit and confirm again.</p>
      )}
      {loaded && selected && !refs.error && (
        <>
          <p className="mt-3">
            Install <strong>{selected.ref}</strong> at <Commit sha={selected.sha} />
          </p>
          {source === 'branches' && (
            <p className="alert alert-warning">
              Development branches can execute code with all permissions of the service account. Review
              the selected commit before proceeding.
            </p>
          )}
          <Confirmation key={selection} body={{ source, ...selected }} />
        </>
      )}
    </section>
  )
}
export function SoftwareUpdate() {
  const resource = useResource<Software>('software', 'software.changed')
  const s = resource.data
  const worker = useResource<Status>(
    s?.transaction?.stage === 'draining' ? 'status' : '',
    'worker.changed',
  )
  const active = worker.data?.execution.active_count
  if (!s) return <Feedback resource={resource} />
  const { running, previous, transaction: t } = s
  return (
    <>
      <Feedback resource={resource} />
      <section className="card">
        <h2>Running version</h2>
        <dl>
          <dt>Version</dt>
          <dd>{running.version}</dd>
          <dt>Installed Git ref</dt>
          <dd>{running.ref || 'Unknown'}</dd>
          <dt>Running commit</dt>
          <dd>
            {running.commit && running.official_source ? (
              <Commit sha={running.commit} />
            ) : (
              running.commit || 'Unknown'
            )}
          </dd>
        </dl>
      </section>
      <section className="card">
        <h2>Installations</h2>
        <dl>
          <dt>Active installation</dt>
          <dd>{installation(s.active, 'Unmanaged')}</dd>
          <dt>Retained installation</dt>
          <dd>{installation(previous, 'None')}</dd>
          <dt>Update availability</dt>
          <dd>{s.available ? 'Available' : s.reason}</dd>
        </dl>
        {s.install_reason && <p>{s.install_reason}</p>}
        {s.rollback_reason && <p>{s.rollback_reason}</p>}
        {s.available && s.rollback_available && previous?.selection && (
          <Confirmation key={previous.selection} rollback body={{ selection: previous.selection }} />
        )}
      </section>
      {s.available && s.install_available && <VersionSelector />}
      <section className="card" role="status">
        <h2>Latest update</h2>
        {t?.stage ? (
          <dl>
            <dt>Status</dt>
            <dd>
              {stages[t.stage] || t.stage.replaceAll('_', ' ')}
              {t.stage === 'draining' && active != null && (
                <div>
                  {active} active {active === 1 ? 'job remaining' : 'jobs remaining'}
                </div>
              )}
            </dd>
            {t.target && (
              <>
                <dt>Target</dt>
                <dd>
                  {t.target.ref} {t.target.sha}
                </dd>
              </>
            )}
            <dt>Updated</dt>
            <dd>{stamp(t.updated_at)}</dd>
            {s.helper && (
              <>
                <dt>Update helper</dt>
                <dd>{s.helper}</dd>
              </>
            )}
            {t.error && (
              <>
                <dt>Details</dt>
                <dd>
                  <pre>{t.error}</pre>
                </dd>
              </>
            )}
          </dl>
        ) : (
          <p>No updates recorded.</p>
        )}
      </section>
    </>
  )
}
