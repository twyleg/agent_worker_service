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
  max_concurrent_jobs: number
  automatic_gc_enabled: boolean
  gc_interval: number
  checkout_retention_hours: number
  artifact_retention_hours: number
  low_disk_warning_gib: number
  minimum_free_space_gib: number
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
export interface Investigation {
  kind: 'issue' | 'pull' | 'closure'
  number: number
  blocking: boolean
  error: string | null
}
export type RecoveryStatus =
  'requested' | 'waiting' | 'resetting' | 'reconciling' | 'completed' | 'failed'

export interface Repository extends ResultInfo {
  github_id: number | null
  name_reused: boolean
  state: string
  error: string
  error_recorded_at: number | null
  visibility: string | null
  permissions: Record<string, boolean> | null
  ownership: 'agent' | 'external' | 'unknown'
  owner_login: string | null
  branch_protection: 'enabled' | 'missing' | 'unknown'
  blacklisted: number
  unrestricted: number
  discovered_at: number | null
  last_reconciliation: number | null
  reconciliation_status: string
  reconciliation_started: number | null
  reconciliation_error: string
  reconciliation_log: string
  recovery_status: RecoveryStatus | null
  investigations: Investigation[]
}
export interface ActiveExecution {
  job_id: number
  repository: string
  issue: number
  kind: 'issue' | 'review'
  title: string
  started_at: number
  state: string
  phase: 'preparing' | 'executing' | 'publishing' | 'publication cooldown'
  model: string | null
  reasoning_effort: string | null
  current_activity: string | null
}
export interface Status {
  phase: string
  paused: boolean
  pause_pending: boolean
  poll_requested: boolean
  running: boolean
  active_job: number | null
  active: string | null
  execution: {
    max_concurrent_jobs: number
    active_count: number
    available_slots: number
    active_jobs: ActiveExecution[]
  }
  queue: Record<string, number>
  errors: Record<string, string>
  error_timestamps: Record<string, number | null>
  recent_errors: { id: number; error: string; event_id: number | null; recorded_at: number | null }[]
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
export interface CapacityUsage {
  used_bytes: number
  total_bytes: number
}
export interface ResourceUsage {
  cpu_percent: number | null
  memory: CapacityUsage | null
  swap: CapacityUsage | null
  disk: CapacityUsage | null
}
export interface Job {
  id: number
  repo: string
  issue: number
  title: string
  kind: string
  state: string
  scheduling_reason?: string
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
export interface ExecutionAttempt {
  thread_id?: string
  turn_id?: string
  model?: string
  reasoning_effort?: string
  requested_model?: string | null
  requested_reasoning_effort?: string | null
  effective_model?: string
  effective_reasoning_effort?: string
  conversation_recovery?: string
  started_at?: string
  finished_at?: string
  duration_seconds?: number
  state?: string
  usage_state?: string
  usage?: Record<string, number> | null
  account_changes?: Record<string, Record<string, number | null>>
}
export interface Details extends Job {
  retryable: boolean
  error: string
  context: { comments?: { user?: { login: string }; body: string }[] }
  transitions: { recorded_at: number; state: string; error: string }[]
  execution: null | {
    configuration?: { model: Option; reasoning_effort: Option; error?: string }
    attempts?: ExecutionAttempt[]
    totals: {
      duration_seconds: number | null
      duration_state: string
      tokens: Record<string, { value: number | null; state: string }>
    }
  }
}
export interface PlanStep {
  step: string
  status: 'pending' | 'in_progress' | 'completed'
}
export interface ActivityAttempt {
  number: number
  thread_id: string | null
  turn_id: string | null
  started_at: number
  finished_at: number | null
  status: string
  last_activity_at?: number
  recording_incomplete?: boolean
  plan?: PlanStep[] | null
  plan_explanation?: string
}
export interface ActivityFile {
  path: string
  old_path?: string | null
  kind: string
  diff: string
  additions?: number | null
  deletions?: number | null
  truncated?: boolean
  binary?: boolean
  preexisting?: boolean
  unchanged_since_start?: boolean
}
export interface ActivityEntry {
  id: string
  sequence: number
  revision: number
  attempt: number
  thread_id: string | null
  turn_id: string | null
  type: 'message' | 'command' | 'file' | 'tool' | 'plan' | 'warning' | 'error' | 'lifecycle'
  summary: string
  status: string
  started_at: number | null
  completed_at: number | null
  details: {
    text?: string
    preview?: string
    phase?: string
    command?: string
    cwd?: string
    output?: string
    exit_code?: number
    duration_seconds?: number
    files?: ActivityFile[]
    files_truncated?: boolean
    tool?: string
    server?: string
    arguments?: string
    query?: string
    operation?: string
    progress?: string
    error?: string
    message?: string
    plan?: PlanStep[]
    explanation?: string
  }
}
export interface ChangeSummary {
  attempt: number
  count: number | null
  captured_count: number
  truncated: boolean
  final: boolean
  recorded_at: number
  base_head: string
  baseline_known: boolean
  snapshot_error?: string
}
export interface ChangeSet extends Partial<ChangeSummary> {
  recorded: boolean
  files: ActivityFile[]
  error?: string
  source?: 'codex'
}
export interface ActivitySnapshot {
  recorded: boolean
  attempts: ActivityAttempt[]
  attempt: ActivityAttempt | null
  entries: ActivityEntry[]
  cursor: string
  reset: boolean
  more: boolean
  has_earlier: boolean
  current: { summary: string; started_at: number | null; updated_at: number } | null
  changes: ChangeSummary | null
  error?: string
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

export interface FilesystemUsage {
  total_bytes: number
  used_bytes: number
  available_bytes: number
  utilization: number
}

export interface CleanupSummary {
  trigger: string
  finished_at: number
  checkout_bytes: number
  protected_bytes: number
  protected_checkouts: number
  eligible_checkouts: number
  eligible_artifacts: number
  reclaimable_checkout_bytes: number
  reclaimable_artifact_bytes: number
  removed_checkouts: number
  removed_artifacts: number
  estimated_reclaimed_bytes: number
  available_bytes: number | null
  state_available_bytes: number | null
  interrupted: boolean
  skipped_targets: number
  errors: number
  reasons: Record<string, number>
  diagnostics: string[]
}

export interface CleanupPreview extends CleanupSummary {
  id: string
  bypass_retention: boolean
}

export interface StorageUsage {
  checkout: FilesystemUsage | null
  state: FilesystemUsage | null
  state_separate: boolean
  level: 'normal' | 'warning' | 'critical' | 'unavailable'
  limiting_filesystem: string
  execution_blocker: string | null
  warning_bytes: number
  minimum_bytes: number
  inventory: CleanupSummary | null
  last_result: CleanupSummary | null
  preview: CleanupPreview | null
  operation: {
    trigger: string
    phase: 'requested' | 'running'
    checkout?: string
    scanned_checkouts: number
    removed_checkouts?: number
    removed_artifacts?: number
  } | null
}
