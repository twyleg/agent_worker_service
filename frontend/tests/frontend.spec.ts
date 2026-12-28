import { test, expect } from '@playwright/test'
import { commit, service } from './service'

test.use({ timezoneId: 'America/Los_Angeles' })

test('recent errors show timestamps and support persistent dismissal', async ({ page }) => {
  const { state, send, writes } = await service(page)
  const recordedAt = Date.parse('2026-12-27T15:56:28Z') / 1000
  state.status.recent_errors = [{ id: 1, error: 'Job failed', event_id: 7, recorded_at: recordedAt }]
  state.status.errors = { poll: 'Poll failed' }
  state.status.error_timestamps = { poll: recordedAt + 1 }
  state.repo.error = 'Repository access denied'
  await page.goto('/')

  const panel = page.getByRole('region', { name: 'Recent errors' })
  const job = panel.getByRole('listitem').filter({ hasText: 'Job failed' })
  await expect(job.getByRole('link')).toHaveAttribute('href', '/jobs/1')
  await expect(job.locator('time')).toHaveAttribute('datetime', '2026-12-27T15:56:28.000Z')
  await expect(job.locator('time')).toHaveText('27.12.2026 07:56:28')
  await expect(panel.getByText('Time unavailable')).toBeVisible()

  await job.getByRole('button', { name: 'Dismiss error for Job #1' }).click()
  await expect(job).toHaveCount(0)
  await expect(panel.getByText('Poll failed')).toBeVisible()
  await expect(panel.getByText('Repository access denied')).toBeVisible()
  await panel.getByRole('button', { name: 'Clear all' }).click()
  await expect(panel.getByText('No recent errors.')).toBeVisible()
  await expect(panel.getByRole('button', { name: 'Clear all' })).toBeDisabled()

  await page.reload()
  await expect(panel.getByText('No recent errors.')).toBeVisible()
  state.status.recent_errors[0].event_id = 9
  send('jobs.changed')
  await expect(job).toBeVisible()
  await expect(panel.getByRole('listitem')).toHaveCount(1)
  expect(writes).toEqual([])
})

test('dashboard, worker controls, themes and navigation', async ({ page }) => {
  const { writes, sockets, state, send } = await service(page)
  await page.goto('/')
  const header = page.getByRole('banner')
  await expect(header.getByRole('status')).toHaveAttribute('title', 'Connected')
  await expect(header.getByRole('button', { name: 'Refresh' })).toHaveCount(0)
  await expect(header.getByText('v1.0')).toBeVisible()
  await expect(header.getByTitle('Git commit ' + commit)).toHaveText(commit.slice(0, 7))
  await expect(header.locator('time')).toHaveAttribute('datetime', '2026-12-27T15:56:28Z')
  await expect(header.locator('time')).toHaveText('27.12.2026 07:56:28')
  await expect(page.getByText('42% used')).toBeVisible()
  await expect(page.getByText('Usage unavailable')).toBeVisible()
  await expect(page.locator('.stats article')).toHaveCount(4)
  await expect(page.getByText('<script>unsafe</script>')).toBeVisible()
  await page.getByText('Current activity').click()
  await expect(page.getByText(/40 of 50/)).toBeVisible()
  await expect(page.getByText('Codex · starting')).toBeVisible()
  state.status.app_server.state = 'connected'
  state.status.app_server.active_turns = [{ thread_id: 'thread-1', turn_id: 'turn-1', job_id: 1 }]
  send('worker.changed')
  await expect(page.getByText('Codex · connected')).toBeVisible()
  await expect(page.getByText('thread-1')).toBeVisible()
  await expect(page.getByText('turn-1')).toBeVisible()
  await page.getByText('Pause', { exact: true }).click()
  await page.getByText('Resume', { exact: true }).click()
  await page.getByText('Poll now').click()
  await expect.poll(() => writes.length).toBe(3)
  expect(writes.map((item) => item.path)).toEqual(['worker', 'worker', 'polls'])
  state.status.phase = 'job execution'
  send('worker.changed')
  await expect(page.locator('.phases .active')).toHaveAttribute('title', 'Job execution')
  await expect(page.getByText(/40 of 50/)).toBeVisible()
  await page.emulateMedia({ colorScheme: 'dark' })
  await expect(page.locator('html')).toHaveAttribute('data-bs-theme', 'dark')
  const theme = header.getByRole('radiogroup', { name: 'Theme' })
  await expect(theme.getByRole('radio').nth(0)).toHaveAccessibleName('Light')
  await expect(theme.getByRole('radio').nth(1)).toHaveAccessibleName('System')
  await expect(theme.getByRole('radio').nth(2)).toHaveAccessibleName('Dark')
  await expect(theme.getByRole('radio', { name: 'System' })).toBeChecked()
  await theme.getByRole('radio', { name: 'System' }).press('ArrowLeft')
  await expect(page.locator('html')).toHaveAttribute('data-bs-theme', 'light')
  await page.getByRole('link', { name: 'Job history' }).click()
  await page.getByRole('link', { name: 'Repositories' }).click()
  await page.getByRole('link', { name: 'Settings' }).click()
  expect(sockets).toHaveLength(1)
  await page.reload()
  await expect(page.locator('html')).toHaveAttribute('data-bs-theme', 'light')
  await theme.locator('label[title="Dark"]').click()
  await expect(page.locator('html')).toHaveAttribute('data-bs-theme', 'dark')
  await page.emulateMedia({ colorScheme: 'light' })
  await expect(page.locator('html')).toHaveAttribute('data-bs-theme', 'dark')
  await theme.locator('label[title="System"]').click()
  await expect(page.locator('html')).toHaveAttribute('data-bs-theme', 'light')
})

test('sticky Codex usage shares updates and polling with the dashboard panel', async ({ page }) => {
  const { state, reads, send } = await service(page)
  await page.clock.install()
  await page.goto('/settings')
  const usage = page.getByRole('group', { name: 'Codex usage' })
  await expect(usage).toContainText('5h 42%')
  await expect(usage).toContainText('Weekly —')

  const weekly = {
    usedPercent: 0,
    windowDurationMins: 10080,
    resetsAt: Date.parse('2026-12-27T02:03:04Z') / 1000,
  }
  state.usage.usage = {
    rateLimitsByLimitId: {
      model: { primary: { usedPercent: 87, windowDurationMins: 300 } },
      codex: { primary: weekly },
    },
  }
  send('usage.refresh')
  await expect(usage).toContainText('Weekly 0%')
  await expect(usage.getByText('5h')).toHaveCount(0)
  const usageReads = () => reads.filter((path) => path === 'usage').length
  const count = usageReads()
  await page.getByRole('link', { name: 'Dashboard', exact: true }).click()
  await expect(page.getByText('Next reset 26.12.2026 18:03:04')).toBeVisible()
  expect(usageReads()).toBe(count)

  weekly.usedPercent = 13
  await page.clock.runFor(60000)
  await expect(usage).toContainText('Weekly 13%')
  await expect(page.getByRole('progressbar', { name: 'codex Weekly usage' })).toHaveAttribute(
    'value',
    '13',
  )
  expect(usageReads()).toBe(count + 1)
})
test('resource usage refreshes only while the dashboard is open', async ({ page }) => {
  const { state, reads } = await service(page)
  await page.clock.install()
  await page.goto('/')
  const resources = page.getByRole('region', { name: 'Resource usage' })
  await expect(resources.getByRole('progressbar', { name: 'CPU usage' })).toHaveAttribute('value', '25')
  await expect(resources.getByText('2 GiB of 8 GiB')).toBeVisible()
  await expect(resources.getByText('No swap configured')).toBeVisible()
  await expect(resources.getByRole('progressbar', { name: 'Service disk usage' })).toHaveAttribute(
    'value',
    '40',
  )

  state.resourceUsage.cpu_percent = 0
  state.resourceUsage.swap = { used_bytes: 256 * 1024 ** 2, total_bytes: 512 * 1024 ** 2 }
  state.resourceUsage.disk = null
  await page.clock.runFor(5100)
  await expect(resources.getByRole('progressbar', { name: 'CPU usage' })).toHaveAttribute('value', '0')
  await expect(resources.getByText('256 MiB of 512 MiB')).toBeVisible()
  await expect(resources.getByText('Unavailable')).toBeVisible()

  await page.getByRole('link', { name: 'Job history' }).click()
  await expect(resources).toHaveCount(0)
  const count = reads.filter((path) => path === 'resource-usage').length
  await page.clock.runFor(10000)
  expect(reads.filter((path) => path === 'resource-usage')).toHaveLength(count)
})
test('history follows URL and coalesces changes without resetting filters', async ({ page }) => {
  const { state, reads, send } = await service(page)
  await page.goto('/jobs')
  await page.getByPlaceholder('owner/repo').fill('example/project')
  await page.getByLabel('State').selectOption('queued')
  await page.getByText('Filter', { exact: true }).click()
  await expect(page).toHaveURL(/state=queued/)
  await page.getByText('Next').click()
  await expect(page.getByText('Previous')).toBeVisible()
  const url = page.url()
  const count = reads.length
  state.job.state = 'running'
  for (let i = 0; i < 10; i++) send('jobs.changed')
  await expect(page.locator('.badge')).toHaveText('running')
  expect(reads.slice(count)).toEqual(['jobs?limit=30&repo=example%2Fproject&state=queued&offset=30'])
  expect(page.url()).toBe(url)
  await page.goBack()
  await expect(page.getByText('Next')).toBeVisible()
  await page.goForward()
  await expect(page.getByText('Previous')).toBeVisible()
  state.total = 0
  send('jobs.changed')
  await expect(page.getByText('No jobs yet.')).toBeVisible()
})
test('job history updates the scheduling reason while a job stays queued', async ({ page }) => {
  const { state, send } = await service(page)
  state.job.scheduling_reason = 'Execution is paused'
  await page.goto('/jobs')
  await expect(page.getByText('Execution is paused')).toBeVisible()
  state.job.scheduling_reason = 'All execution slots are occupied'
  send('worker.changed')
  await expect(page.getByText('All execution slots are occupied')).toBeVisible()
  state.job.state = 'running'
  send('jobs.changed')
  await expect(page.getByText('All execution slots are occupied')).toHaveCount(0)
})
test('direct job access, scoped cursor updates and scroll follow', async ({ page }) => {
  const { state, reads, sockets, send } = await service(page)
  await page.goto('/jobs/1')
  await page.getByRole('tab', { name: 'Raw Logs' }).click()
  const log = page.locator('pre.log')
  await expect(log).toContainText('first')
  await expect(page.getByText('Job #1')).toBeVisible()
  await page.getByText('Comments (1)').click()
  await expect(page.getByText('<img src=x>', { exact: true })).toBeVisible()
  await log.evaluate((el) => (el.scrollTop = 0))
  await expect(page.getByText('Jump to latest')).toBeVisible()
  state.log = 'second\n'
  state.cursor = '2'
  sockets[0].send(JSON.stringify({ types: ['job.log.changed'], log_job_ids: [2] }))
  await page.waitForTimeout(100)
  expect(reads.filter((r) => r.includes('/logs/'))).toHaveLength(1)
  send('job.log.changed')
  await expect(log).toContainText('second')
  expect(reads.at(-1)).toMatch(/cursor=1/)
  expect(await log.evaluate((el) => el.scrollTop)).toBe(0)
  await page.getByText('Jump to latest').click()
  state.log = 'third\n'
  send('job.log.changed')
  await expect(log).toContainText('third')
  expect(await log.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight)).toBeLessThan(2)
  await page.goto('/jobs/999')
  await expect(page.getByRole('alert')).toContainText('Job not found')
  await page.goto('/unknown')
  await expect(page.getByText('Page not found')).toBeVisible()
})
test('inventory filters, reconciliation and monitoring survive refresh', async ({ page }) => {
  const { state, send, writes } = await service(page)
  await page.goto('/repositories')
  await expect(page.getByRole('searchbox', { includeHidden: true })).toHaveCount(6)
  await page.getByLabel('Filter Repository', { exact: true }).fill('missing')
  await expect(page.getByText('No matching repositories.')).toBeVisible()
  await page.getByLabel('Filter Repository', { exact: true }).fill('example')
  await page.getByLabel('Details for example/project').click()
  await page.getByText('Reconcile', { exact: true }).click()
  await expect.poll(() => writes.length).toBe(1)
  state.repo.reconciliation_status = 'running'
  state.repo.reconciliation_log = '2026-12-27T02:03:04+00:00 Repository verified\n'
  send('repositories.changed')
  await expect(page.getByText('Reconcile', { exact: true })).toBeDisabled()
  await expect(page.getByRole('progressbar')).toBeVisible()
  await expect(page.getByText('26.12.2026 18:03:04 Repository verified')).toBeVisible()
  await expect(page.getByLabel('Allow unrestricted execution for example/project')).toBeDisabled()
  await page.getByLabel('Enable monitoring for example/project').click()
  await expect(page.getByText('ready · Blacklisted')).toBeVisible()
  expect(writes.at(-1)).toEqual({ path: 'repository-identities/7/monitoring', body: { enabled: false } })
})

test('repository recovery confirms the reset and shows live progress and blockers', async ({ page }) => {
  const { state, send, writes } = await service(page)
  await page.setViewportSize({ width: 390, height: 844 })
  state.repo.investigations = [
    { kind: 'pull', number: 8, blocking: true, error: 'Could not verify review history' },
    { kind: 'closure', number: 9, blocking: false, error: null },
  ]
  await page.goto('/repositories')
  await page.getByLabel('Details for example/project').click()
  await expect(page.getByText('Pending investigations (2)')).toBeVisible()
  await expect(page.getByRole('link', { name: 'Pull request #8' })).toHaveAttribute(
    'href',
    'https://github.com/example/project/pull/8',
  )
  await expect(page.getByRole('link', { name: 'Issue #9' })).toHaveAttribute(
    'href',
    'https://github.com/example/project/issues/9',
  )
  await expect(page.getByText('Blocks jobs for this resource')).toBeVisible()
  await expect(page.getByText('Does not block execution')).toBeVisible()
  await expect(page.getByText('Could not verify review history')).toBeVisible()
  const reset = page.getByRole('button', { name: 'Reset and reconcile', exact: true })
  await reset.click()
  const dialog = page.getByRole('dialog')
  await expect(dialog).toContainText('cached discovery information will be cleared')
  await expect(dialog).toContainText(
    'Job history, execution results, Codex sessions and local checkouts will be preserved',
  )
  await expect(dialog).toContainText('Active jobs will finish before the reset')
  await dialog.getByRole('button', { name: 'Cancel' }).click()
  expect(writes).toHaveLength(0)
  await reset.click()
  await dialog.getByRole('button', { name: 'Confirm reset' }).click()
  await expect(dialog).toBeHidden()
  expect(writes.at(-1)?.path).toBe('repository-identities/7/reconciliation?reset=true')
  state.repo.recovery_status = 'waiting'
  state.repo.reconciliation_status = 'queued'
  send('repositories.changed')
  await expect(page.getByText('Waiting for active jobs')).toBeVisible()
  await expect(reset).toBeDisabled()
  state.repo.recovery_status = 'reconciling'
  state.repo.reconciliation_status = 'running'
  state.repo.investigations = []
  send('repositories.changed')
  await expect(page.getByText('Pending investigations (0)')).toBeVisible()
  await expect(page.getByRole('progressbar')).toBeVisible()
  state.repo.recovery_status = 'failed'
  state.repo.reconciliation_status = 'failed'
  state.repo.reconciliation_error = 'Repository admission changed'
  send('repositories.changed')
  await expect(page.getByText('Recovery failed')).toBeVisible()
  await expect(page.getByText('Repository admission changed')).toBeVisible()
  await expect(reset).toBeEnabled()
  await expect(page.getByRole('button', { name: 'Reconcile', exact: true })).toBeDisabled()
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
  state.job.scheduling_reason = 'Waiting for repository discovery recovery'
  await page.goto('/jobs')
  await expect(page.getByText('Waiting for repository discovery recovery')).toBeVisible()
})

test('repository details update ownership and admission after a transfer', async ({ page }) => {
  const { state, send } = await service(page)
  Object.assign(state.repo, {
    name: 'bot/project',
    owner_login: 'bot',
    permissions: { push: true, admin: true },
    ownership: 'agent',
    branch_protection: 'missing',
  })
  await page.goto('/repositories')
  await expect(page.getByText('Agent-owned', { exact: true })).toBeVisible()
  await page.getByLabel('Details for bot/project').click()
  const details = page.locator('#details-7')
  await expect(details.getByText('Administrator (administrator privileges allowed)')).toBeVisible()
  await expect(details.getByText('Not required (agent-owned repository)')).toBeVisible()
  await expect(details.getByText('Missing', { exact: true })).toBeVisible()
  await expect(details.getByText('Ready', { exact: true })).toBeVisible()

  Object.assign(state.repo, {
    name: 'manager/project',
    owner_login: 'manager',
    permissions: { push: true, admin: false },
    ownership: 'external',
    state: 'blocked',
    error: 'Branch protection is required for externally owned repositories.',
  })
  send('repositories.changed')
  await expect(details.getByText('External', { exact: true })).toBeVisible()
  await expect(details.getByText('manager', { exact: true })).toBeVisible()
  await expect(details.getByText('Write', { exact: true })).toBeVisible()
  await expect(details.getByText('Missing', { exact: true })).toBeVisible()
  await expect(details.getByText('Blocked', { exact: true })).toBeVisible()
  await expect(
    details.getByText('Branch protection is required for externally owned repositories.'),
  ).toBeVisible()
  await expect(page.getByText('Agent-owned', { exact: true })).toHaveCount(0)

  state.repo.branch_protection = 'unknown'
  send('repositories.changed')
  await expect(details.getByText('Unknown', { exact: true })).toBeVisible()
  Object.assign(state.repo, { branch_protection: 'enabled', state: 'ready', error: '' })
  send('repositories.changed')
  await expect(details.getByText('Enabled', { exact: true })).toBeVisible()
  await expect(details.getByText('Ready', { exact: true })).toBeVisible()
})

test('repository dropdown filters combine selections and preserve bookmarked filters', async ({
  page,
}) => {
  const { state, send } = await service(page)
  const publicRepo = { ...state.repo, visibility: 'public' }
  const privateRepo = {
    ...publicRepo,
    github_id: 8,
    name: 'example/private',
    visibility: 'private',
    permissions: { pull: true },
    state: 'insufficient',
  }
  await page.route('**/api/v1/repositories', (route) =>
    route.fulfill({ json: [publicRepo, privateRepo] }),
  )
  await page.goto('/repositories?search=example&status=monitored')
  const project = page.getByRole('link', { name: publicRepo.name })
  const privateProject = page.getByRole('link', { name: privateRepo.name })
  const openFilter = (label: string) => page.getByLabel(new RegExp('^Filter ' + label + ':')).click()
  const option = (label: string, value: string) =>
    page
      .getByRole('group', { name: label, exact: true })
      .getByRole('checkbox', { name: value, exact: true })

  await expect(page.getByRole('searchbox', { name: 'Filter Repository', exact: true })).toHaveValue(
    'example',
  )
  await expect(project).toBeVisible()
  await expect(privateProject).toBeHidden()
  await openFilter('Monitoring status')
  await expect(option('Monitoring status', 'Monitored')).toBeChecked()
  await option('Monitoring status', 'Insufficient permissions').click()
  await expect(option('Monitoring status', 'Insufficient permissions')).toBeChecked()
  await expect(privateProject).toBeVisible()
  await expect(project).toBeVisible()

  await openFilter('Visibility')
  await option('Visibility', 'private').check()
  await expect(privateProject).toBeVisible()
  await expect(project).toBeHidden()
  await openFilter('Permissions')
  await option('Permissions', 'push').check()
  await expect(page.getByText('No matching repositories.')).toBeVisible()
  await option('Permissions', 'pull').check()
  await expect(privateProject).toBeVisible()
  privateRepo.permissions = { pull: false }
  send('repositories.changed')
  await expect(page.getByText('No matching repositories.')).toBeVisible()
  await expect(option('Permissions', 'pull')).toBeChecked()
  await option('Permissions', 'push').uncheck()
  await option('Permissions', 'pull').uncheck()
  await expect(privateProject).toBeVisible()
})
test('settings preserve drafts through conflicts, errors and reconnect', async ({ page }) => {
  const { state, send, sockets, writes } = await service(page)
  await page.goto('/settings')
  const interval = page.getByLabel(/Responsibility polling/)
  await interval.fill('0')
  await expect(page.getByText(/whole number/)).toBeVisible()
  await interval.fill('24')
  await page.getByRole('button', { name: 'Codex' }).click()
  await page.getByRole('combobox', { name: 'Codex model' }).selectOption('model-a')
  await page.getByRole('button', { name: 'General' }).click()
  await expect(interval).toHaveValue('24')
  state.config.desired.interval = 15
  send('configuration.changed')
  await expect(page.getByText(/Newer settings/)).toBeVisible()
  await expect(interval).toHaveValue('24')
  await page.getByText('Load latest settings').click()
  await expect(interval).toHaveValue('15')
  await interval.fill('25')
  await sockets[0].close()
  await expect(page.getByText(/Disconnected/)).toBeVisible()
  await expect.poll(() => sockets.length).toBe(2)
  await expect(interval).toHaveValue('25')
  await page.route(
    '**/api/v1/config',
    (route) =>
      route.request().method() === 'PATCH'
        ? route.fulfill({ status: 422, json: { detail: 'Invalid runtime configuration' } })
        : route.fallback(),
    { times: 2 },
  )
  await page.getByText('Save settings').click()
  await expect(page.getByRole('alert')).toContainText('Invalid runtime configuration')
  await page.unroute('**/api/v1/config')
  await page.getByText('Save settings').click()
  await expect(page.getByText('Settings saved.')).toBeVisible()
  await expect(page.getByText(/Saved changes are pending/)).toBeVisible()
  expect(writes.at(-1)?.body).toEqual({ interval: 25 })
  await page.getByRole('button', { name: 'GitHub' }).click()
  await expect(page.getByText('No invitations recorded.')).toBeVisible()
})
test('settings expose runtime administration without software installation controls', async ({
  page,
}) => {
  await service(page)
  await page.goto('/settings?tab=software')
  await expect(page.getByRole('button', { name: 'General' })).toHaveAttribute('aria-current', 'page')
  await expect(page.getByRole('button', { name: 'Software Update' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Codex' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'GitHub' })).toBeVisible()
})
test('late response cannot replace a newer route', async ({ page }) => {
  const { state } = await service(page)
  let release!: () => void
  const gate = new Promise<void>((resolve) => (release = resolve))
  await page.route('**/api/v1/jobs?*', async (route) => {
    if (!route.request().url().includes('repo=')) {
      await gate
      return route.fulfill({ json: { total: 0, items: [] } })
    }
    return route.fallback()
  })
  await page.goto('/jobs')
  await expect(page.getByText('Loading…')).toBeVisible()
  await page.getByPlaceholder('owner/repo').fill(state.repo.name)
  await page.getByText('Filter', { exact: true }).click()
  await expect(page.locator('.badge')).toHaveText('queued')
  release()
  await page.waitForTimeout(150)
  await expect(page.locator('.badge')).toHaveText('queued')
})
test('mobile layout keeps wide content inside scroll containers', async ({ page }) => {
  await service(page)
  await page.setViewportSize({ width: 360, height: 740 })
  for (const route of ['/', '/jobs', '/jobs/1', '/repositories', '/settings', '/settings?tab=github']) {
    await page.goto(route)
    await expect(page.locator('h1')).toBeVisible()
    await expect(page.getByText('Loading…')).toHaveCount(0)
    expect(await page.evaluate(() => document.documentElement.scrollWidth), route).toBeLessThanOrEqual(
      360,
    )
  }
  await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight))
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(0)
  await expect.poll(async () => (await page.getByRole('banner').boundingBox())?.y).toBe(0)
})

test('log catch-up drains chunks and handles rotation without mixing files', async ({ page }) => {
  const { send } = await service(page)
  const cursors: string[] = []
  await page.route('**/api/v1/jobs/1/logs/stream?*', (route) => {
    const cursor = new URL(route.request().url()).searchParams.get('cursor')!
    cursors.push(cursor)
    if (!cursor)
      return route.fulfill({ json: { log: 'initial\n', more: true, cursor: 'A:1', reset: true } })
    if (cursor === 'A:1')
      return route.fulfill({
        json: { log: 'x'.repeat(270000) + 'end', more: false, cursor: 'A:2', reset: false },
      })
    return route.fulfill({ json: { log: 'rotated\n', more: false, cursor: 'B:1', reset: true } })
  })
  await page.goto('/jobs/1')
  await page.getByRole('tab', { name: 'Raw Logs' }).click()
  const log = page.locator('pre.log')
  await expect.poll(() => log.evaluate((el) => el.textContent?.length)).toBe(256 * 1024)
  expect(cursors).toEqual(['', 'A:1'])
  send('job.log.changed')
  await expect(log).toHaveText('rotated')
  expect(cursors.at(-1)).toBe('A:2')
})

test('job detail displays execution settings and submits a retry', async ({ page }) => {
  const { state, writes } = await service(page)
  Object.assign(state.job, {
    state: 'failed',
    error: 'Failure details',
    retryable: true,
    transitions: [{ recorded_at: 1800000000, state: 'failed', error: 'Interrupted' }],
    execution: {
      configuration: {
        model: { requested: ['model-a'], source: 'GitHub label' },
        reasoning_effort: { value: 'high', source: 'Default' },
      },
      totals: {
        duration_seconds: 4,
        duration_state: 'complete',
        tokens: { input_tokens: { value: 23, state: 'complete' } },
      },
    },
  })
  await page.goto('/jobs/1')
  await page.getByRole('tab', { name: 'Statistics' }).click()
  for (const text of [
    'GitHub label',
    'model-a',
    'high',
    '23 (complete)',
    'Failure details',
    'Interrupted',
  ])
    await expect(page.getByText(text, { exact: true })).toBeVisible()
  await page.getByText('Retry job').click()
  await expect.poll(() => writes[0]?.path).toBe('jobs/1/retries')
})

test('an invalidated in-flight read is followed by one fresh read', async ({ page }) => {
  const { send, state } = await service(page)
  await page.goto('/jobs')
  await expect(page.locator('.badge')).toHaveText('queued')
  let release!: () => void
  const gate = new Promise<void>((resolve) => (release = resolve))
  let calls = 0
  await page.route('**/api/v1/jobs?*', async (route) => {
    calls++
    if (calls === 1) {
      await gate
      return route.fulfill({ json: { total: 0, items: [] } })
    }
    return route.fallback()
  })
  send('jobs.changed')
  await expect.poll(() => calls).toBe(1)
  for (let i = 0; i < 8; i++) send('jobs.changed')
  await page.waitForTimeout(100)
  expect(calls).toBe(1)
  state.job.state = 'done'
  release()
  await expect(page.locator('.badge')).toHaveText('done')
  expect(calls).toBe(2)
})

test('storage preview, confirmation, progress and warnings update live', async ({ page }) => {
  const { state, reads, writes, send } = await service(page)
  const gib = 1024 ** 3
  const metrics = {
    trigger: 'inventory',
    finished_at: 1800000000,
    checkout_bytes: 10 * gib,
    protected_bytes: 3 * gib,
    protected_checkouts: 2,
    eligible_checkouts: 1,
    eligible_artifacts: 3,
    reclaimable_checkout_bytes: 4 * gib,
    reclaimable_artifact_bytes: gib,
    removed_checkouts: 0,
    removed_artifacts: 0,
    estimated_reclaimed_bytes: 0,
    available_bytes: gib,
    state_available_bytes: gib,
    interrupted: false,
    skipped_targets: 0,
    errors: 0,
    reasons: { 'Working tree has uncommitted changes': 2 },
    diagnostics: [],
  }
  state.storage = {
    checkout: { total_bytes: 20 * gib, used_bytes: 19 * gib, available_bytes: gib, utilization: 95 },
    state: null,
    state_separate: false,
    level: 'critical',
    limiting_filesystem: 'Checkout filesystem',
    execution_blocker: 'Insufficient disk space for execution',
    warning_bytes: 5 * gib,
    minimum_bytes: 2 * gib,
    inventory: metrics,
    preview: null,
    operation: null,
    last_result: null,
  }
  await page.goto('/')
  const resources = page.getByRole('region', { name: 'Resource usage' })
  const disk = resources.getByRole('progressbar', { name: 'Service disk usage' })
  await expect(disk).toHaveAttribute('value', '95')
  await expect(resources.getByText('19 GiB of 20 GiB')).toBeVisible()
  await expect(resources.getByRole('progressbar', { name: 'Checkout filesystem usage' })).toBeHidden()
  await expect(resources.getByRole('button', { name: 'Run cleanup' })).toBeHidden()
  await expect(resources.getByRole('alert')).toContainText('Insufficient disk space for execution')
  await resources.getByText('Checkout storage', { exact: true }).click()
  await expect(resources.getByRole('progressbar', { name: 'Checkout filesystem usage' })).toHaveAttribute('value', '95')
  await expect(resources.getByText('10 GiB · 3 GiB protected')).toBeVisible()
  await resources.getByLabel('Include checkouts and artifacts still in retention').check()
  await resources.getByRole('button', { name: 'Run cleanup' }).click()
  await expect.poll(() => writes[0]).toEqual({ path: 'storage/preview', body: { bypass_retention: true } })
  expect(writes).toHaveLength(1)
  await expect(resources.getByText(/Storage preview requested/)).toBeVisible()

  state.storage.operation = null
  state.storage.preview = { ...metrics, id: 'preview', bypass_retention: true }
  send('storage.changed')
  const dialog = page.getByRole('dialog', { name: 'Confirm checkout cleanup' })
  await expect(dialog.getByText(/Estimated space to reclaim · 5 GiB/)).toBeVisible()
  await expect(dialog.getByText('2 protected checkouts')).toBeVisible()
  await dialog.getByText('Protection reasons and cleanup diagnostics').click()
  await expect(dialog.getByText(/2 · Working tree has uncommitted changes/)).toBeVisible()
  await dialog.getByRole('button', { name: 'Confirm cleanup', exact: true }).click()
  await expect.poll(() => writes[1]).toEqual({ path: 'storage/cleanup', body: { confirmed: true, preview_id: 'preview' } })
  await expect(dialog).toHaveCount(0)

  state.storage.operation = { trigger: 'manual', phase: 'running', scanned_checkouts: 2, checkout: '@7/issue-2' }
  send('storage.changed')
  await expect(resources.getByText(/2 checkouts inspected/)).toBeVisible()
  state.storage.operation = null
  state.storage.last_result = {
    ...metrics,
    trigger: 'manual',
    removed_checkouts: 1,
    removed_artifacts: 3,
    available_bytes: 6 * gib,
    estimated_reclaimed_bytes: 5 * gib,
    errors: 1,
    diagnostics: ['Could not remove artifact', ...Array.from({ length: 25 }, (_, index) => `Diagnostic ${index}`)],
  }
  state.storage.level = 'normal'
  state.storage.execution_blocker = null
  state.job.scheduling_reason = 'Waiting for available disk space'
  send('storage.changed')
  await expect(resources.getByText(/Removed 1 checkout and 3 artifact directories/)).toBeVisible()
  await expect(resources.getByText(/6 GiB available on the checkout filesystem after cleanup/)).toBeVisible()
  await expect(resources.getByText('Cleanup errors · 1')).toBeVisible()
  await expect(resources.getByText('Could not remove artifact')).toBeHidden()
  await resources.getByText('Protection reasons and cleanup diagnostics').click()
  await expect(resources.getByText('Could not remove artifact')).toBeVisible()
  const diagnostics = resources.locator('.cleanup-diagnostics')
  await expect.poll(() => diagnostics.evaluate((list) => list.scrollHeight > list.clientHeight)).toBe(true)
  await resources.getByText('Checkout storage', { exact: true }).click()
  await expect(resources.getByText('Could not remove artifact')).toBeHidden()
  await expect(disk).toBeVisible()
  await expect(resources.getByRole('alert')).toHaveCount(0)

  await page.getByRole('link', { name: 'Job history' }).click()
  await expect(page.getByText('Waiting for available disk space')).toBeVisible()
  await page.getByRole('link', { name: 'Settings' }).click()
  await page.getByRole('button', { name: 'Storage', exact: true }).click()
  await expect(page.getByLabel('Cleanup interval')).toHaveValue('3600')
  await page.getByLabel('Automatic garbage collection').uncheck()
  await page.getByRole('button', { name: 'Save settings' }).click()
  await expect.poll(() => writes[2]).toEqual({ path: 'config', body: { automatic_gc_enabled: false } })
  expect(reads.filter((path) => path === 'storage').length).toBeGreaterThan(1)
})
