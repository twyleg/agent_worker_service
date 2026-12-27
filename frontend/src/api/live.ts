import { useEffect, useState } from 'react'
import { authenticate, read } from './client'
interface Change {
  types: string[]
  job_ids?: number[]
  log_job_ids?: number[]
  activity_job_ids?: number[]
  changes_job_ids?: number[]
  heartbeat?: number
}
const listeners = new Set<(change: Change) => void>()
export function invalidate(...types: string[]) {
  dispatch({ types })
}
function dispatch(change: Change) {
  for (const receive of listeners) receive(change)
}
export function useConnection() {
  const [status, setStatus] = useState('Connecting…')
  useEffect(() => {
    let closed = false
    let socket: WebSocket | undefined
    let retry: number
    let delay = 500
    function reconnect() {
      if (closed) return
      setStatus('Disconnected · data may be outdated')
      retry = window.setTimeout(connect, delay * (0.8 + Math.random() * 0.2))
      delay = Math.min(delay * 2, 30000)
    }
    async function connect() {
      try {
        await authenticate()
        if (closed) return
        socket = new WebSocket(
          (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/api/v1/ws',
        )
        socket.onclose = reconnect
        socket.onmessage = (event) => {
          const change: Change = JSON.parse(event.data)
          if (change.types.includes('sync')) {
            delay = 500
            setStatus('Connected')
          }
          dispatch(change)
        }
      } catch {
        reconnect()
      }
    }
    connect()
    return () => {
      closed = true
      window.clearTimeout(retry)
      socket?.close()
    }
  }, [])
  return status
}
export function useHeartbeat() {
  const [time, setTime] = useState(0)
  useEffect(() => {
    function receive(change: Change) {
      if (change.heartbeat) setTime(change.heartbeat)
    }
    listeners.add(receive)
    return () => {
      listeners.delete(receive)
    }
  }, [])
  return time
}

// One in-flight read per mounted resource. A burst during a read schedules
// one trailing refresh. Navigation cancels both the read and its timer.
export function subscribe(
  topics: string,
  load: (signal: AbortSignal, current: () => boolean) => Promise<void>,
  jobId?: number,
) {
  const controller = new AbortController()
  const watched = topics.split(' ')
  let running = false
  let pending = false
  let timer: number | undefined
  async function run() {
    timer = undefined
    running = true
    pending = false
    try {
      await load(controller.signal, () => !pending && !controller.signal.aborted)
    } finally {
      running = false
      if (pending && !controller.signal.aborted) schedule()
    }
  }
  function schedule() {
    pending = true
    if (!running && timer === undefined) timer = window.setTimeout(run, 45)
  }
  function receive(change: Change) {
    for (const type of change.types) {
      if (type !== 'sync' && !watched.includes(type)) continue
      const ids =
        type === 'jobs.changed'
          ? change.job_ids
          : type === 'job.log.changed'
            ? change.log_job_ids
            : type === 'job.activity.changed'
              ? change.activity_job_ids
              : type === 'job.changes.changed'
                ? change.changes_job_ids
                : undefined
      if (jobId && ids && !ids.includes(jobId)) continue
      schedule()
      break
    }
  }
  listeners.add(receive)
  schedule()
  return () => {
    controller.abort()
    window.clearTimeout(timer)
    listeners.delete(receive)
  }
}
interface Resource<T> {
  path: string
  data?: T
  error?: string
}
export function useResource<T>(path: string, topics = '', jobId?: number) {
  const [result, set] = useState<Resource<T>>({ path })
  useEffect(() => {
    if (!path) return
    return subscribe(
      topics,
      async (signal, current) => {
        try {
          const data = await read<T>(path, signal)
          if (current()) set({ path, data })
        } catch (error) {
          if (current())
            set((previous) => ({
              path,
              data: previous.path === path ? previous.data : undefined,
              error: String(error),
            }))
        }
      },
      jobId,
    )
  }, [path, topics, jobId])
  return result.path === path ? result : { path }
}
