import { expect, type Page, type WebSocketRoute } from '@playwright/test'
import { resolve } from 'node:path'
import type {
  ActivitySnapshot,
  ActiveExecution,
  ChangeSet,
  ExecutionAttempt,
  Investigation,
  RecoveryStatus,
  ResourceUsage,
  Status,
  StorageUsage,
  Usage,
} from '../src/api/types'

const bundle = resolve('../agent_worker_service/resources/frontend')
export const commit = 'abcdef0123456789abcdef0123456789abcdef01'
export async function service(page: Page) {
  const sockets: WebSocketRoute[] = []
  const reads: string[] = []
  const writes: { path: string; body: unknown }[] = []
  const desired = {
    interval: 10,
    notification_overlap: 60,
    model: null,
    reasoning_effort: null,
    agent_id: null,
    repository_discovery_interval: 60,
    invitation_poll_interval: 60,
    invitation_manager_enabled: false,
    auto_accept_enabled: false,
    max_concurrent_jobs: 1,
    automatic_gc_enabled: true,
    gc_interval: 3600,
    checkout_retention_hours: 24,
    artifact_retention_hours: 24,
    low_disk_warning_gib: 5,
    minimum_free_space_gib: 2,
  }
  const config = {
    desired,
    effective: { ...desired },
    pending: false,
    identity: { manager: 'manager', developer: 'bot', allow_unrestricted: false },
  }
  const status = {
    paused: false,
    pause_pending: false,
    phase: 'idle',
    app_server: {
      state: 'starting',
      version: '0.180.0',
      last_error: '',
      uptime_seconds: 10,
      active_turns: [] as { thread_id: string; turn_id: string; job_id: number }[],
    },
    running: true,
    active_job: null as number | null,
    active: null as string | null,
    execution: {
      max_concurrent_jobs: 1,
      active_count: 0,
      available_slots: 1,
      active_jobs: [] as ActiveExecution[],
    },
    queue: { queued: 1 },
    errors: {} as Status['errors'],
    error_timestamps: {} as Status['error_timestamps'],
    recent_errors: [] as Status['recent_errors'],
    reconciliation: { pending: [] },
    rate_limit: { remaining: 40, limit: 50, reset: 1800000000 },
  }
  const repo = {
    name: 'example/project',
    github_id: 7,
    blacklisted: 0,
    state: 'ready',
    error: '',
    error_recorded_at: null as number | null,
    permissions: { push: true, admin: false },
    owner_login: 'example',
    ownership: 'external',
    branch_protection: 'enabled',
    reconciliation_status: 'never',
    reconciliation_log: '',
    reconciliation_error: '',
    recovery_status: null as RecoveryStatus | null,
    investigations: [] as Investigation[],
  }
  const job = {
    id: 1,
    title: '<script>unsafe</script>',
    issue: 9,
    repo: repo.name,
    issue_url: 'https://github.com/example/project/issues/9',
    kind: 'issue',
    state: 'queued',
    scheduling_reason: undefined as string | undefined,
    context: { comments: [{ body: '<img src=x>' }] },
    transitions: [],
    retryable: false,
    execution: null as null | { attempts?: ExecutionAttempt[]; totals?: unknown },
  }
  const resourceUsage: ResourceUsage = {
    cpu_percent: 25,
    memory: { used_bytes: 2 * 1024 ** 3, total_bytes: 8 * 1024 ** 3 },
    swap: { used_bytes: 0, total_bytes: 0 },
    disk: { used_bytes: 40 * 1024 ** 3, total_bytes: 100 * 1024 ** 3 },
  }
  const usage: Usage = {
    usage: { rateLimits: { primary: { usedPercent: 42, windowDurationMins: 300 } } },
  }
  const state = {
    status,
    config,
    job,
    repo,
    otherRepositories: [] as (typeof repo)[],
    otherJobs: new Map<number, { job: typeof job; activity: ActivitySnapshot }>(),
    resourceUsage,
    storage: null as StorageUsage | null,
    usage,
    total: 32,
    log: 'first\n'.repeat(200),
    cursor: '1',
    more: false,
    activity: {
      recorded: false,
      attempts: [],
      attempt: null,
      entries: [],
      cursor: '',
      reset: true,
      more: false,
      has_earlier: false,
      current: null,
      changes: null,
    } as ActivitySnapshot,
    changes: { recorded: false, files: [] } as ChangeSet,
  }
  await page.routeWebSocket('**/api/v1/ws', (socket) => {
    sockets.push(socket)
    socket.send(JSON.stringify({ types: ['sync'] }))
  })
  await page.route('**/*', async (route) => {
    const req = route.request()
    const url = new URL(req.url())
    if (url.origin !== 'http://localhost:8765') return route.abort()
    if (url.pathname.startsWith('/static/'))
      return route.fulfill({ path: resolve(bundle, url.pathname.slice(8)) })
    if (!url.pathname.startsWith('/api/v1/'))
      return route.fulfill({ path: resolve(bundle, 'index.html') })
    const path = url.pathname.slice(8)
    if (req.method() !== 'GET') {
      expect(req.headers()['x-csrf-token']).toBe('current-token')
      const body = req.postDataJSON()
      writes.push({ path: path + url.search, body })
      if (path === 'worker') {
        status.paused = body.paused && status.execution.active_count === 0
        status.pause_pending = body.paused && status.execution.active_count > 0
      }
      if (path === 'storage/preview' && state.storage) {
        state.storage.operation = { trigger: 'preview', phase: 'requested', scanned_checkouts: 0 }
      }
      if (path === 'storage/cleanup' && state.storage) {
        state.storage.operation = { trigger: 'manual', phase: 'requested', scanned_checkouts: 0 }
        state.storage.preview = null
      }
      if (path === 'config') {
        Object.assign(desired, body)
        config.pending = true
      }
      if (path.endsWith('/monitoring')) repo.blacklisted = body.enabled ? 0 : 1
      return route.fulfill({ json: path === 'config' ? config : {} })
    }
    reads.push(path + url.search)
    const jobRoute = path.match(/^jobs\/(\d+)(?:\/(activity))?$/)
    if (jobRoute && Number(jobRoute[1]) !== job.id) {
      const other = state.otherJobs.get(Number(jobRoute[1]))
      if (other) return route.fulfill({ json: jobRoute[2] ? other.activity : other.job })
    }
    if (path === 'jobs/1/activity') {
      const { activity } = state
      const cursor = url.searchParams.get('cursor') || ''
      const before = Number(url.searchParams.get('before'))
      const limit = Number(url.searchParams.get('limit') ?? 30)
      const [attempt, revision] = cursor.split(':').map(Number)
      const reset = !before && (!cursor || attempt !== activity.attempt?.number)
      let entries = activity.entries
      if (before) entries = entries.filter((entry) => entry.sequence < before).slice(-limit)
      else if (!reset && cursor) entries = entries.filter((entry) => entry.revision > revision)
      else entries = limit ? entries.slice(-limit) : []
      return route.fulfill({
        json: {
          ...activity,
          entries,
          reset,
          has_earlier: entries.length > 0 && activity.entries[0].sequence < entries[0].sequence,
        },
      })
    }
    const responses: Record<string, unknown> = {
      session: { csrf: 'current-token' },
      version: { version: '1.0', commit, build_time: '2026-12-27T15:56:28Z' },
      status,
      config,
      repositories: [repo, ...state.otherRepositories],
      jobs: {
        items: state.total ? [job, ...Array.from(state.otherJobs.values(), ({ job }) => job)] : [],
        offset: Number(url.searchParams.get('offset')),
        limit: 30,
        total: state.total,
      },
      'jobs/1': job,
      'jobs/1/changes': state.changes,
      'jobs/1/logs/stream': {
        log: state.log,
        more: state.more,
        cursor: state.cursor,
        reset: !url.searchParams.get('cursor'),
      },
      usage: state.usage,
      'resource-usage': state.resourceUsage,
      storage: state.storage,
      models: { models: ['model-a'] },
      invitations: { trusted: [], invitations: [] },
    }
    if (!(path in responses)) return route.fulfill({ status: 404, json: { detail: 'Job not found' } })
    return route.fulfill({ json: responses[path] })
  })
  return {
    state,
    reads,
    writes,
    sockets,
    send: (...types: string[]) => sockets.at(-1)!.send(JSON.stringify({ types })),
  }
}
