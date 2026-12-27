import { Fragment, useState } from 'react'
import type { Details, ExecutionAttempt } from '../api/types'
import { stamp, State } from './Common'
import { RunningTime } from './Activity'

function date(value?: string) {
  const seconds = value ? Date.parse(value) / 1000 : NaN
  return Number.isFinite(seconds) ? stamp(seconds) : '—'
}
const tokenLabels: Record<string, string> = {
  input_tokens: 'Input tokens',
  cached_input_tokens: 'Cached input tokens',
  cache_write_input_tokens: 'Cache write input tokens',
  output_tokens: 'Output tokens',
  reasoning_output_tokens: 'Reasoning output tokens',
  total_tokens: 'Total tokens',
}

function Attempt({
  attempt,
  index,
  latest,
}: {
  attempt: ExecutionAttempt
  index: number
  latest: boolean
}) {
  const [expanded, setExpanded] = useState(latest)
  const started = attempt.started_at ? Date.parse(attempt.started_at) / 1000 : NaN
  return (
    <details
      className="card"
      open={expanded}
      onToggle={(event) => setExpanded(event.currentTarget.open)}
    >
      <summary>
        Attempt {index + 1} {attempt.state && <State value={attempt.state} />}
      </summary>
      <dl className="mt-3">
        <dt>Requested model</dt>
        <dd>{attempt.requested_model || attempt.model || 'Codex default'}</dd>
        <dt>Effective model</dt>
        <dd>{attempt.effective_model || 'Unknown'}</dd>
        <dt>Requested reasoning effort</dt>
        <dd>{attempt.requested_reasoning_effort || attempt.reasoning_effort || 'Codex default'}</dd>
        <dt>Effective reasoning effort</dt>
        <dd>{attempt.effective_reasoning_effort || 'Unknown'}</dd>
        <dt>Started</dt>
        <dd>{date(attempt.started_at)}</dd>
        <dt>Finished</dt>
        <dd>{date(attempt.finished_at)}</dd>
        <dt>Duration</dt>
        <dd>
          {attempt.duration_seconds != null ? (
            `${attempt.duration_seconds.toFixed(1)} seconds`
          ) : attempt.state === 'running' && Number.isFinite(started) ? (
            <>
              <RunningTime start={started} /> elapsed
            </>
          ) : (
            '—'
          )}
        </dd>
        <dt>Token usage</dt>
        <dd>{attempt.usage_state || 'Unknown'}</dd>
        {Object.entries(tokenLabels).map(([field, label]) => (
          <Fragment key={field}>
            <dt>{label}</dt>
            <dd>{attempt.usage?.[field]?.toLocaleString() ?? '—'}</dd>
          </Fragment>
        ))}
        {attempt.thread_id && (
          <>
            <dt>Codex thread</dt>
            <dd className="text-break">{attempt.thread_id}</dd>
          </>
        )}
        {attempt.turn_id && (
          <>
            <dt>Codex turn</dt>
            <dd className="text-break">{attempt.turn_id}</dd>
          </>
        )}
        {attempt.conversation_recovery && (
          <>
            <dt>Conversation</dt>
            <dd>{attempt.conversation_recovery}</dd>
          </>
        )}
      </dl>
    </details>
  )
}

export function Statistics({ job }: { job: Details }) {
  const totals = job.execution?.totals
  const attempts = job.execution?.attempts || []
  return (
    <>
      <section className="card">
        <h2>Execution statistics</h2>
        {totals ? (
          <dl>
            <dt>Duration</dt>
            <dd>
              {totals.duration_seconds ?? '—'} seconds ({totals.duration_state})
            </dd>
            {Object.entries(totals.tokens).map(([key, count]) => (
              <Fragment key={key}>
                <dt>{tokenLabels[key] || key.replaceAll('_', ' ')}</dt>
                <dd>
                  {count.value?.toLocaleString() ?? '—'} ({count.state})
                </dd>
              </Fragment>
            ))}
          </dl>
        ) : (
          <p className="text-body-secondary mb-0">No execution statistics recorded.</p>
        )}
      </section>
      {attempts.map((attempt, index) => (
        <Attempt key={index} attempt={attempt} index={index} latest={index === attempts.length - 1} />
      ))}
      {attempts.some((attempt) => !!attempt.account_changes) && (
        <section className="card">
          <h2>Observed account usage</h2>
          <p className="small text-body-secondary">
            Account-wide rate-limit changes during execution. These values include other account
            activity.
          </p>
          <dl>
            {attempts.map((attempt, index) =>
              Object.entries(attempt.account_changes || {}).map(([bucket, windows]) =>
                Object.entries(windows).map(([minutes, change]) => (
                  <Fragment key={`${index}:${bucket}:${minutes}`}>
                    <dt>
                      Attempt {index + 1} · {bucket} ·{' '}
                      {minutes === '300' ? '5-hour' : minutes === '10080' ? 'Weekly' : `${minutes} min`}
                    </dt>
                    <dd>{change == null ? 'Unavailable' : `+${change} percentage points`}</dd>
                  </Fragment>
                )),
              ),
            )}
          </dl>
        </section>
      )}
    </>
  )
}
