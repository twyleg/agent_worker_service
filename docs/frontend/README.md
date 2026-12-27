# Frontend migration screenshots

Chromium at 1366 × 850, full-page captures using the same local fixture
with one repository and three jobs. Settings opens on General after migration.

## Light mode

| View | Before | After |
| --- | --- | --- |
| Dashboard | ![Original Dashboard](before-dashboard-light.png) | ![React Dashboard](after-dashboard-light.png) |
| Job history | ![Original Job history](before-jobs-light.png) | ![React Job history](after-jobs-light.png) |
| Job details | ![Original Job details](before-jobs-3-light.png) | ![React Job details](after-jobs-3-light.png) |
| Repositories | ![Original Repositories](before-repositories-light.png) | ![React Repositories](after-repositories-light.png) |
| Settings | ![Original Settings](before-settings-light.png) | ![React Settings](after-settings-light.png) |

## Dark mode

| View | Before | After |
| --- | --- | --- |
| Dashboard | ![Original Dashboard](before-dashboard-dark.png) | ![React Dashboard](after-dashboard-dark.png) |
| Job history | ![Original Job history](before-jobs-dark.png) | ![React Job history](after-jobs-dark.png) |
| Job details | ![Original Job details](before-jobs-3-dark.png) | ![React Job details](after-jobs-3-dark.png) |
| Repositories | ![Original Repositories](before-repositories-dark.png) | ![React Repositories](after-repositories-dark.png) |
| Settings | ![Original Settings](before-settings-dark.png) | ![React Settings](after-settings-dark.png) |

## Structured Codex activity

Chromium at 1366 × 950, using the synthetic App Server activity fixture in
`frontend/tests/activity.spec.ts`. The timeline includes an expanded running
command, the Changes view contains a unified diff, and the dashboard displays
the active job's current activity. Captures use the packaged React frontend.

| View | Screenshot |
| --- | --- |
| Activity (light) | ![Activity overview, plan and timeline](activity-timeline-light.png) |
| Activity (dark) | ![Activity in dark mode](activity-timeline-dark.png) |
| Changes | ![File changes and expanded unified diff](activity-changes-light.png) |
| Statistics | ![Execution statistics and account usage](activity-statistics-light.png) |
| Raw Logs | ![Redacted diagnostic log](activity-raw-logs-light.png) |
| Dashboard | ![Dashboard active job summary](activity-dashboard-light.png) |

## Parallel execution

The packaged Dashboard rendered in Chromium at 1366 × 950. The fixture
shows two independent executions sharing a three-slot worker.
Run the following commands to regenerate both screenshots.

```bash
cd frontend
npm run build
AWS_CAPTURE_PARALLEL_SCREENSHOTS=1 npm test -- --grep 'parallel dashboard'
```

| Theme | Screenshot |
| --- | --- |
| Light | ![Two active jobs and one available execution slot in light mode](parallel-dashboard-light.png) |
| Dark | ![Two active jobs and one available execution slot in dark mode](parallel-dashboard-dark.png) |
