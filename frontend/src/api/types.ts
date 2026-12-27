export interface Settings {
  interval: number
  notification_overlap: number
  repository_discovery_interval: number
  invitation_poll_interval: number
  invitation_manager_enabled: boolean
  auto_accept_enabled: boolean
  agent_id: string | null
  model: string | null
  reasoning_effort: string | null
}
export interface Config {
  identity: { manager: string; developer: string; allow_unrestricted: boolean }
  desired: Settings
  effective: Settings | null
  pending: boolean
}
interface ResultInfo {
  name: string
  reconciliation_finished: number | null
  reconciliation_result: string | null
  reconciliation_result_error: string
}
export interface Repository extends ResultInfo {
  github_id: number | null
  name_reused: boolean
  state: string
  error: string
  visibility: string | null
  permissions: Record<string, boolean> | null
  blacklisted: number
  unrestricted: number
  discovered_at: number | null
  last_reconciliation: number | null
  reconciliation_status: string
  reconciliation_started: number | null
  reconciliation_error: string
  reconciliation_log: string
}
export interface Status {
  phase: string
  paused: boolean
  pause_pending: boolean
  poll_requested: boolean
  running: boolean
  active_job: number | null
  active: string | null
  queue: Record<string, number>
  errors: Record<string, string>
  recent_errors: { id: number; error: string }[]
  heartbeat: number | null
  last_poll: number | null
  next_poll: number | null
  next_responsibility: number | null
  next_notification: number | null
  last_repository_discovery: number | null
  reconciliation: {
    current: string | null
    started: number | null
    pending: string[]
    latest: ResultInfo | null
  }
  reconciliation_operation: string | null
  reconciliation_repository: string | null
  rate_limited_until: number
  app_server?: {
    state: string
    version: string | null
    last_error: string
    uptime_seconds: number | null
    started_at?: number | null
    active_turns: { thread_id: string; turn_id: string | null; job_id: number | null }[]
  }
  rate_limit?: { remaining: number; limit: number; reset: number } | null
}
interface WindowLimit {
  usedPercent: number
  resetsAt?: number
  windowDurationMins: number
}
interface Bucket {
  limitName?: string
  limitId?: string
  primary?: WindowLimit
  secondary?: WindowLimit
}
export interface Usage {
  error?: string
  usage?: { rateLimits?: Bucket; rateLimitsByLimitId?: Record<string, Bucket> }
}
export interface Job {
  id: number
  repo: string
  issue: number
  title: string
  kind: string
  state: string
  issue_url: string | null
  pull_url: string | null
}
export interface History {
  items: Job[]
  total: number
  offset: number
  limit: number
}
interface Option {
  value: string | null
  requested: string[]
  source: string
}
export interface Details extends Job {
  retryable: boolean
  error: string
  context: { comments?: { user?: { login: string }; body: string }[] }
  transitions: { recorded_at: number; state: string; error: string }[]
  execution: null | {
    configuration?: { model: Option; reasoning_effort: Option; error?: string }
    attempts?: {
      thread_id?: string
      turn_id?: string
      effective_model?: string
      effective_reasoning_effort?: string
      conversation_recovery?: string
    }[]
    totals: {
      duration_seconds: number | null
      duration_state: string
      tokens: Record<string, { value: number | null; state: string }>
    }
  }
}
export interface Chunk {
  cursor: string
  more: boolean
  log: string
  reset: boolean
}
export interface Invitations {
  trusted: { id: number; login: string }[]
  invitations: {
    id: number
    repository: string
    inviter: string | null
    inviter_id: number | null
    permission: string | null
    created_at: string | null
    trusted: boolean
    state: string
    automatic: number | null
    processed_at: number | null
    error: string
  }[]
}
export interface Ref {
  ref: string
  sha: string
}
export interface Slot {
  slot: string
  version: string
  commit: string | null
  selection?: string
}
export interface Software {
  running: { version: string; commit: string | null; ref: string | null; official_source: boolean }
  available: boolean
  reason: string
  install_available?: boolean
  install_reason?: string
  rollback_available?: boolean
  rollback_reason?: string
  active: Slot | null
  previous: Slot | null
  helper?: string
  transaction?: { stage?: string; updated_at?: number; target?: Partial<Ref>; error?: string }
}
