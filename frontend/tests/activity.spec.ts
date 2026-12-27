import { test, expect } from '@playwright/test'
import { resolve } from 'node:path'
import type { ActivityEntry, ActivitySnapshot, ChangeSet } from '../src/api/types'
import { service } from './service'

test.use({ timezoneId: 'America/Los_Angeles' })

function fixture(state: Awaited<ReturnType<typeof service>>['state']) {
  const start = Date.now() / 1000 - 272
  const scope = { attempt: 1, thread_id: 'thread-activity', turn_id: 'turn-activity' }
  const base = (sequence: number, entry: Partial<ActivityEntry>): ActivityEntry => ({
    id: 'item-' + sequence,
    sequence,
    revision: sequence,
    ...scope,
    type: 'lifecycle',
    summary: 'Execution started',
    status: 'completed',
    started_at: start + sequence * 12,
    completed_at: start + sequence * 12 + 2,
    details: {},
    ...entry,
  })
  const entries = [
    base(1, {}),
    base(2, {
      type: 'message',
      summary: 'Agent message',
      details: {
        text: 'I inspected the **persistent Codex client**. The execution event stream already contains the information needed for the activity view.',
      },
    }),
    base(3, {
      type: 'command',
      summary: 'rg -n "record_event" agent_worker_service/',
      details: {
        command: 'rg -n "record_event" agent_worker_service/',
        cwd: '/checkout/project',
        exit_code: 0,
        duration_seconds: 0.12,
        output: 'agent_worker_service/codex_conversation.py:679:    def record_event(self, event):\n',
      },
    }),
    base(4, {
      type: 'file',
      summary: 'Created activity.py',
      details: {
        files: [
          {
            path: 'agent_worker_service/activity.py',
            kind: 'created',
            diff: '@@ -0,0 +1,2 @@\n+class ActivityRecorder:\n+    pass',
            additions: 2,
            deletions: 0,
          },
        ],
      },
    }),
    base(5, {
      type: 'tool',
      summary: 'GitHub · repository information',
      details: {
        tool: 'repository information',
        server: 'GitHub',
        arguments: '{"repository":"example/project"}',
        output: 'Repository verified',
        duration_seconds: 0.36,
      },
    }),
    base(6, {
      type: 'message',
      summary: 'Agent message',
      details: {
        text: 'The activity recorder now persists stable item IDs and streams updates into the same row. I am running the integration tests.',
      },
    }),
    base(7, {
      type: 'command',
      summary: 'pytest tests/test_activity.py',
      status: 'running',
      started_at: Date.now() / 1000 - 34,
      completed_at: null,
      details: {
        command: 'pytest tests/test_activity.py',
        cwd: '/checkout/project',
        output: 'collecting tests…\n',
      },
    }),
  ]
  const attempt = {
    number: 1,
    ...scope,
    thread_id: scope.thread_id,
    turn_id: scope.turn_id,
    started_at: start,
    finished_at: null,
    status: 'running',
    last_activity_at: start + 238,
    plan: [
      { step: 'Inspect existing App Server integration', status: 'completed' },
      { step: 'Persist normalized execution activity', status: 'completed' },
      { step: 'Integrate and verify the React views', status: 'in_progress' },
      { step: 'Update documentation', status: 'pending' },
    ],
  } satisfies ActivitySnapshot['attempt']
  const changes = {
    attempt: 1,
    count: 3,
    captured_count: 3,
    truncated: false,
    final: false,
    recorded_at: start + 236,
    base_head: 'a'.repeat(40),
    baseline_known: true,
  }
  state.activity = {
    recorded: true,
    attempts: [attempt],
    attempt,
    entries,
    cursor: '1:7',
    reset: true,
    more: false,
    has_earlier: false,
    current: {
      summary: 'Running pytest tests/test_activity.py',
      started_at: start + 238,
      updated_at: start + 238,
    },
    changes,
  }
  state.changes = {
    recorded: true,
    ...changes,
    files: [
      {
        path: 'agent_worker_service/activity.py',
        kind: 'created',
        additions: 184,
        deletions: 0,
        diff: 'diff --git a/agent_worker_service/activity.py b/agent_worker_service/activity.py\nnew file mode 100644\n--- /dev/null\n+++ b/agent_worker_service/activity.py\n@@ -0,0 +1,4 @@\n+class ActivityRecorder:\n+    def record(self, event):\n+        self.store.update(event)\n+        self.notify()',
      },
      {
        path: 'agent_worker_service/codex_conversation.py',
        kind: 'modified',
        additions: 42,
        deletions: 12,
        diff: '@@ -679,3 +679,4 @@\n-    self.log.event(event)\n+    self.record_activity(event)\n+    self.log.event(event)',
      },
      {
        path: 'tests/test_activity.py',
        kind: 'created',
        additions: 87,
        deletions: 0,
        diff: '@@ -0,0 +1 @@\n+def test_activity(): ...',
      },
    ],
  } satisfies ChangeSet
  state.job.title = 'Structured Codex execution activity and live visualization'
  state.job.state = 'running'
  Object.assign(state.job, {
    execution: {
      configuration: {
        model: { value: 'gpt-6.2-sol', requested: [], source: 'Default' },
        reasoning_effort: { value: 'high', requested: [], source: 'GitHub label' },
      },
      attempts: [
        {
          ...scope,
          model: 'gpt-6.2-sol',
          reasoning_effort: 'high',
          effective_model: 'gpt-6.2-sol',
          effective_reasoning_effort: 'high',
          state: 'running',
          started_at: new Date(start * 1000).toISOString(),
          usage_state: 'partial',
          usage: {
            input_tokens: 20000,
            cached_input_tokens: 18000,
            output_tokens: 4800,
            reasoning_output_tokens: 1500,
            total_tokens: 24800,
          },
          account_changes: { codex: { '300': null, '10080': 1 } },
        },
      ],
      totals: {
        duration_seconds: null,
        duration_state: 'unknown',
        tokens: {
          input_tokens: { value: 20000, state: 'partial' },
          cached_input_tokens: { value: 18000, state: 'partial' },
          output_tokens: { value: 4800, state: 'partial' },
          total_tokens: { value: 24800, state: 'partial' },
        },
      },
    },
  })
  state.status.active_job = 1
  state.status.active = 'example/project #9'
  state.status.execution = {
    max_concurrent_jobs: 1,
    active_count: 1,
    available_slots: 0,
    active_jobs: [
      {
        job_id: 1,
        repository: 'example/project',
        issue: 9,
        kind: 'issue',
        title: state.job.title,
        started_at: start,
        state: 'running',
        phase: 'executing',
        model: 'gpt-6.2-sol',
        reasoning_effort: 'high',
        current_activity: state.activity.current?.summary ?? null,
      },
    ],
  }
  state.status.phase = 'job execution'
  state.status.app_server.state = 'connected'
  return base
}

test('structured activity, incremental updates, tabs, reconnect and dashboard', async ({ page }) => {
  const { state, reads, sockets, send } = await service(page)
  const base = fixture(state)
  const completed = '2026-12-27T02:03:04.000Z'
  state.activity.entries[0].started_at = null
  state.activity.entries[0].completed_at = Date.parse(completed) / 1000
  await page.goto('/jobs/1')
  await expect(page.getByRole('tab', { name: 'Activity' })).toHaveAttribute('aria-selected', 'true')
  await expect(page.getByRole('heading', { name: 'Implementation plan' })).toBeVisible()
  await expect(page.getByText('persistent Codex client', { exact: true })).toBeVisible()
  await expect(page.getByRole('tabpanel', { name: 'Activity' }).getByText('24,800')).toBeVisible()
  await expect(page.getByText('Running pytest tests/test_activity.py', { exact: true })).toBeVisible()
  const time = page.locator(`time[datetime="${completed}"]`)
  await expect(time).toHaveText('18:03:04')
  await expect(time).toHaveAttribute('title', '26.12.2026 18:03:04')
  const command = page.locator('.activity-entry').filter({ hasText: 'pytest tests/test_activity.py' })
  await command.locator('summary').click()
  await expect(command.getByText('collecting tests…')).toBeVisible()
  const activityReads = reads.filter((path) => path.startsWith('jobs/1/activity')).length
  sockets[0].send(JSON.stringify({ types: ['job.activity.changed'], activity_job_ids: [2] }))
  await page.waitForTimeout(100)
  expect(reads.filter((path) => path.startsWith('jobs/1/activity'))).toHaveLength(activityReads)
  state.activity.entries[6] = {
    ...state.activity.entries[6],
    revision: 8,
    details: { ...state.activity.entries[6].details, output: 'collecting tests…\n8 passed\n' },
    status: 'completed',
  }
  state.activity.entries.push(
    base(8, {
      revision: 9,
      type: 'message',
      summary: 'Agent message',
      status: 'running',
      details: { text: 'Safe **progress**\n', preview: 'More work ' },
    }),
  )
  state.activity.attempt!.plan![2].status = 'completed'
  state.activity.cursor = '1:9'
  send('job.activity.changed')
  await expect(command).toHaveAttribute('open', '')
  await expect(command.getByText('8 passed', { exact: false })).toBeVisible()
  await expect(page.getByText('progress', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Earlier activity' })).toHaveCount(0)
  await expect(page.locator('.plan-active')).toHaveCount(0)
  expect(reads.some((path) => path.includes('cursor=1%3A7'))).toBeTruthy()
  await page.getByRole('tab', { name: 'Changes' }).click()
  await expect(page.getByRole('heading', { name: '3 files changed' })).toBeVisible()
  const file = page.locator('.change-file').filter({ hasText: 'agent_worker_service/activity.py' })
  await file.locator('summary').click()
  await expect(file.locator('.diff-add').first()).toContainText('class ActivityRecorder')
  state.changes.files[0] = { ...state.changes.files[0], additions: 200 }
  send('job.changes.changed')
  await expect(file).toHaveAttribute('open', '')
  await expect(file.getByText('+200', { exact: true })).toBeVisible()
  await sockets[0].close()
  await expect(page.getByText(/Disconnected/)).toBeVisible()
  await expect.poll(() => sockets.length).toBe(2)
  await expect(page.getByRole('tab', { name: 'Changes' })).toHaveAttribute('aria-selected', 'true')
  await expect(file).toHaveAttribute('open', '')
  await page.getByRole('tab', { name: 'Statistics' }).click()
  await expect(page.getByRole('heading', { name: 'Observed account usage' })).toBeVisible()
  await expect(page.getByText('20,000', { exact: true })).toBeVisible()
  await page.getByRole('tab', { name: 'Raw Logs' }).click()
  await expect(page.locator('pre.log')).toContainText('first')
  await page.getByRole('tab', { name: 'Activity' }).click()
  await expect(page.getByText('progress', { exact: true })).toBeVisible()
  await expect(command).toHaveAttribute('open', '')
  await page.getByRole('link', { name: 'Dashboard', exact: true }).click()
  await expect(page.locator('.active-job-summary')).toContainText(
    'Running pytest tests/test_activity.py',
  )
  const action = page.locator('.active-job-action')
  const originalHeight = (await action.boundingBox())?.height
  const longSummary = 'Running a command with a long argument '.repeat(30).trim()
  state.activity.current!.summary = longSummary
  send('job.activity.changed')
  await expect(action).toHaveAttribute('title', longSummary)
  expect(await action.evaluate((el) => el.scrollWidth > el.clientWidth)).toBe(true)
  expect((await action.boundingBox())?.height).toBe(originalHeight)
  await page.locator('.active-job-summary a').click()
  await expect(page.getByRole('tab', { name: 'Activity' })).toHaveAttribute('aria-selected', 'true')
})

test('large timelines support earlier pages and preserve the inspected position', async ({ page }) => {
  const { state, send } = await service(page)
  const base = fixture(state)
  for (let index = 8; index <= 60; index++) {
    state.activity.entries.push(
      base(index, {
        type: 'command',
        summary: 'Command ' + index,
        details: { command: 'echo ' + index },
      }),
    )
  }
  state.activity.cursor = '1:60'
  await page.goto('/jobs/1')
  const timeline = page
    .getByRole('region', { name: /Activity timeline/ })
    .or(page.locator('.activity-timeline'))
  await expect(timeline.getByText('Command 60', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Earlier activity' })).toBeVisible()
  await timeline.evaluate((el) => {
    el.scrollTop = 0
  })
  await expect(page.getByRole('button', { name: 'Jump to latest' })).toBeVisible()
  state.activity.entries.push(
    base(61, { type: 'message', summary: 'Agent message', details: { text: '**New activity**' } }),
  )
  state.activity.cursor = '1:61'
  send('job.activity.changed')
  await expect(timeline.getByText('New activity')).toHaveCount(0)
  expect(await timeline.evaluate((el) => el.scrollTop)).toBe(0)
  await page.getByRole('button', { name: 'Jump to latest' }).click()
  await expect(timeline.getByText('New activity')).toBeVisible()
  await page.getByRole('button', { name: 'Earlier activity' }).click()
  await expect(timeline.getByText('Command 30', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Jump to latest' }).click()
  await expect(timeline.getByText('New activity')).toBeVisible()
})

test('historical jobs and safe Markdown in both themes', async ({ page }) => {
  const { state, send } = await service(page)
  state.job.state = 'done'
  await page.goto('/jobs/1')
  await expect(page.getByText(/Structured activity was not recorded/)).toBeVisible()
  await page.getByRole('tab', { name: 'Raw Logs' }).click()
  await expect(page.locator('pre.log')).toContainText('first')
  fixture(state)
  state.activity.entries[1].details.text =
    '**Safe text**\n\n```python\nprint("test")\n```\n\n<img src=x onerror=alert(1)>\n\n[bad](javascript:alert(1))'
  state.activity.entries[1].revision = 8
  state.activity.cursor = '1:8'
  send('job.activity.changed')
  await page.getByRole('tab', { name: 'Activity' }).click()
  await expect(page.getByText('Safe text', { exact: true })).toBeVisible()
  await expect(page.locator('.activity-markdown pre code')).toContainText('print("test")')
  await expect(page.locator('.activity-markdown img')).toHaveCount(0)
  await expect(page.locator('.activity-markdown a')).not.toHaveAttribute('href', /javascript:/)
  await page.locator('label[for="theme-dark"]').click()
  await expect(page.locator('html')).toHaveAttribute('data-bs-theme', 'dark')
  await page.setViewportSize({ width: 360, height: 740 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(360)
})

test('capture rendered activity views', async ({ page }) => {
  test.skip(process.env.AWS_CAPTURE_ACTIVITY_SCREENSHOTS !== '1', 'Optional documentation captures')
  const { state } = await service(page)
  fixture(state)
  state.log =
    [
      {
        method: 'turn/started',
        threadId: 'thread-activity',
        turnId: 'turn-activity',
        status: 'inProgress',
      },
      { method: 'turn/plan/updated', params: { plan: state.activity.attempt?.plan } },
      {
        method: 'item/started',
        params: {
          item: { type: 'commandExecution', command: 'rg -n "record_event" agent_worker_service/' },
        },
      },
      {
        method: 'item/completed',
        params: { item: { type: 'commandExecution', exitCode: 0, durationMs: 120 } },
      },
      {
        method: 'item/completed',
        params: {
          item: {
            type: 'fileChange',
            changes: [{ path: 'agent_worker_service/activity.py', kind: { type: 'add' } }],
          },
        },
      },
      {
        method: 'thread/tokenUsage/updated',
        params: {
          tokenUsage: {
            total: {
              inputTokens: 20000,
              cachedInputTokens: 18000,
              outputTokens: 4800,
              totalTokens: 24800,
            },
          },
        },
      },
      {
        method: 'item/started',
        params: { item: { type: 'commandExecution', command: 'pytest tests/test_activity.py' } },
      },
      { method: 'item/commandExecution/outputDelta', params: { delta: 'collecting tests…\n' } },
    ]
      .map((event) => JSON.stringify(event))
      .join('\n') + '\n'
  await page.setViewportSize({ width: 1366, height: 950 })
  await page.goto('/jobs/1')
  await page.locator('label[for="theme-light"]').click()
  await expect(page.getByText('Running pytest tests/test_activity.py', { exact: true })).toBeVisible()
  const command = page.locator('.activity-entry').filter({ hasText: 'pytest tests/test_activity.py' })
  await command.locator('summary').click()
  await expect(command.getByText('collecting tests…')).toBeVisible()
  const jump = page.getByRole('button', { name: 'Jump to latest' })
  if (await jump.isVisible()) await jump.click()
  await command.getByText('collecting tests…').scrollIntoViewIfNeeded()
  await expect(command.getByText('collecting tests…')).toBeInViewport()
  const destination = resolve('../docs/frontend')
  await page.screenshot({
    path: `${destination}/activity-timeline-light.png`,
    fullPage: true,
    animations: 'disabled',
  })
  await page.locator('label[for="theme-dark"]').click()
  await expect(page.locator('html')).toHaveAttribute('data-bs-theme', 'dark')
  await page.screenshot({
    path: `${destination}/activity-timeline-dark.png`,
    fullPage: true,
    animations: 'disabled',
  })
  await page.locator('label[for="theme-light"]').click()
  await page.getByRole('tab', { name: 'Changes' }).click()
  await page.locator('.change-file').first().locator('summary').click()
  await expect(page.locator('.diff-add').first()).toBeVisible()
  await page.screenshot({ path: `${destination}/activity-changes-light.png`, fullPage: true })
  await page.getByRole('tab', { name: 'Statistics' }).click()
  await expect(page.getByRole('heading', { name: 'Execution statistics' })).toBeVisible()
  await page.screenshot({ path: `${destination}/activity-statistics-light.png`, fullPage: true })
  await page.getByRole('tab', { name: 'Raw Logs' }).click()
  await expect(page.locator('pre.log')).toContainText('turn/started')
  await page.screenshot({ path: `${destination}/activity-raw-logs-light.png`, fullPage: true })
  await page.getByRole('link', { name: 'Dashboard', exact: true }).click()
  await expect(page.locator('.active-job-summary')).toContainText(
    'Running pytest tests/test_activity.py',
  )
  await page.screenshot({ path: `${destination}/activity-dashboard-light.png`, fullPage: true })
})

test('parallel dashboard jobs in one repository, scoped activity, settings and drain status', async ({ page }) => {
  const { state, reads, sockets, send, writes } = await service(page)
  fixture(state)
  const execution = state.status.execution
  const first = execution.active_jobs[0]
  first.title = 'Add structured execution activity'
  Object.assign(state.job, { title: first.title, state: 'running' })
  const second = {
    ...first,
    job_id: 2,
    issue: 17,
    started_at: first.started_at + 146,
    title: 'Review VM networking configuration',
    kind: 'review' as const,
    reasoning_effort: 'medium',
    current_activity: null,
  }
  const otherActivity = structuredClone(state.activity)
  otherActivity.current!.summary = 'Checking the network test fixtures'
  otherActivity.entries = []
  state.otherJobs.set(2, {
    job: {
      ...state.job,
      id: 2,
      title: second.title,
      repo: second.repository,
      issue: second.issue,
      kind: second.kind,
      issue_url: 'https://github.com/example/project/pull/17',
    },
    activity: otherActivity,
  })
  state.otherRepositories.push({ ...state.repo, name: 'example/automation', github_id: 9 })
  Object.assign(execution, { max_concurrent_jobs: 3, active_count: 2, available_slots: 1 })
  execution.active_jobs.push(second)
  state.config.desired.max_concurrent_jobs = 3
  state.total = 2
  await page.setViewportSize({ width: 1366, height: 950 })
  await page.goto('/')
  await expect(page.getByText('2 / 3', { exact: true })).toBeVisible()
  await expect(page.getByText('1 execution slot available')).toBeVisible()
  const active = page.getByRole('region', { name: 'Active executions' })
  const firstRow = active.getByRole('listitem').filter({ hasText: first.title })
  const secondRow = active.getByRole('listitem').filter({ hasText: second.title })
  await expect(active.getByRole('listitem')).toHaveCount(2)
  await expect(firstRow).toContainText('Running pytest tests/test_activity.py')
  await expect(secondRow).toContainText('Checking the network test fixtures')
  expect(await secondRow.getByRole('link').getAttribute('href')).toBe('/jobs/2')

  const firstReads = reads.filter((path) => path.startsWith('jobs/1/activity')).length
  otherActivity.current!.summary = 'Running network tests'
  sockets[0].send(JSON.stringify({ types: ['job.activity.changed'], activity_job_ids: [2] }))
  await expect(secondRow).toContainText('Running network tests')
  expect(reads.filter((path) => path.startsWith('jobs/1/activity'))).toHaveLength(firstReads)
  await sockets[0].close()
  await expect.poll(() => sockets.length).toBe(2)
  await expect(secondRow).toContainText('Running network tests')

  if (process.env.AWS_CAPTURE_PARALLEL_SCREENSHOTS === '1') {
    for (const theme of ['light', 'dark']) {
      await page.locator(`label[for="theme-${theme}"]`).click()
      await expect(page.locator('html')).toHaveAttribute('data-bs-theme', theme)
      await page.screenshot({
        path: resolve(`../docs/frontend/parallel-dashboard-${theme}.png`),
        animations: 'disabled',
      })
    }
  }

  await secondRow.getByRole('link').click()
  await expect(page.getByText(second.title, { exact: true }).first()).toBeVisible()
  await expect(page.getByText('Running pytest tests/test_activity.py', { exact: true })).toHaveCount(0)
  await page.getByRole('link', { name: 'Job history', exact: true }).click()
  await expect(page.getByRole('row').filter({ hasText: first.title })).toContainText('running')
  await expect(page.getByRole('row').filter({ hasText: second.title })).toContainText('running')
  await page.getByRole('link', { name: 'Dashboard', exact: true }).click()
  await page.getByRole('button', { name: 'Pause', exact: true }).click()
  await expect(page.getByText(/Pause requested. 2 active jobs remain/)).toBeVisible()
  await page.getByRole('link', { name: 'Settings', exact: true }).click()
  await page.getByRole('button', { name: 'Codex', exact: true }).click()
  const limit = page.getByLabel('Maximum concurrent jobs')
  await expect(limit).toHaveValue('3')
  await limit.fill('0')
  await page.getByRole('button', { name: 'Save settings' }).click()
  expect(writes.filter(({ path }) => path === 'config')).toHaveLength(0)
  await limit.fill('1')
  await page.getByRole('button', { name: 'Save settings' }).click()
  await expect(page.getByText('Settings saved.')).toBeVisible()
  expect(writes.at(-1)?.body).toEqual({ max_concurrent_jobs: 1 })

  state.software.transaction.stage = 'draining'
  await page.getByRole('button', { name: 'Software Update' }).click()
  await expect(page.getByText('2 active jobs remaining')).toBeVisible()
  execution.active_count = 1
  execution.active_jobs.shift()
  send('worker.changed')
  await expect(page.getByText('1 active job remaining')).toBeVisible()
})

test('attempt selection keeps activity and changes attached to the chosen execution', async ({
  page,
}) => {
  const { state } = await service(page)
  fixture(state)
  const old = structuredClone(state.activity)
  const oldChanges = structuredClone(state.changes)
  old.attempt!.status = 'interrupted'
  old.attempt!.plan = [{ step: 'Previous attempt plan', status: 'pending' }]
  old.entries = [old.entries[0]]
  oldChanges.files = [
    { path: 'previous-attempt.py', kind: 'created', diff: '+previous', additions: 1, deletions: 0 },
  ]
  oldChanges.count = 1
  const latest = { ...state.activity.attempt!, number: 2, thread_id: 'thread-2', turn_id: 'turn-2' }
  state.activity.attempt = latest
  state.activity.attempts = [latest, old.attempt!]
  old.attempts = state.activity.attempts
  state.activity.entries = state.activity.entries.map((entry) => ({
    ...entry,
    attempt: 2,
    thread_id: 'thread-2',
    turn_id: 'turn-2',
  }))
  state.activity.cursor = '2:7'
  state.changes.attempt = 2
  await page.route('**/api/v1/jobs/1/activity?*', (route) =>
    new URL(route.request().url()).searchParams.get('attempt') === '1'
      ? route.fulfill({ json: old })
      : route.fallback(),
  )
  await page.route('**/api/v1/jobs/1/changes?*', (route) =>
    new URL(route.request().url()).searchParams.get('attempt') === '1'
      ? route.fulfill({ json: oldChanges })
      : route.fallback(),
  )
  await page.goto('/jobs/1')
  await expect(page.getByRole('combobox', { name: 'Attempt', exact: true })).toBeVisible()
  await page.getByRole('combobox', { name: 'Attempt', exact: true }).selectOption('1')
  await expect(page.getByText('Previous attempt plan')).toBeVisible()
  await page.getByRole('tab', { name: 'Changes' }).click()
  await expect(page.getByText('previous-attempt.py', { exact: true })).toBeVisible()
  await page.getByRole('combobox', { name: 'Attempt', exact: true }).selectOption('')
  await expect(page.getByRole('tab', { name: 'Changes' })).toHaveAttribute('aria-selected', 'true')
  await expect(page.getByText('agent_worker_service/activity.py', { exact: true })).toBeVisible()
  await expect(page.getByText('previous-attempt.py', { exact: true })).toHaveCount(0)
})
