import { memo, useEffect, useLayoutEffect, useRef, useState } from 'react'
import ReactMarkdown from 'react-markdown'
import { read } from '../api/client'
import { invalidate, useResource } from '../api/live'
import type {
  ActivityEntry,
  ActivityFile,
  ActivitySnapshot,
  ChangeSet,
  Details,
  PlanStep,
} from '../api/types'
import { Feedback, stamp, State } from './Common'

const categories = {
  message: { label: 'Agent message', icon: 'chat-left-text' },
  command: { label: 'Command', icon: 'terminal' },
  file: { label: 'File change', icon: 'file-earmark-diff' },
  tool: { label: 'Tool call', icon: 'tools' },
  plan: { label: 'Plan update', icon: 'list-check' },
  warning: { label: 'Warning', icon: 'exclamation-triangle' },
  error: { label: 'Error', icon: 'exclamation-circle' },
  lifecycle: { label: 'Execution', icon: 'activity' },
}

export function duration(seconds?: number | null) {
  if (seconds == null || !Number.isFinite(seconds)) return '—'
  const value = Math.max(0, Math.floor(seconds))
  if (value >= 3600) return `${Math.floor(value / 3600)}h ${Math.floor((value % 3600) / 60)}m`
  if (value >= 60) return `${Math.floor(value / 60)}m ${value % 60}s`
  return `${value}s`
}

export function RunningTime({ start, end }: { start?: number | null; end?: number | null }) {
  const [now, setNow] = useState(() => Date.now() / 1000)
  useEffect(() => {
    if (start == null || end != null) return
    const timer = setInterval(() => setNow(Date.now() / 1000), 1000)
    return () => clearInterval(timer)
  }, [start, end])
  return duration(start == null ? null : (end ?? now) - start)
}

function timeOfDay(value?: number | null) {
  return value == null ? '—' : new Date(value * 1000).toISOString().slice(11, 19)
}

const Markdown = memo(function Markdown({ text }: { text: string }) {
  return (
    <div className="activity-markdown">
      <ReactMarkdown
        skipHtml
        components={{
          img: ({ alt }) => <span>{alt || '[Image omitted]'}</span>,
          a: ({ href, children }) => (
            <a href={href} target="_blank" rel="noopener noreferrer">
              {children}
            </a>
          ),
        }}
      >
        {text}
      </ReactMarkdown>
    </div>
  )
})

export function Plan({ steps, explanation }: { steps: PlanStep[]; explanation?: string }) {
  return (
    <>
      {explanation && <p className="text-body-secondary mb-2">{explanation}</p>}
      <ol className="list-unstyled mb-0 activity-plan">
        {steps.map((step, index) => (
          <li key={index} className={step.status === 'in_progress' ? 'plan-active' : ''}>
            <i
              className={
                'bi ' +
                (step.status === 'completed'
                  ? 'bi-check-circle-fill text-success-emphasis'
                  : step.status === 'in_progress'
                    ? 'bi-arrow-right-circle-fill accent'
                    : 'bi-circle text-body-secondary')
              }
              aria-label={step.status.replaceAll('_', ' ')}
            />
            <span>{step.step}</span>
            {step.status === 'in_progress' && <small className="text-body-secondary">In progress</small>}
          </li>
        ))}
      </ol>
    </>
  )
}

export const Diff = memo(function Diff({ file }: { file: ActivityFile }) {
  return (
    <>
      {file.binary && <p className="text-body-secondary mb-2">Binary file</p>}
      {file.diff && (
        <pre className="activity-output diff" tabIndex={0} aria-label={`Diff for ${file.path}`}>
          {file.diff.split('\n').map((line, index) => (
            <span
              key={index}
              className={
                line.startsWith('+++') || line.startsWith('---')
                  ? 'diff-header'
                  : line.startsWith('+')
                    ? 'diff-add'
                    : line.startsWith('-')
                      ? 'diff-delete'
                      : line.startsWith('@@')
                        ? 'diff-hunk'
                        : ''
              }
            >
              {line || ' '}
            </span>
          ))}
        </pre>
      )}
      {!file.diff && !file.binary && <p className="text-body-secondary mb-0">Diff unavailable.</p>}
      {file.truncated && <p className="small text-body-secondary mb-0">Diff truncated or incomplete.</p>}
    </>
  )
})

function Counts({ file }: { file: ActivityFile }) {
  return (
    <span className="d-inline-flex gap-2 text-nowrap small">
      {file.additions != null && <span className="text-success-emphasis">+{file.additions}</span>}
      {file.deletions != null && <span className="text-danger-emphasis">−{file.deletions}</span>}
    </span>
  )
}

function AgentText({ entry }: { entry: ActivityEntry }) {
  const { text = '', preview = '', phase } = entry.details
  let message = text + preview
  if (entry.status !== 'running' && (phase === 'final_answer' || text.trimStart().startsWith('{'))) {
    try {
      const result = JSON.parse(text)
      if (
        typeof result.message === 'string' &&
        (phase === 'final_answer' || ['ready', 'waiting'].includes(result.status))
      )
        message = result.message
      else if (
        typeof result.summary === 'string' &&
        (phase === 'final_answer' || Array.isArray(result.findings))
      )
        message = result.summary
    } catch {
      /* The raw text remains visible if the result cannot be parsed. */
    }
  }
  return message ? (
    <Markdown text={message} />
  ) : (
    <small className="text-body-secondary">Receiving message…</small>
  )
}

function EntryDetails({ entry }: { entry: ActivityEntry }) {
  const d = entry.details
  return (
    <div className="activity-entry-detail">
      {entry.type === 'message' && <AgentText entry={entry} />}
      {entry.type === 'plan' && d.plan && <Plan steps={d.plan} explanation={d.explanation} />}
      {entry.type === 'command' && (
        <dl className="activity-dl">
          <dt>Command</dt>
          <dd>
            <code>{d.command || 'Unavailable'}</code>
          </dd>
          {d.cwd && (
            <>
              <dt>Working directory</dt>
              <dd>{d.cwd}</dd>
            </>
          )}
          {d.exit_code != null && (
            <>
              <dt>Exit code</dt>
              <dd>{d.exit_code}</dd>
            </>
          )}
        </dl>
      )}
      {entry.type === 'tool' && (
        <dl className="activity-dl">
          <dt>Tool</dt>
          <dd>{d.tool || 'Unavailable'}</dd>
          {d.server && (
            <>
              <dt>Server</dt>
              <dd>{d.server}</dd>
            </>
          )}
          {d.query && (
            <>
              <dt>Query</dt>
              <dd>{d.query}</dd>
            </>
          )}
        </dl>
      )}
      {d.arguments && (
        <>
          <h3 className="activity-label">Arguments</h3>
          <pre className="activity-output" tabIndex={0}>
            {d.arguments}
          </pre>
        </>
      )}
      {d.progress && <p className="text-body-secondary mb-2">{d.progress}</p>}
      {d.files?.map((file, index) => (
        <div key={index} className="mt-2">
          <div className="between">
            <strong>{file.path}</strong>
            <Counts file={file} />
          </div>
          <p className="small text-body-secondary mb-1">{file.kind}</p>
          <Diff file={file} />
        </div>
      ))}
      {d.files_truncated && <small>Additional files omitted.</small>}
      {d.output != null && (
        <>
          <h3 className="activity-label">
            {entry.type === 'command' ? 'Combined standard output and error' : 'Output'}
          </h3>
          <pre className="activity-output" tabIndex={0}>
            {d.output || 'No output.'}
          </pre>
        </>
      )}
      {d.error && <p className="text-danger-emphasis text-break mb-2">{d.error}</p>}
      {d.message && <p className="text-break mb-2">{d.message}</p>}
      <div className="small text-body-secondary mt-2 d-flex flex-wrap gap-3">
        {entry.started_at != null && <span>Started {stamp(entry.started_at)}</span>}
        {entry.completed_at != null && <span>Finished {stamp(entry.completed_at)}</span>}
        {d.duration_seconds != null && <span>{d.duration_seconds.toFixed(2)}s</span>}
      </div>
    </div>
  )
}

const TimelineEntry = memo(function TimelineEntry({ entry }: { entry: ActivityEntry }) {
  const [expanded, setExpanded] = useState(entry.type === 'message')
  const category = categories[entry.type] || categories.lifecycle
  return (
    <li className="activity-row">
      <time
        className="text-body-secondary"
        dateTime={entry.started_at != null ? new Date(entry.started_at * 1000).toISOString() : undefined}
      >
        {timeOfDay(entry.started_at ?? entry.completed_at)}
      </time>
      <span
        className={
          'activity-icon ' +
          (entry.status === 'failed' || entry.type === 'error'
            ? 'text-danger-emphasis'
            : entry.type === 'warning'
              ? 'text-warning-emphasis'
              : 'accent')
        }
      >
        <i className={'bi bi-' + category.icon} aria-hidden="true" />
      </span>
      <details
        className="activity-entry"
        open={expanded}
        onToggle={(event) => setExpanded(event.currentTarget.open)}
      >
        <summary>
          <div className="activity-entry-heading">
            <small className="text-body-secondary">{category.label}</small>
            <span className="activity-status">
              <State value={entry.status} />
            </span>
            {entry.summary !== category.label && (
              <strong className="activity-entry-title">{entry.summary}</strong>
            )}
            {(entry.details.exit_code != null || entry.details.duration_seconds != null) && (
              <small className="text-body-secondary activity-entry-meta">
                {entry.details.exit_code != null && `Exit code ${entry.details.exit_code}`}
                {entry.details.exit_code != null && entry.details.duration_seconds != null && ' · '}
                {entry.details.duration_seconds != null &&
                  `${entry.details.duration_seconds.toFixed(2)}s`}
              </small>
            )}
          </div>
        </summary>
        {expanded && <EntryDetails entry={entry} />}
      </details>
    </li>
  )
})

function Timeline({
  id,
  snapshot,
  visible,
}: {
  id: number
  snapshot: ActivitySnapshot
  visible: boolean
}) {
  const view = useRef<HTMLDivElement>(null)
  const follow = useRef(true)
  const [pinned, setPinned] = useState<{ entries: ActivityEntry[]; hasEarlier: boolean } | null>(null)
  const [page, setPage] = useState<ActivitySnapshot | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])
  const latest = snapshot.entries
  const updates = new Map(latest.map((entry) => [entry.sequence, entry]))
  let entries =
    (page?.entries || pinned?.entries)?.map((entry) => updates.get(entry.sequence) || entry) || latest
  if ((page || pinned) && snapshot.attempt?.status !== 'running') {
    entries = entries.map((entry) =>
      entry.status === 'running' ? { ...entry, status: 'interrupted' } : entry,
    )
  }
  const hasEarlier = page ? page.has_earlier : pinned ? pinned.hasEarlier : snapshot.has_earlier
  useLayoutEffect(() => {
    if (visible && follow.current && view.current) view.current.scrollTop = view.current.scrollHeight
  }, [entries, page, pinned, visible])
  function jump() {
    request.current?.abort()
    setBusy(false)
    setError('')
    follow.current = true
    setPage(null)
    setPinned(null)
    if (view.current) view.current.scrollTop = view.current.scrollHeight
  }
  async function earlier() {
    if (busy || !entries.length || !snapshot.attempt) return
    const controller = new AbortController()
    request.current = controller
    setBusy(true)
    setError('')
    try {
      const result = await read<ActivitySnapshot>(
        `jobs/${id}/activity?attempt=${snapshot.attempt.number}&before=${entries[0].sequence}`,
        controller.signal,
      )
      if (controller.signal.aborted) return
      if (result.error) throw new Error(result.error)
      if (result.entries.length) {
        follow.current = true
        setPage(result)
      }
    } catch (e) {
      if (!controller.signal.aborted) setError(String(e))
    } finally {
      if (!controller.signal.aborted) setBusy(false)
    }
  }
  return (
    <section className="card">
      <div className="between mb-3 flex-wrap gap-2">
        <h2 className="mb-0">Activity timeline</h2>
        <div className="d-flex gap-2">
          {hasEarlier && (
            <button className="btn btn-outline-secondary btn-sm" disabled={busy} onClick={earlier}>
              Earlier activity
            </button>
          )}
          {(pinned || page) && (
            <button className="btn btn-outline-secondary btn-sm" onClick={jump}>
              Jump to latest
            </button>
          )}
        </div>
      </div>
      {error && (
        <p role="alert" className="text-danger-emphasis">
          {error}
        </p>
      )}
      {entries.length ? (
        <div
          className="activity-timeline"
          tabIndex={0}
          ref={view}
          aria-label="Activity timeline, times in UTC"
          onScroll={(event) => {
            if (page || !visible) return
            const el = event.currentTarget
            const atEnd = el.scrollHeight - el.scrollTop - el.clientHeight <= 12
            follow.current = atEnd
            if (!atEnd && !pinned) setPinned({ entries: latest, hasEarlier: snapshot.has_earlier })
            if (atEnd && pinned) setPinned(null)
          }}
        >
          <ol className="list-unstyled mb-0">
            {entries.map((entry) => (
              <TimelineEntry key={entry.sequence} entry={entry} />
            ))}
          </ol>
        </div>
      ) : (
        <p className="text-body-secondary mb-0">No activity events recorded yet.</p>
      )}
    </section>
  )
}

export function ActivityOverview({ job, snapshot }: { job: Details; snapshot: ActivitySnapshot }) {
  const attempt = snapshot.attempt
  if (!attempt) return null
  const statistics = job.execution?.attempts?.[attempt.number - 1]
  const tokens = statistics?.usage?.total_tokens
  const changes = snapshot.changes
  const running = attempt.status === 'running'
  return (
    <section className="card execution-overview">
      <div className="between mb-3 flex-wrap gap-2">
        <h2 className="mb-0">Execution overview</h2>
        <State value={attempt.status} />
      </div>
      <div className="row row-cols-2 row-cols-lg-4 g-3 activity-metrics mb-3">
        <div>
          <small>Elapsed time</small>
          <strong>
            {running || attempt.finished_at != null ? (
              <RunningTime start={attempt.started_at} end={attempt.finished_at} />
            ) : (
              duration(statistics?.duration_seconds)
            )}
          </strong>
        </div>
        <div>
          <small>Files changed</small>
          <strong>{changes ? (changes.count ?? `≥${changes.captured_count}`) : '—'}</strong>
        </div>
        <div>
          <small>Tokens used</small>
          <strong>{tokens != null ? tokens.toLocaleString() : '—'}</strong>
          {tokens != null && statistics?.usage_state !== 'complete' && <small>Partial</small>}
        </div>
        <div>
          <small>Model / reasoning</small>
          <strong className="activity-model">
            {statistics?.effective_model || statistics?.model || '—'}
          </strong>
          <small>{statistics?.effective_reasoning_effort || statistics?.reasoning_effort || '—'}</small>
        </div>
      </div>
      {snapshot.current && (
        <div className="activity-current">
          <small className="text-body-secondary">Current activity</small>
          <div className="d-flex align-items-baseline justify-content-between gap-2">
            <strong className="text-break">{snapshot.current.summary}</strong>
            {running && snapshot.current.started_at != null && (
              <span className="text-nowrap text-body-secondary">
                <RunningTime start={snapshot.current.started_at} />
              </span>
            )}
          </div>
          {running && (
            <small className="text-body-secondary">
              Last activity <RunningTime start={snapshot.current.updated_at} /> ago
            </small>
          )}
        </div>
      )}
    </section>
  )
}

export function ActivityPanel({
  id,
  job,
  resource,
  visible,
}: {
  id: number
  job: Details
  resource: { data?: ActivitySnapshot; error?: string }
  visible: boolean
}) {
  const snapshot = resource.data
  return (
    <>
      <Feedback resource={resource} />
      {snapshot && !snapshot.recorded && (
        <section className="card text-body-secondary">
          {job.state === 'running' || job.state === 'queued'
            ? 'Structured activity has not been recorded yet.'
            : 'Structured activity was not recorded for this job. Execution statistics and raw logs are available in their respective tabs.'}
        </section>
      )}
      {snapshot?.recorded && (
        <>
          {snapshot.attempt?.recording_incomplete && (
            <p className="alert alert-warning">
              Activity recording ended before the terminal event was captured. Showing the available
              activity for this attempt.
            </p>
          )}
          <ActivityOverview job={job} snapshot={snapshot} />
          {!!snapshot.attempt?.plan?.length && (
            <section className="card">
              <h2>Implementation plan</h2>
              <Plan steps={snapshot.attempt.plan} explanation={snapshot.attempt.plan_explanation} />
            </section>
          )}
          <Timeline key={snapshot.attempt?.number} id={id} snapshot={snapshot} visible={visible} />
        </>
      )}
    </>
  )
}

function ChangeFile({ file }: { file: ActivityFile }) {
  const [expanded, setExpanded] = useState(false)
  const icon =
    {
      created: 'plus-square',
      modified: 'pencil-square',
      deleted: 'dash-square',
      renamed: 'arrow-left-right',
    }[file.kind] || 'file-earmark'
  return (
    <details
      className="change-file"
      open={expanded}
      onToggle={(event) => setExpanded(event.currentTarget.open)}
    >
      <summary>
        <i
          className={
            'bi bi-' +
            icon +
            ' ' +
            (file.kind === 'created'
              ? 'text-success-emphasis'
              : file.kind === 'deleted'
                ? 'text-danger-emphasis'
                : 'accent')
          }
          aria-label={file.kind}
        />
        <span className="change-path">
          {file.old_path && <>{file.old_path} → </>}
          {file.path}
        </span>
        <span className="text-body-secondary small">{file.kind}</span>
        <Counts file={file} />
      </summary>
      {expanded && (
        <div className="mt-2">
          <Diff file={file} />
          {file.preexisting && (
            <p className="small text-body-secondary mb-0">
              {file.unchanged_since_start
                ? 'Already present when this attempt started.'
                : 'Includes changes present at the start of this attempt.'}
            </p>
          )}
        </div>
      )}
    </details>
  )
}

export function ChangesPanel({ id, attempt }: { id: number; attempt?: number }) {
  const resource = useResource<ChangeSet>(
    `jobs/${id}/changes${attempt ? '?attempt=' + attempt : ''}`,
    'job.changes.changed',
    id,
  )
  const data = resource.data
  const allCounts =
    data?.files.every((file) => file.additions != null && file.deletions != null) && !data.truncated
  return (
    <section className="card">
      <Feedback resource={resource} />
      {data?.error && (
        <p role="alert" className="text-danger-emphasis">
          {data.error}
        </p>
      )}
      {data && !data.recorded && (
        <p className="text-body-secondary mb-0">No job-specific checkout changes were captured.</p>
      )}
      {data?.recorded && (
        <>
          <div className="between mb-2 flex-wrap gap-2">
            <h2 className="mb-0">
              {data.source === 'codex'
                ? `${data.files.length} files reported by Codex`
                : `${data.count ?? `At least ${data.files.length}`} files changed`}
            </h2>
            {allCounts && (
              <Counts
                file={{
                  path: '',
                  kind: '',
                  diff: '',
                  additions: data.files.reduce((sum, file) => sum + file.additions!, 0),
                  deletions: data.files.reduce((sum, file) => sum + file.deletions!, 0),
                }}
              />
            )}
          </div>
          <p className="small text-body-secondary">
            Attempt {data.attempt} ·{' '}
            {data.source === 'codex'
              ? 'Reported operations'
              : data.final
                ? 'Final snapshot'
                : 'Last captured snapshot'}{' '}
            · {stamp(data.recorded_at)}
            {data.base_head && ` · Base ${data.base_head.slice(0, 7)}`}
          </p>
          {data.snapshot_error && <p className="alert alert-warning">{data.snapshot_error}</p>}
          {data.truncated && (
            <p className="alert alert-warning">Some changes or diffs exceed the capture limits.</p>
          )}
          {data.files.some((file) => file.preexisting) && (
            <p className="small text-body-secondary">
              Some checkout changes were present at the start of this attempt. Diffs are relative to its
              starting commit.
            </p>
          )}
          {!data.files.length && <p className="text-body-secondary mb-0">No file changes captured.</p>}
          {data.files.map((file) => (
            <ChangeFile key={file.path} file={file} />
          ))}
        </>
      )}
      {resource.error && (
        <button className="btn btn-link" onClick={() => invalidate('job.changes.changed')}>
          Refresh changes
        </button>
      )}
    </section>
  )
}
