import { useState, type FormEvent } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useResource, invalidate } from '../api/live'
import { write } from '../api/client'
import type { Config, Settings } from '../api/types'
import { Feedback, Heading, useAction } from '../components/Common'
import { InvitationManager } from './Invitations'

const tabs = { general: 'General', codex: 'Codex', github: 'GitHub', storage: 'Storage' }
type Interval =
  'interval' | 'notification_overlap' | 'repository_discovery_interval' | 'invitation_poll_interval'
interface Draft {
  base: Settings
  values: Settings
}
function differs(a: Settings, b: Settings) {
  return (Object.keys(a) as (keyof Settings)[]).some((key) => a[key] !== b[key])
}
function Editor({ config, tab }: { config: Config; tab: string }) {
  const { desired, identity } = config
  const [draft, setDraft] = useState<Draft>()
  const [saved, setSaved] = useState<Settings>()
  const { busy, run, error } = useAction()
  const base = draft?.base ?? desired
  const values = draft?.values ?? desired
  const stale = differs(base, desired)
  const [, navigate] = useSearchParams()
  function revealInvalidField(event: FormEvent<HTMLFormElement>) {
    const field = event.target as HTMLInputElement
    const category = field.closest('section')?.id
    if (category && category !== tab) {
      event.preventDefault()
      navigate({ tab: category })
      requestAnimationFrame(() => field.focus())
    }
  }
  const models = useResource<{ models?: string[]; model_error?: string }>(
    tab === 'codex' ? 'models' : '',
  )
  const options = models.data?.models
  function edit(change: Partial<Settings>) {
    const next = { ...values, ...change }
    setSaved(undefined)
    setDraft(differs(next, base) ? { base, values: next } : undefined)
  }
  function seconds(key: Interval, label: string) {
    const value = values[key]
    const invalid = !Number.isInteger(value) || value < 1 || value > 86400
    return (
      <label>
        {label}
        <span className="input-group">
          <input
            type="number"
            className={'form-control' + (invalid ? ' is-invalid' : '')}
            required
            min={1}
            max={86400}
            value={value || ''}
            onChange={(event) => edit({ [key]: Number(event.target.value) })}
          />
          <span className="input-group-text">seconds</span>
          {invalid && <span className="invalid-feedback">Enter a whole number from 1 to 86400.</span>}
        </span>
      </label>
    )
  }
  function numberField(
    key: 'publication_max_attempts' | 'publication_retry_delay_seconds' | 'gc_interval' | 'checkout_retention_hours' | 'artifact_retention_hours' |
      'low_disk_warning_gib' | 'minimum_free_space_gib',
    label: string,
    unit: string,
    min: number,
    max: number,
  ) {
    return (
      <label>
        {label}
        <span className="input-group">
          <input
            className="form-control"
            type="number"
            required
            min={min}
            max={max}
            step={key === 'gc_interval' || key.startsWith('publication_') ? 1 : 'any'}
            value={values[key]}
            onChange={(event) => edit({ [key]: Number(event.target.value) })}
          />
          <span className="input-group-text">{unit}</span>
        </span>
      </label>
    )
  }
  async function save() {
    const changes = Object.fromEntries(
      Object.entries(values).filter(([key, value]) => base[key as keyof Settings] !== value),
    )
    const updated = await write<Config>('config', changes, 'PATCH')
    setDraft(undefined)
    setSaved(updated.desired)
    invalidate('configuration.changed')
  }
  return (
    <>
      {config.pending && (
        <div className="alert alert-warning">
          Saved changes are pending until the next worker cycle.
          <details>
            <summary className="fs-6">Effective settings</summary>
            <pre>{JSON.stringify(config.effective, null, 2)}</pre>
          </details>
        </div>
      )}
      {tab === 'general' && (
        <section className="card">
          <h2>
            Instance identity <small className="fw-normal">· Read only</small>
          </h2>
          <dl>
            <dt>Manager</dt>
            <dd>@{identity.manager}</dd>
            <dt>GitHub machine account</dt>
            <dd>@{identity.developer}</dd>
          </dl>
        </section>
      )}
      <form
        className="card"
        onInvalid={revealInvalidField}
        onSubmit={(event) => {
          event.preventDefault()
          if (!stale && draft) run(save)
        }}
      >
        <fieldset disabled={busy}>
          <section id="general" hidden={tab !== 'general'}>
            <h2>Worker configuration</h2>
            <div className="filters mb-3">
              {seconds('interval', 'Responsibility polling interval')}
              {seconds('notification_overlap', 'Notification overlap')}
            </div>
            <label>
              Agent ID
              <input
                className="form-control"
                value={values.agent_id || ''}
                maxLength={200}
                pattern=".*\S.*"
                title="Enter an agent ID or leave this blank"
                placeholder="Unlabelled issues"
                onChange={(event) => edit({ agent_id: event.target.value || null })}
              />
            </label>
            <div className="form-text">
              Leave blank for unlabelled issues. Request reconciliation from Repositories.
            </div>
          </section>
          <section id="codex" hidden={tab !== 'codex'}>
            <h2>Execution defaults</h2>
            <p>
              Issue labels <code>model:</code> and <code>reasoning:</code> override these defaults.
            </p>
            {tab === 'codex' && <Feedback resource={models} />}
            <div className="filters">
              <label>
                Maximum concurrent jobs
                <input
                  className="form-control"
                  type="number"
                  required
                  min={1}
                  step={1}
                  value={values.max_concurrent_jobs || ''}
                  onChange={(event) => edit({ max_concurrent_jobs: Number(event.target.value) })}
                />
              </label>
              <label>
                Codex model
                {options?.length ? (
                  <select
                    className="form-select"
                    value={values.model || ''}
                    onChange={(event) => edit({ model: event.target.value || null })}
                  >
                    <option value="">CLI default</option>
                    {values.model && !options.includes(values.model) && (
                      <option value={values.model}>{values.model} (configured)</option>
                    )}
                    {options.map((name) => (
                      <option key={name}>{name}</option>
                    ))}
                  </select>
                ) : (
                  <input
                    className="form-control"
                    maxLength={200}
                    disabled={!models.data && !models.error}
                    placeholder="CLI default"
                    value={values.model || ''}
                    onChange={(event) => edit({ model: event.target.value || null })}
                  />
                )}
              </label>
              <label>
                Reasoning effort
                <select
                  className="form-select"
                  value={values.reasoning_effort || ''}
                  onChange={(event) => edit({ reasoning_effort: event.target.value || null })}
                >
                  <option value="">CLI default</option>
                  {['minimal', 'low', 'medium', 'high', 'xhigh'].map((level) => (
                    <option key={level}>{level}</option>
                  ))}
                </select>
              </label>
            </div>
            {models.data?.model_error && (
              <p className="form-text">{models.data.model_error} · Enter a model manually.</p>
            )}
            <p className="mt-3">
              Unrestricted issue execution ·{' '}
              <strong>
                {identity.allow_unrestricted ? 'Enabled for opted-in repositories' : 'Disabled'}
              </strong>{' '}
              (read only)
            </p>
          </section>
          <section id="github" hidden={tab !== 'github'}>
            <h2>Publication retries</h2>
            <div className="filters">
              {numberField('publication_max_attempts', 'Maximum publication attempts', 'attempts', 1, 20)}
              {numberField('publication_retry_delay_seconds', 'Initial retry delay', 'seconds', 1, 3600)}
            </div>
            <p className="form-text mb-4">
              The limit includes the first attempt. The delay doubles after each failure, up to one hour.
              Each wait is randomized between half and all of that delay.
            </p>
            <h2>Repository discovery and invitations</h2>
            <div className="filters mb-3">
              {seconds('repository_discovery_interval', 'Repository discovery interval')}
              {seconds('invitation_poll_interval', 'Invitation polling interval')}
            </div>
            <label className="d-block">
              <input
                type="checkbox"
                checked={values.invitation_manager_enabled}
                onChange={(event) => edit({ invitation_manager_enabled: event.target.checked })}
              />{' '}
              Invitation manager
            </label>
            <p className="form-text">Enable this role on only one instance per machine account.</p>
            <label>
              <input
                type="checkbox"
                checked={values.auto_accept_enabled}
                onChange={(event) => edit({ auto_accept_enabled: event.target.checked })}
              />{' '}
              Automatically accept trusted invitations
            </label>
          </section>
          <section id="storage" hidden={tab !== 'storage'}>
            <h2>Checkout storage</h2>
            <label className="form-check mb-3">
              <input
                type="checkbox"
                className="form-check-input"
                checked={values.automatic_gc_enabled}
                onChange={(event) => edit({ automatic_gc_enabled: event.target.checked })}
              />
              Automatic garbage collection
            </label>
            <div className="filters">
              {numberField('gc_interval', 'Cleanup interval', 'seconds', 1, 604800)}
              {numberField('checkout_retention_hours', 'Completed checkout retention', 'hours', 0, 87600)}
              {numberField('artifact_retention_hours', 'Inactive development artifact retention', 'hours', 0, 87600)}
              {numberField('low_disk_warning_gib', 'Low disk warning', 'GiB', 0, 1048576)}
              {numberField('minimum_free_space_gib', 'Minimum free space for execution', 'GiB', 0, 1048576)}
            </div>
            <p className="form-text mt-2">Preview and run manual cleanup from Resource usage on the dashboard.</p>
          </section>
          {stale && (
            <p role="alert" className="alert alert-warning mt-3">
              Newer settings are available. Your edits have been preserved.{' '}
              <button
                className="btn btn-outline-secondary"
                type="button"
                onClick={() => setDraft(undefined)}
              >
                Load latest settings
              </button>
            </p>
          )}
          <div className="d-flex align-items-center gap-2 flex-wrap border-top pt-3 mt-4">
            <button className="btn btn-primary" disabled={!draft || stale}>
              Save settings
            </button>
            <button
              type="button"
              className="btn btn-outline-secondary"
              disabled={!draft}
              onClick={() => setDraft(undefined)}
            >
              Discard
            </button>
            <span role="status">
              {draft
                ? 'Unsaved changes across settings tabs'
                : saved && !differs(saved, desired)
                  ? 'Settings saved.'
                  : ''}
            </span>
          </div>
          {error}
        </fieldset>
      </form>
      {tab === 'github' && <InvitationManager enabled={desired.invitation_manager_enabled} />}
    </>
  )
}
export function SettingsPage() {
  const [params, set] = useSearchParams()
  const selected = params.get('tab') || 'general'
  const tab = Object.hasOwn(tabs, selected) ? selected : 'general'
  const config = useResource<Config>('config', 'configuration.changed')
  return (
    <>
      <Heading title="Settings" subtitle="Changes apply at the next worker cycle." />
      <nav className="nav nav-tabs mb-3" aria-label="Settings categories">
        {Object.entries(tabs).map(([key, title]) => (
          <button
            key={key}
            className={'nav-link' + (key === tab ? ' active' : '')}
            aria-current={key === tab ? 'page' : undefined}
            onClick={() => set({ tab: key })}
          >
            {title}
          </button>
        ))}
      </nav>
      <Feedback resource={config} />
      {config.data && <Editor config={config.data} tab={tab} />}
    </>
  )
}
