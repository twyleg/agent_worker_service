import { useEffect } from 'react'
import { invalidate, useResource } from '../api/live'
import type { Usage } from '../api/types'
import { Feedback, stamp } from './Common'

const windows = [
  { minutes: 300, label: '5-hour', shortLabel: '5h' },
  { minutes: 10080, label: 'Weekly', shortLabel: 'Weekly' },
]

export function useCodexUsage() {
  const resource = useResource<Usage>('usage', 'usage.refresh')
  useEffect(() => {
    const timer = setInterval(() => invalidate('usage.refresh'), 60000)
    return () => clearInterval(timer)
  }, [])
  return resource
}

export type UsageResource = ReturnType<typeof useCodexUsage>

function usageBuckets(usage?: Usage['usage']) {
  const buckets = usage?.rateLimitsByLimitId ?? {}
  const fallback = usage?.rateLimits
  if (!Object.keys(buckets).length && fallback) return { [fallback.limitId || 'codex']: fallback }
  return buckets
}

function usageWindows(bucket?: NonNullable<Usage['usage']>['rateLimits']) {
  return windows.map((window) => {
    const limit = [bucket?.primary, bucket?.secondary].find(
      (limit) => limit?.windowDurationMins === window.minutes,
    )
    return { ...window, percent: limit?.usedPercent, resetsAt: limit?.resetsAt }
  })
}

export function CodexUsageSummary({ resource }: { resource: UsageResource }) {
  const usage = resource.data?.usage
  const buckets = usageBuckets(usage)
  const reported = Object.values(buckets)
  const bucket = buckets.codex ?? usage?.rateLimits ?? (reported.length === 1 ? reported[0] : undefined)
  return (
    <small className="header-usage d-flex gap-2" role="group" aria-label="Codex usage">
      {usageWindows(bucket).map(({ label, shortLabel, percent, minutes }) => {
        const available = Number.isFinite(percent)
        if (minutes === 300 && !available) return null
        const description = label + ' Codex usage' + (available ? '' : ' unavailable')
        return (
          <span key={minutes} title={description}>
            {shortLabel} <strong>{available ? percent + '%' : '—'}</strong>
          </span>
        )
      })}
    </small>
  )
}

export function CodexUsagePanel({ resource }: { resource: UsageResource }) {
  return (
    <section className="card">
      <h2>Codex usage</h2>
      <Feedback resource={resource} />
      {resource.data?.error && <p className="alert alert-warning">{resource.data.error}</p>}
      {Object.entries(usageBuckets(resource.data?.usage)).map(
        ([id, bucket]) =>
          bucket && (
            <div key={id}>
              <h3>{bucket.limitName || id}</h3>
              <div className="row g-3">
                {usageWindows(bucket).map(({ minutes, label, percent, resetsAt }) => (
                  <div key={minutes} className="col-md-6">
                    <div className="between">
                      <strong>{label} limit</strong>
                      {Number.isFinite(percent) ? percent + '% used' : 'Usage unavailable'}
                    </div>
                    {Number.isFinite(percent) && (
                      <progress aria-label={id + ' ' + label + ' usage'} value={percent} max="100" />
                    )}
                    <small>Next reset {stamp(resetsAt, 'unavailable')}</small>
                  </div>
                ))}
              </div>
            </div>
          ),
      )}
    </section>
  )
}
