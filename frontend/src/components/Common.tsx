import { useState, useEffect, type ReactNode } from 'react'
import { write } from '../api/client'
import { invalidate } from '../api/live'
const localDate = new Intl.DateTimeFormat('de-DE', {
  day: '2-digit',
  month: '2-digit',
  year: 'numeric',
})
const localTime = new Intl.DateTimeFormat('de-DE', {
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hourCycle: 'h23',
})

export function timestampDate(value?: number | string | null) {
  if (!value || (typeof value === 'number' && value <= 0)) return undefined
  const date = new Date(typeof value === 'number' ? value * 1000 : value)
  return Number.isFinite(date.getTime()) ? date : undefined
}

export function stamp(value?: number | string | null, fallback = '—') {
  const date = timestampDate(value)
  return date ? localDate.format(date) + ' ' + localTime.format(date) : fallback
}

export function clockTime(date?: Date) {
  return date ? localTime.format(date) : '—'
}
export function Elapsed({ start }: { start: number | null }) {
  const [now, set] = useState(Date.now)
  useEffect(() => {
    if (!start) return
    const timer = setInterval(() => set(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [start])
  return start ? Math.max(0, Math.floor(now / 1000 - start)) + ' seconds' : '—'
}
export function Feedback({ resource }: { resource: { data?: unknown; error?: string } }) {
  if (resource.error)
    return (
      <div role="alert" className="alert alert-danger">
        {resource.error} · Data may be outdated.{' '}
        <button type="button" className="btn btn-link" onClick={() => invalidate('sync')}>
          Retry
        </button>
      </div>
    )
  return resource.data === undefined ? <p role="status">Loading…</p> : null
}
export function Heading({
  title,
  subtitle,
  children,
}: {
  title: string
  subtitle?: string
  children?: ReactNode
}) {
  return (
    <div className="between mb-4">
      <div>
        <h1>{title}</h1>
        {subtitle && <p className="mt-1 mb-1">{subtitle}</p>}
      </div>
      <div className="d-flex flex-wrap gap-2">{children}</div>
    </div>
  )
}
export function State({ value, children }: { value: string; children?: ReactNode }) {
  return <span className={'badge ' + value}>{children || value}</span>
}
export function useAction() {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function run(action: () => Promise<unknown>) {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      await action()
    } catch (e) {
      setError(String(e))
    } finally {
      setBusy(false)
    }
  }
  return {
    run,
    busy,
    error: error && (
      <div role="alert" className="text-danger-emphasis">
        {error}
      </div>
    ),
  }
}
interface ActionProps {
  onSuccess?: () => void
  path: string
  topic: string
  body?: unknown
  method?: 'PATCH' | 'DELETE'
  disabled?: boolean
  secondary?: boolean
  children: ReactNode
}
export function Action({
  onSuccess,
  path,
  topic,
  body,
  method,
  disabled,
  secondary,
  children,
}: ActionProps) {
  const { busy, run, error } = useAction()
  return (
    <div>
      <button
        className={'btn ' + (secondary ? 'btn-outline-secondary' : 'btn-primary')}
        disabled={busy || disabled}
        onClick={() =>
          run(async () => {
            await write(path, body, method)
            onSuccess?.()
            invalidate(topic)
          })
        }
      >
        {children}
      </button>
      {error}
    </div>
  )
}
