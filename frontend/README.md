# Management frontend

Use Node.js 22.22.1 (the CI version) and npm in this directory.

```sh
npm ci
npm run dev
```

Start the locally configured FastAPI service separately with
`agent-worker-service serve`. Visit the loopback address printed by Vite.
The dev server provides React hot reload and proxies `/api`, including
`/api/v1/ws`, and the OpenAPI documentation to `127.0.0.1:8765`.
For a different backend port, run `AWS_DEV_PORT=8877 npm run dev`.
The proxy preserves the original Host and Origin for socket validation.
Use the normal admin login. Use a disposable service for development since
controls affect the connected instance. No Python reinstall or production
rebuild is needed during hot reload.

## Build and test

```sh
npm ci
npm run build
npx playwright install chromium --only-shell
npm test
```

On Linux the browser installation may need `--with-deps`. The build
type-checks source and tests, then replaces
`../agent_worker_service/resources/frontend/` with the production entry
point, theme initializer, hashed JS, CSS, local icon fonts and licenses.
Include the entire regenerated directory and any lockfile changes in the
same commit as the source. CI rebuilds and checks for changed, deleted and
untracked assets. Run `npx prettier --write src tests` for formatting.

Playwright runs the built application with local fixtures for HTTP and
WebSocket traffic. No service credentials, Codex or GitHub access are needed.
Run `tox` from the repository root for Python and installed-wheel coverage.
For visual comparisons see [the migration screenshots](../docs/frontend/README.md).

## Data flow

- `src/main.tsx` owns the shared header, React Router routes, connection and
  theme control. `public/theme.js` runs before styles load and applies the
  saved `agent-worker-theme` preference to Bootstrap's `data-bs-theme`.
  System mode follows the OS color scheme.
- `src/api/types.ts` defines REST response shapes. `client.ts` uses same-origin
  browser authentication. It requests a fresh CSRF token from `/api/v1/session`
  for writes, coalescing concurrent session requests. Never put management
  credentials in storage, URLs, build variables or source.
- `src/api/live.ts` shares a socket across routes. Each resource subscribes to
  the relevant topics, coalesces bursts, serializes reads and cancels work
  on unmount or a URL change. Sync refreshes mounted resources on reconnect.
  Heartbeats update directly. App Server connection and active turn changes
  invalidate worker status. The header and dashboard share the Codex usage
  resource, which refreshes on rate-limit notifications and every minute.
- `src/pages/` holds workflow views. Job filters and offsets live in the URL.
  Settings track a draft and its original desired values separately from the
  latest configuration. Save sends only changed fields. A changed baseline
  blocks saving until the operator reloads or discards edits.
- Repository rows use the immutable GitHub repository ID, so expanded details
  survive a transfer. The service supplies ownership, observed protection and
  admission status. The React view shows the administrator and protection
  exceptions for a verified personal owner. The observed protection can be
  enabled, missing or unknown independently of the exemption.
  `repositories.changed` refreshes these details after admission or ownership
  changes. Reconciliation and publication use the same machine-side policy as
  inventory discovery. Trusted CLI verification checks the external policy.
- `src/components/` holds shared controls and the bounded incremental log
  viewer. Log data is appended as text using the server cursor. The viewer
  preserves the scroll position while older output is being inspected.
- `src/api/activity.ts` maintains a bounded live timeline using the attempt
  and revision cursor from the activity endpoint. It subscribes to scoped
  activity invalidations and syncs on reconnect. `Activity.tsx` renders the
  implementation plan, expandable activity entries and captured diffs, and
  `Statistics.tsx` shows attempt measurements and account-wide usage changes.
  Agent messages use React Markdown with HTML and remote image rendering
  disabled. The Activity, Changes, Statistics and Raw Logs tabs retain their
  view state during updates. Earlier timeline pages use sequence cursors;
  the dashboard requests a summary without downloading timeline entries.

For reproducible screenshots of structured activity, run
`AWS_CAPTURE_ACTIVITY_SCREENSHOTS=1 npm test -- --grep 'capture rendered activity views'`
after building the packaged frontend. The fixture uses synthetic job activity
and requires no live model or GitHub traffic.

FastAPI serves the entry point on browser routes. Production uses the files
included by setuptools in both wheels and source distributions. A pipx Git
install, including the managed A/B candidate, needs only the Python package
and its usual runtime prerequisites. Each slot carries its own matching UI.
