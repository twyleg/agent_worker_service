# Agent Worker Service

An independently deployable GitHub issue and PR review worker for Linux. It uses
a separate GitHub machine account, Git, an authenticated local Codex CLI, a
single serial worker and a browser/REST management interface. Issues and PRs are
the durable manager conversation. The service runs without Agent Worker, a VM,
a separate message broker or a frontend build.

## Install and initialize

Requirements are Python 3.11+, Git, pipx and the Codex CLI installed and
authenticated as the Linux account that will run the service. Check
`git --version`, `codex --version` and `codex login status` on that machine.

Install from a release wheel or from this repository.

```bash
pipx install ./dist/agent_worker_service-VERSION-py3-none-any.whl  # Substitute the wheel's version
# Or, from the source checkout:
pipx install .
agent-worker-service --version
agent-worker-service init --developer MACHINE_ACCOUNT --manager MANAGER_ACCOUNT --allow-unrestricted
agent-worker-service serve
```

The initialization command prompts for the **machine account** GitHub token,
verifies its identity, and generates distinct management and registration
credentials. `--token-stdin` is available for automation. No GitHub token is
accepted as a command-line argument. Without `--allow-unrestricted`, issue
execution fails closed and PR review execution remains available. This choice
is stored in the private identity configuration. The Codex CLI's own
authentication and configuration stay in its normal location.

The default data directory is
`${XDG_STATE_HOME:-$HOME/.local/state}/agent-worker-service`. Override it by
passing `--home /absolute/path` before the subcommand. It contains

- `config/identity.json` with the machine and manager usernames and unrestricted execution opt-in.
- `config/github-token`, `config/management-token` and `config/registration-token` with separate credentials, mode 0600.
- `state/queue.sqlite3` and SQLite WAL files with configuration, repository
  approvals, job history and transitions, assignments, notifications,
  investigations and polling state.
- `state/worker.lock` with the exclusive process lock.
- `state/runs/JOB_ID/` with the structured result, private task context and Codex log.
- `checkouts/OWNER/REPO/` with per-issue development branches and separate detached review checkouts.
- `logs/workflow.log` with redacted rotating service logs.

Directories are private to the service account. To renew the machine token,
stop the worker, replace `config/github-token` with the new machine token
(mode 0600), and restart. The worker verifies the machine identity and
repository permissions before use. To change immutable identity or unrestricted
execution settings, stop the worker and edit the private identity file. Use the
settings page or API for runtime configuration.

### Browser access and trust

The default listen address is `127.0.0.1:8765`. Open
`http://127.0.0.1:8765/` and authenticate using HTTP Basic with username
`admin` and the password stored in `config/management-token`. If the service
runs on a remote Linux machine, forward the port from a trusted local machine.

```bash
ssh -N -L 8765:127.0.0.1:8765 user@service-machine
```

Use the same address for trusted verification and HTTP management. To expose
the service on a network, use an authenticated TLS reverse proxy and restrict
network access. Basic and bearer tokens need encrypted transport outside the
machine. A browser session can manage runtime state, add repositories directly
and remove repositories. Direct registration skips trusted manager-side
verification, so grant management access only to trusted operators who can
approve repositories themselves. The separate registration credential is only
valid for the trusted verification registration endpoint. Browser forms require
a CSRF token. API bearer clients send the
credential explicitly on each request. Job data and logs are escaped in HTML
and known credentials are redacted before display.

**Unrestricted issue execution is a trust decision.** Codex runs as the same
Linux user as the service with `danger-full-access` and approval policy
`never`. It can access that user's home, the service configuration and other
credentials, files and processes available to the user. Run under a dedicated
account or isolated machine with only the machine-account credentials and
repositories you trust. GitHub branch protection and the worker's publication
checks are required. The Codex prompt directs it to make local changes only.
PR review runs explicitly use the read-only Codex sandbox with a detached
checkout pinned to the reviewed SHA. The service owns GitHub writes and Git
pushes. Keep the manager token on a separate trusted machine.

## Approve a repository

Create separate GitHub accounts and credentials.

- Manager token on the trusted machine, scoped to the selected repository,
  with Administration read for classic branch protection, Contents read and
  Metadata read. Manager must have write or administrator access to the repository.
- Machine token on the service machine with the permissions needed for issues,
  PRs, reviews, invitations, notifications and Git HTTPS. For the personal
  repository collaborator workflow, a classic PAT with `repo` (or
  `public_repo` for public repositories) can be used. Add `workflow` if
  assignments require pushes changing GitHub Actions files. Give the machine
  account write collaborator access and keep it out of repository administration.

Configure the default branch and any existing `main` / `master` branches
through GitHub before approval.

- Require pull requests, at least one approving review and code owner approval.
- Dismiss stale approvals on new commits, disable force pushes and branch deletion,
  and remove PR bypass allowances. Administrator bypass is allowed by the inherited verifier.
- Make the final effective CODEOWNERS rule `* @MANAGER_ACCOUNT`, with the
  manager as sole owner. The verifier checks the first existing
  `.github/CODEOWNERS`, `CODEOWNERS` or `docs/CODEOWNERS` on each branch.
  Classic branch protection is required for verification.

Invite the machine account as a write collaborator via GitHub. From the
trusted machine, install the same package and run

```bash
agent-worker-service verify OWNER/REPO \
  --manager MANAGER_ACCOUNT --developer MACHINE_ACCOUNT \
  --service-url http://127.0.0.1:8765
```

The first hidden prompt requests the manager token. After verifying identity,
manager permission, protection and effective CODEOWNERS, the second prompt
requests the separate service registration credential from
`config/registration-token`. The command sends the verified repository name
and identities, authenticated with the registration credential. It never sends
the manager token to the service. Omit `--service-url` to verify without
registration. HTTP connections to non-loopback hosts are rejected by the
verification command. For remote services use HTTPS or SSH forwarding.

Alternatively, open **Repositories** in the web UI, enter `OWNER/REPO` under
**Add a repository directly** and submit the form. This requires the management
credential and skips the manager identity and permission checks, detailed branch
protection verification and CODEOWNERS verification. Use trusted verification
to confirm those policies. HTTP clients can use `POST /api/v1/repositories/direct`
with the management credential and a JSON body containing `repository`.

Both registration methods queue admission for the running service.
The worker independently verifies its machine identity, accepts matching
invitations only for approved repositories, then checks write permission,
absence of admin permission, repository state and visible protection on the
default and main/master branches. The repository page shows pending, ready or
blocked admission and errors. The service repeats observable protection and
eligibility checks during discovery and before execution and publication.
Since machine credentials cannot inspect detailed branch policy, repeat the
trusted verification periodically and whenever repository protection changes.

Remove a repository through the UI or API. Removal revokes eligibility and
cancels its pending job states. A running Codex process is allowed to finish
locally, but the worker will refuse further publication. A removal racing with
an already initiated Git push or GitHub mutation takes effect after that
operation returns. Checkouts and job history are retained. Re-register the
repository to resume work.

## Work through issues and review requests

Assign an open issue to the machine account. The worker checks assigned
issues and associated PRs every 10 seconds by default. Notification polling
has its own schedule and respects GitHub's `X-Poll-Interval` and API rate-limit
cooldowns. Periodic reconciliation (600 seconds by default) recovers missing
notifications and associations. Discovery uses conditional, paginated
requests and persists changes and pending investigations.

Use an `assigned_agent:ID` label to route to the instance configured with that
ID. An instance without an agent ID handles only unlabelled resources.
Ambiguous assignment labels are ineligible. A workflow PR inherits the
owning issue's assignment. Standalone PR reviews require an explicit review
request for the machine account, an open non-draft non-self-authored PR, and
matching agent routing.

The worker processes one job at a time. Issue jobs use the
`agent-worker/issue-N` branch, preserve local work, commit and push changes
through the service, create or update the associated PR, publish a result
and request the manager's review. A structured `waiting` result posts a
clarification question. Manager replies, PR comments and submitted review
feedback (including inline comments) trigger follow-up work. Own comments,
other authors' comments and approvals alone do not trigger work. Closing or
unassigning an issue, transferring its routing or closing the associated PR
prevents new publication. Manager approval and merge happen on GitHub.

Standalone reviews are pinned to the requested head and base, use structured
summary and inline findings, and only attach findings to changed diff lines.
The worker publishes a COMMENT review with the reviewed commit. When the head
changes or the request is withdrawn, a stale result is suppressed. A new review
request or changed head can queue a new review. A base-only change after a
completed review does not repeat it.

The queue and publication fingerprints remain compatible with upstream
`agent-worker:` and `agent-worker-review:` markers. A new database recovers
the latest completed issue publication for an eligible issue from GitHub.
Previously published reviews are recognized by request and commit markers.
If a GitHub mutation succeeds and its response is lost, the worker recovers
the marker or the associated PR before sending subsequent writes. Completed
local results are reused on retries. A failed job can be retried if it is the
latest failed job for its resource, the repository is ready and no active
turn exists. Interrupted running jobs return to the queue on restart.
A local checkout with an unexpected branch, remote or conflicting history is
blocked for manual resolution to protect existing work.

## Management API and browser

The five browser pages are Dashboard, Job history, Job details, Repositories
and Settings. The dashboard shows worker state, active job, last/next poll,
rate-limit cooldown, pending pause, job counts, repository status and errors.
Refresh the page for the latest snapshot. Job details include state
transitions, GitHub links, context and bounded log output.

The REST API is versioned under `/api/v1`. Interactive OpenAPI docs are at
`/docs`, and the schema is at `/openapi.json`. Health and version are public
and contain minimal service metadata. Management operations require a
management bearer credential (or HTTP Basic with a CSRF header for mutation).

| Method | Path | Purpose |
| --- | --- | --- |
| GET | /health | Process health |
| GET | /version | Package and API versions |
| GET | /status | Phase, heartbeat, job, queue, poll schedule, settings, errors |
| GET | /jobs | Paginated history, optional state, repo, kind, offset and limit |
| GET | /jobs/{id} | Context, GitHub links and state transitions |
| GET | /jobs/{id}/logs | Redacted Codex log tail, limit 1–65536 characters |
| POST | /jobs/{id}/retries | Queue eligible failed job |
| GET | /repositories | Repository admission states |
| POST | /repositories | Approve repository with separate registration credential |
| POST | /repositories/direct | Register directly with management authentication |
| DELETE | /repositories/{owner}/{repo} | Revoke approval |
| GET | /config | Identity and desired/effective runtime settings |
| PATCH | /config | Validated partial runtime configuration |
| POST | /polls | Request a poll, respecting cooldowns |
| PATCH | /worker | Set paused state |
| GET | /usage | Codex rate limits or unavailable reason |

Examples from a client with access to the service management token file.
The shell function writes the authorization header to curl's stdin rather
than placing the credential in an argument.

```bash
base=http://127.0.0.1:8765/api/v1
token_file="${XDG_STATE_HOME:-$HOME/.local/state}/agent-worker-service/config/management-token"
management() {
  printf 'Authorization: Bearer %s\n' "$(cat "$token_file")" | curl -fsS -H @- "$@"
}
curl -fsS "$base/health"
curl -fsS "$base/version"
management "$base/status"
management "$base/jobs?state=failed&limit=10"
management -X POST "$base/polls"
management -X PATCH -H 'Content-Type: application/json' -d '{"paused":true}' "$base/worker"
management -X PATCH -H 'Content-Type: application/json' -d '{"model":"gpt-5.4","reasoning_effort":"high","interval":10}' "$base/config"
management "$base/config"
management -X PATCH -H 'Content-Type: application/json' -d '{"paused":false}' "$base/worker"
management "$base/jobs/1/logs?limit=8192"
management -X POST "$base/jobs/1/retries"
management "$base/repositories"
management -X POST -H 'Content-Type: application/json' -d '{"repository":"OWNER/REPO"}' "$base/repositories/direct"
management -X DELETE "$base/repositories/OWNER/REPO"
```

Change runtime fields `interval`, `reconciliation_interval`,
`notification_overlap` (positive integer seconds), `agent_id`, `model` and
`reasoning_effort` (minimal/low/medium/high/xhigh). Null clears model, effort or
agent ID. Model/effort are passed to subsequent Codex invocations as CLI
options. Settings are persisted, with effective settings and pending updates
displayed separately while a job is busy. Pausing prevents the next job claim
while discovery can continue. Multiple poll requests coalesce. A request
received during Codex is handled after its turn and any rate-limit cooldown.
The service uses a heartbeat and independent SQLite read connections while
the execution thread is blocked, so status, history and logs stay available.

## Optional systemd user unit

The package includes `resources/systemd/agent-worker-service.service`. Copy the
packaged unit to `~/.config/systemd/user/agent-worker-service.service`. The
checkout path is shown below. The default ExecStart assumes pipx's executable
is in `~/.local/bin`. Adjust the PATH for Codex if needed and the ExecStart
`--home` option for nondefault storage.

```bash
mkdir -p ~/.config/systemd/user
cp agent_worker_service/resources/systemd/agent-worker-service.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agent-worker-service.service
systemctl --user status agent-worker-service.service
journalctl --user -u agent-worker-service.service -f
```

To run after logout, configure user lingering with the machine administrator if
required. Exactly one process holds the state-directory lock. Avoid multiple
Uvicorn workers or multiple service processes using the same state directory.
A graceful SIGTERM stops accepting work, lets the active turn and publication
finish or retains its state for safe retry, then releases the lock. The user
unit allows three hours for shutdown (Codex turns have a two-hour limit plus
Git/GitHub operations).

## Upgrade, backup, rollback and old-worker cutover

1. Stop the old GitHub worker and confirm it is inactive. In the old
   installation, use `agent_worker github stop`. Back up its old guest
   configuration, queue, run results, checkout directories and logs. Keep the
   original directory untouched and do not start both workers on the same
   machine-account assignments.
2. Install and initialize the new service in its own directory, verify each
   repository with the trusted command and start it. Use the browser or API
   to pause while checking admission and recovered job history. To pause
   before registration, start the service with no repositories, then pause
   it before registering.
3. Eligible issue publications and associated workflow branches/PRs can be
   recovered from GitHub, as can still-relevant standalone review markers.
   Manager feedback added after the most recent publication triggers one new
   turn. Local-only unpublished changes, failed Codex outputs, prior queue
   transitions and deferred investigations in old local state cannot be
   recovered from GitHub. Save and resolve those manually before cutover.
4. For regular upgrades, pause, stop via systemd or SIGTERM, wait until the
   worker has exited, and make a private backup of the entire data directory
   with the database, WAL files, configuration, logs and checkouts. Backup
   contains credentials. Keep it access-restricted. Save the installed wheel.
   Upgrade with `pipx install --force NEW_WHEEL`, then start and verify.
5. For rollback, stop the new service, retain its current data directory as
   a separate backup, restore the previous backup to the original path and
   install the previous wheel. Resume after checking GitHub publications and
   branch state. Restoring a backup cannot undo writes already sent to GitHub,
   so marker recovery and fast-forward checks remain important. To return to
   the legacy worker, stop this service and restart the backed-up old worker
   only after verifying its assignments and checkout state.

## Development and verification

Create a fresh virtual environment from the repository root and install the
service and all development tools in editable mode.

**Bash**

```bash
python -m venv venv
source venv/bin/activate
pip install -e '.[dev]'
```

**Fish**

```fish
python -m venv venv
source venv/bin/activate.fish
pip install -e '.[dev]'
```

An editable installation uses Python source files directly from the checkout,
so changes are available to subsequent invocations without reinstalling. The
`agent-worker-service` console entry point and `python -m agent_worker_service`
are available anywhere while the environment is active. Rerun the installation
command after changing package metadata, dependencies or entry points.

Development dependencies are defined in `pyproject.toml`. Install an
individual extra to work with a smaller set of tools.

| Extra | Tools | Installation |
| --- | --- | --- |
| `test` | pytest, HTTPX, build | `pip install -e '.[test]'` |
| `lint` | Black, Ruff | `pip install -e '.[lint]'` |
| `type` | mypy | `pip install -e '.[type]'` |
| `docs` | Sphinx, Sphinx RTD theme | `pip install -e '.[docs]'` |
| `dev` | All four extras, tox, Twine | `pip install -e '.[dev]'` |

Use `pip install .` for a regular installation or `pip install -e .` for an
editable installation with only the service's runtime dependencies.

Run tests through tox from the repository root.

```bash
tox
```

Tox builds and installs the service wheel with the `test` extra in pytest
environments. The CLI smoke check uses only runtime dependencies. A plain
`tox` runs Python 3.11, 3.12, 3.13 and 3.14 and the installed CLI smoke check.
These interpreters must be available on `PATH`.
For local development with fewer interpreters, select the environments you
have installed.

```bash
tox -e pytest                            # Current interpreter
tox -e pytest -- tests/test_service.py    # Focused pytest run
tox -e py311                             # Specific Python version
tox -e py314,cli                         # Local subset
tox -e cli                               # Installed CLI and asset checks
```

Pytest arguments are forwarded after `--`. The CLI check exercises the
console entry point, module invocation, help, version and packaged HTML,
CSS and systemd unit from an independent wheel installation. CI runs all
four Python environments and the CLI check once on Linux without live
credentials. Missing required interpreters fail their matrix jobs.

Versioneer derives the package and running service version from Git using
unprefixed release tags such as `0.1.0`, following the original project's
convention. Untagged checkouts report a development version including the
commit hash. Use a full Git checkout with tags when building releases.
The build embeds the calculated version in the wheel and source distribution,
so installed packages can report their version independently of Git.
The build configuration remains in `pyproject.toml`, with a minimal `setup.py`
for Versioneer's setuptools hooks.

Packaged resources live under `agent_worker_service/resources/`, with
`templates/`, `static/` and `systemd/` subdirectories. Existing installed
systemd units can continue to be used during an upgrade. Start with a clean
generated `build/` directory when rebuilding a checkout with the old resource
layout to avoid including stale files in the wheel.

The CLI uses `simple-python-app` 0.4.1 for command registration and dispatch.
Existing commands, options, exit codes, credential prompts, service data
directories and the systemd unit work with this release. Upgrade with the
normal procedure above. No service state or configuration migration is needed.

Tests use local HTTP servers for the real PyGithub adapter, fake GitHub representations
for workflow tests, temporary Git repositories and a fake Codex executable.
The end-to-end service test registers a repository through the authenticated
HTTP API, discovers an issue, runs the executable, checks a responsive browser
and API during execution, publishes the result, restarts, recovers in a fresh
database and processes one follow-up turn. Other coverage includes
authentication, CSRF, admission, revocation during execution, settings,
redaction, pause/resume, retries and duplicate-worker locking.

Live compatibility checks still require a real GitHub machine/manager account
and a real authenticated Codex installation, including actual invitation
acceptance, protected-branch permissions, review-request behavior and
account-specific usage availability.

## Source and license

This standalone package is derived from [twyleg/agent_worker at
98e365f864bc4e454c0551447782732bc3f66100](https://github.com/twyleg/agent_worker/tree/98e365f864bc4e454c0551447782732bc3f66100).
Upstream copyright (C) 2024 twyleg (Torsten Wylegala). See LICENSE and NOTICE.
The upstream GNU GPLv3 license applies to the adaptations.

| Upstream source | Standalone implementation |
| --- | --- |
| agent_worker/guest/github_workflow.py | context.py, queue.py, discovery.py, workflow.py, git_operations.py, executor.py, runtime.py |
| agent_worker/guest/github_client.py | github_client.py (PyGithub API, discovery validators, pagination, rate limits, credentials) |
| agent_worker/guest/github_review.py | github_review.py (review context, read-only runs, inline validation and markers) |
| agent_worker/guest/git_credential.py | git_credential.py (temporary HTTPS helper using the service token file) |
| agent_worker/guest/codex_usage.py | codex_usage.py (Codex app-server rate limit reporting) |
| agent_worker/github.py | protection.py (observable machine checks and trusted manager verification) |
| agent_worker/guest/dashboard.py, README.md | Behavior references for the new Jinja2 web interface and this documentation |

The seven upstream GitHub/Codex test modules listed in issue #1 are carried
over with imports and fixtures adapted. VM/SSH upload, guest bootstrap and
service installation, host CLI dispatch, host configuration and dashboard
text/status-file assertions are intentionally omitted. Their relevant
operations are exercised through the new service APIs, browser, trusted verify
command and tests. The standalone service has no old Agent Worker dependency,
VM control, SSH orchestration, tmux integration, host upgrade or settings
distribution.
