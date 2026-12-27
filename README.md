# Agent Worker Service

An independently deployable GitHub issue and PR review worker for Linux. It uses
a separate GitHub machine account, Git, an authenticated local Codex CLI, a
single coordinating worker and a browser/REST management interface. Issues and PRs are
the durable manager conversation. The service runs without Agent Worker, a VM,
a separate message broker or a production Node.js installation.

## Install and initialize

Requirements are Python 3.11+, Git, pipx and Codex CLI 0.180.0 or newer installed and
authenticated as the Linux account that will run the service. Check
`git --version`, `codex --version` and `codex login status` on that machine.

Install from a release wheel or from this repository.

```bash
pipx install ./dist/agent_worker_service-VERSION-py3-none-any.whl  # Substitute the wheel's version
# Or, from the source checkout:
pipx install .
# Or install an exact upstream revision (replace COMMIT_SHA):
# pipx install "git+https://github.com/twyleg/agent_worker_service.git@COMMIT_SHA"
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
  inventory, blacklist, invitation history and trust identities, job history and transitions, assignments, notifications,
  investigations and polling state.
- `state/worker.lock` with the exclusive process lock.
- `state/runs/JOB_ID/` with the validated structured result, redacted Codex log,
  execution telemetry and `codex-session.json` recording thread/turn request intent and IDs.
- `state/codex-conversations/` with private per-conversation mappings, checkout
  compatibility information and discussion version hashes. Codex stores the
  actual conversation history in its normal persistent `CODEX_HOME`.
- `checkouts/@REPOSITORY_ID/` with per-issue development branches and separate detached review checkouts. Migrated checkouts retain their existing paths.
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
machine. A browser session can manage runtime state, local repository monitoring and
GitHub invitations. Grant management access only to trusted operators. The separate registration credential is only
valid for the trusted verification registration endpoint. Browser writes require
an X-CSRF-Token header. API bearer clients send the
credential explicitly on each request. Job data and logs are escaped in HTML
and known credentials are redacted before display.

**Unrestricted issue execution is a trust decision.** When explicitly enabled
for both the instance and repository, Codex runs as the same Linux user as
the service with `danger-full-access` and approval policy `never`. It can access that user's home, the service configuration and other
credentials, files and processes available to the user. Run under a dedicated
account or isolated machine with only the machine-account credentials and
repositories you trust. GitHub branch protection and the worker's publication
checks are required. The Codex prompt directs it to make local changes only.
PR review runs explicitly use the read-only Codex sandbox with a detached
checkout pinned to the reviewed SHA. The service owns GitHub writes and Git
pushes. Keep the manager token on a separate trusted machine.

## Discover and monitor repositories

Create separate GitHub accounts and credentials.

- Manager token on the trusted machine, scoped to the selected repository,
  with Administration read for classic branch protection, Contents read and
  Metadata read. Manager must have write or administrator access to the repository.
- Machine token on the service machine with the permissions needed for issues,
  PRs, reviews, invitations, notifications and Git HTTPS. For the personal
  repository collaborator workflow, a classic PAT with `repo` (or
  `public_repo` for public repositories) can be used. Add `workflow` if
  assignments require pushes changing GitHub Actions files. For repositories
  owned by another user or an organization, give the machine account write
  collaborator access and keep it out of repository administration.

For externally owned repositories, configure the default branch and any
existing `main` / `master` branches through GitHub before approval.

- Require pull requests, at least one approving review and code owner approval.
- Dismiss stale approvals on new commits, disable force pushes and branch deletion,
  and remove PR bypass allowances. Administrator bypass is allowed by the inherited verifier.
- Make the final effective CODEOWNERS rule `* @MANAGER_ACCOUNT`, with the
  manager as sole owner. The verifier checks the first existing
  `.github/CODEOWNERS`, `CODEOWNERS` or `docs/CODEOWNERS` on each branch.
  Classic branch protection is required for verification.

Invite the machine account as a write collaborator via GitHub. From a trusted
machine, verify the manager's access, protection and effective CODEOWNERS.

```bash
agent-worker-service verify OWNER/REPO \
  --manager MANAGER_ACCOUNT --developer MACHINE_ACCOUNT
```

This command uses the manager token locally. Continue to verify detailed branch
policy on a trusted machine when protection changes. The worker independently
authenticates its machine token and checks repository state and write access.
For externally owned repositories it also checks for non-admin permissions
and visible protection on the default and any existing `main` or `master` branches.
Unknown protection status blocks admission when protection is required.

### Prepare a repository in the machine account's namespace

Create the repository under the machine account and add an initial commit.
The worker verifies personal ownership by comparing the GitHub repository
owner's numeric user ID with the authenticated machine account's user ID.
Organization repositories and repositories with unverified ownership follow
the external admission rules.

The machine account may have administrator privileges on its own repositories.
Branch protection and manager-side protection verification are optional for
those repositories. Monitoring, write access, assignment and execution
authorization are still required. The worker publishes implementation changes
through a separate branch and pull request. Give the manager access to the
repository so the worker can request their review. GitHub enforces any existing
protection rules. Agent-owned repositories do not provide the same GitHub-enforced
protection boundary as externally owned repositories with correctly configured
permissions and branch protection.

After the agent prepares the project, transfer it to the manager through
GitHub. Set up branch protection and grant the machine account non-admin write
access under the new owner. Discovery reevaluates admission automatically.
If access is revoked or the new permissions or protection do not meet the
policy, execution and further publication are blocked. Satisfying the external
policy restores eligibility on a subsequent discovery without re-registering
the repository or restarting the service.

### Repository inventory

The worker inventories repositories at startup using the authenticated
`GET /user/repos` endpoint with ownership, collaboration and organization
membership affiliations, for both public and private repositories. Public
repositories outside those affiliations are excluded. The default discovery
interval is 60 seconds, separate from the issue and notification intervals.
The repository page shows access, effective permissions, monitoring state,
last discovery and the local execution opt-in. Expand a repository to see
its owner, admission status and branch protection. The protection exemption
and observed protection status appear separately for agent-owned repositories.
The column filters update the
inventory immediately. Open the visibility, permissions or monitoring dropdown
to select multiple values. A repository must match at least one selection in
each filtered column. A dropdown with no selections shows all values.
Use the two checkboxes at the
right of each row to enable monitoring or allow unrestricted execution.
Use **Refresh repositories**
to request discovery immediately. Full paginated responses are collected and
validated before updating the database. A failed refresh retains the last
successful inventory. API cooldowns defer discovery and issue polling.
A dedicated access scheduler services repository and invitation deadlines even
while Codex is running. Changes to a running repository's name revoke its old
name immediately, with job history migration deferred until the turn ends.

### Blacklist and execution settings

Newly accessible repositories are eligible by default once their admission
checks pass. Archived, disabled or inaccessible repositories and repositories
without write access cannot start jobs. The local blacklist applies to all
repositories. Clear **Enable monitoring** to blacklist
a repository and check it to remove the repository from the blacklist.
Blacklisting takes effect immediately, retains queued jobs, history and
checkouts, and prevents new discovery and claims. Running Codex processes can
finish locally. Subsequent publication is prevented; revocation is serialized
with each irreversible GitHub write or Git push. Existing assignment and
deduplication rules continue to apply after re-enabling monitoring.

Repository IDs identify inventory entries across transfers, renames and access
loss. Transfers preserve repository configuration, jobs and their history,
checkouts and Codex conversation associations. The worker checks current
admission before every remote publication operation. A transfer detected during
a turn can leave a completed result and logs locally while blocking further
publication. Repositories are never removed from GitHub by local monitoring changes.
New repositories use the workspace-write Codex sandbox when issue execution
is enabled for the instance. Operators can explicitly enable unrestricted
execution in the repository page for repositories they trust, provided the
instance was initialized with `--allow-unrestricted`. Invitation acceptance
and repository discovery never enable that repository opt-in automatically.
PR reviews remain read-only.

### Migration and initial synchronization

On first startup after upgrading, the service adds inventory fields to the
existing SQLite state and reconciles prior watchlist entries by name with
GitHub repository IDs, including old names that GitHub redirects after a transfer.
Ambiguous legacy name collisions are reported and require reconciliation before
monitoring can resume. Existing approvals retain their repository execution
opt-in, job history, results and checkout paths. The old watchlist physically
deleted removed entries, so exclusions deleted by older versions cannot be
recovered reliably. Use the dashboard blacklist to record those exclusions
again. Existing access without a watchlist entry becomes eligible.

The first discovery uses the same assigned-open-issue baseline and notification
investigations as normal polling. Existing publication
fingerprints and review markers identify completed turns. Historical comments
are collected as context for currently eligible, unpublished work and are
never treated as individual new jobs. Manager feedback changing a published
fingerprint remains legitimate pending work. Previously processed notifications
and local job history remain in SQLite. New monitoring and re-enabling use
this same baseline.

The inventory schema migration introduced managed state generation 2.
Persistent Codex execution advances the recovery contract to generation 3.
A generation 1 or 2 managed A/B installation must be stopped and upgraded
offline, with a consistent backup of its state directory and checkout data. Record the current service home, listener and
enablement, then uninstall the old managed integration using its existing
`systemd uninstall` command (this stops the service and preserves its data).
After backing up the private data directory, install the new wheel using
`pipx install --force NEW_WHEEL` and reinstall the integration with the saved
home and listener options. Restore the desired enablement and start the service;
do not reinitialize the credentials. The existing managed updater intentionally
rejects cross-generation activation and rollback. Restart the upgraded service
against the existing data directory to perform any legacy inventory migration.
Generation 2 databases require no SQLite schema change for Codex execution.
The new fields are added lazily to the existing execution JSON, and the
conversation mappings and journals are created on demand. A generation 2
executor cannot reconcile an uncertain App Server turn, so the existing A/B
compatibility check rejects activation or rollback across this boundary.
Subsequent managed updates within generation 3 can use the normal procedure.
Back up the service's persistent Codex history as well as AWS state when moving
to a new host. Retain the existing Codex authentication and configuration.

The legacy registration endpoints and `verify --service-url` remain available
for existing clients as inventory refresh requests. Registration does not grant
access, clear a blacklist or approve invitations. The legacy delete endpoint
now blacklists the repository locally.

### Repository invitations

Under **Settings**, the invitation manager role and automatic acceptance are
both disabled by default. Enable the manager role on only one AWS instance per
authenticated GitHub account. Each instance has its own persistent settings
and blacklist and independently applies normal issue and review assignment
rules. The invitation manager role has no effect on job routing.

The invitation polling interval defaults to 60 seconds. Pending repository
invitations appear in Settings along with inviter, repository, permission,
creation time and trust status. Use **Refresh invitations** to request a new
list. The manager instance can accept an invitation or decline it after
explicit confirmation. With automatic acceptance enabled, it accepts only
invitations whose current inviter's immutable GitHub user ID is on the trusted
inviter list. Trust is independent of repository ownership. Unknown or
untrusted invitations remain pending. A manual acceptance never adds trust.
The trusted list accepts GitHub usernames, resolves them to account IDs, and
deduplicates across username changes. Removing a trusted user affects future
automatic acceptance only. Invitation history records processing time,
automatic/manual decisions, withdrawals or external processing that can no
longer be distinguished, and errors.

Successful acceptance requests immediate inventory discovery. API failures
leave pending invitations available for retry; the worker re-fetches the
current invitation before acting so a withdrawn or previously processed
invitation cannot be processed again. Organization membership invitations
are outside this workflow.

Automatic acceptance expands the set of repositories whose content Codex may
read. Only trust inviters whose judgment you trust, restrict access to the
management credential, and review repository protections before granting
unrestricted execution. The registration credential and manager-side
verification cannot accept invitations or modify trust settings.

```mermaid
flowchart TD
    Start[Startup or discovery deadline] --> Inventory[Fetch complete authenticated repository list]
    Manual[Dashboard refresh] --> Inventory
    Inventory --> Complete{Complete refresh?}
    Complete -->|No| Retain[Keep last successful inventory and retry later]
    Complete -->|Yes| Reconcile[Reconcile GitHub IDs and access]
    Reconcile --> Admission{Write access, protected branches and monitoring enabled?}
    Admission -->|Yes| Poll[Existing assignment and notification discovery]
    Admission -->|No| Block[Retain inventory and job history; block claims]
    Invitation[Invitation deadline or refresh] --> Pending[Fetch pending repository invitations]
    Pending --> Trust{Manager role and automatic acceptance and trusted inviter?}
    Trust -->|No| Review[Display pending invitation]
    Trust -->|Yes| Current[Revalidate invitation identity]
    Review -->|Authorized manual decision| Current
    Current --> Decision[Accept or explicitly decline]
    Decision --> History[Record outcome]
    History -->|Accepted| Inventory
```

## Work through issues and review requests

Assign an open issue to the machine account. The worker checks assigned
issues and associated PRs every 10 seconds by default. Notification polling
has its own schedule and respects GitHub's `X-Poll-Interval` and API rate-limit
cooldowns. Discovery uses conditional, paginated requests and persists changes
and pending investigations. Missed events or inconsistent job states that normal
polling cannot recover may require manual repository reconciliation.

On the Repositories page, expand an accessible, monitored repository using
its chevron and select **Reconcile**. The expanded details show the last
successful reconciliation, current operation, elapsed time, result and errors.
The monitoring and unrestricted execution checkboxes are available directly
in the overview, with descriptions on the column icons. The expanded
reconciliation log updates live with timestamped investigation steps, job
counts, retry information and the final outcome. The latest request's log
is retained across restarts and retries (up to 65,536 characters) and
replaced when a new request is accepted.
The worker re-investigates that repository's eligible issues and open pull
requests, using existing job deduplication and assignment checks.
Closure checks record HTTP 404 and 410 as an unavailable issue and clear the
pending check while preserving job history. Temporary closure-check failures
stay pending for polling to retry and are logged if encountered during reconciliation.
Requests coalesce per repository, can run alongside active Codex jobs, and
resume after API cooldowns or temporary failures. The dashboard shows progress,
pending requests, results and errors. The last successful reconciliation is persisted
per GitHub repository identity. Requests for blacklisted or inaccessible
repositories cannot be started. Clear **Enable monitoring** to cancel a pending request.

There is no periodic full reconciliation. On upgrade, the obsolete
`reconciliation_interval` setting is removed from persisted runtime settings.
Existing startup recovery, targeted investigations and polling schedules remain
available.

Use an `assigned_agent:ID` label to route to the instance configured with that
ID. An instance without an agent ID handles only unlabelled resources.
Ambiguous assignment labels are ineligible. A workflow PR inherits the
owning issue's assignment. Standalone PR reviews require an explicit review
request for the machine account, an open non-draft non-self-authored PR, and
matching agent routing.

Issue jobs use the
`agent-worker/issue-N` branch, preserve local work, commit and push changes
through the service, create or update the associated PR, publish a result
and request the manager's review. A structured `waiting` result posts a
clarification question. Manager replies, PR comments and submitted review
feedback (including inline comments) trigger follow-up work. Own comments,
other authors' comments and approvals alone do not trigger work. Closing or
unassigning an issue, transferring its routing or closing the associated PR
prevents new publication. Manager approval and merge happen on GitHub.
When an issue disappears from the open assigned feed, the worker verifies its
closure. Completed issues show their latest job as `done`. Unassignment,
transfer and closure as not planned retain `cancelled` status. On upgrade,
the worker also checks previously cancelled latest jobs with a recorded
review publication. Verification retries after temporary GitHub failures.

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
turn exists. On restart, the worker recovers each interrupted attempt
independently. It preserves checkout contents and the recorded attempt, and
reuses any validated result for pending publication. A job with an uncertain
Codex request is checked against its journal and thread history before reuse.
A local checkout with an unexpected branch, remote or conflicting history is
blocked for manual resolution to protect existing work.

### Parallel execution

**Settings → Codex → Maximum concurrent jobs** controls how many jobs can
execute at once. Set a positive whole number. Existing installations and new
ones start with `max_concurrent_jobs: 1`. The setting persists and applies
without a restart. Raising it makes room for more jobs. Lowering it lets all
current jobs finish and defers claims until active work falls below the new
limit. Model and effort defaults apply to subsequent jobs. Label overrides,
resolved configuration and the checkout are specific to each execution.

`Runtime` coordinates one discovery loop and one `JobScheduler`. Responsibility,
notification, inventory and invitation polling retain their schedules and
share the GitHub client's conditional caches and rate-limit cooldown.
`Queue.claim` chooses the oldest eligible job in a short SQLite transaction.
Each slot reserves one resource by immutable GitHub repository ID, resource
type and number. Different issues and pull requests in the same repository
can run together. Follow-ups for the same resource wait until its slot
releases the checkout. The global limit applies across all repositories.
Pending issue and pull request investigations hold the corresponding
resource and any issue linked to that pull request. Pending closure checks
do not hold queued jobs. Repository admission failures block the repository.
Job History shows why each queued job is waiting, including an occupied
resource or full global capacity.

The checkout stays reserved even when discovery supersedes or cancels an
active job. Before publishing, the worker rechecks feedback, assignment and
repository admission. It serializes revocation with each irreversible
mutation. Discovery and publication coordinate per resource. When a review
uses an issue's workflow branch as its head or base, the worker also locks
that branch's issue while it rechecks the revision and submits the review.
Repository renames and transfers defer history migration until all of that
repository's slots have drained. This change uses the existing SQLite schema
and preserves stored jobs and publication markers.

GitHub API calls share one request lock. During a GitHub cooldown,
new claims wait and active Codex turns can finish. A completed result stays
with its slot while publication is rate-limited and is reused when the
cooldown expires. Worker shutdown and managed activation wait for those slots.
Unrestricted Codex execution retains the service account's filesystem permissions.

## Management API and browser

The five browser pages are Dashboard, Job history, Job details, Repositories
and Settings. The dashboard highlights the current worker state in green among
fixed state icons, with labels on hover. The Dashboard shows occupied and
available slots. Each active row links to the corresponding job and shows its
latest recorded activity and elapsed
execution time. The dashboard also shows pending pause,
job counts, repository status and errors. The last/next poll, heartbeat and
rate-limit cooldown appear in the collapsed-by-default Current activity panel
below Recent jobs. The Worker card shows the Codex App Server connection state.
Current activity includes the CLI version, process uptime, last connection
error and active thread and turn IDs. Starting, restarting or incompatible
connections leave queued execution jobs waiting for a usable App Server.
Publication of already validated results can continue independently.

The Resource usage panel shows CPU utilization across all logical CPUs, used
memory and swap, and disk usage for the filesystem that contains the service
directory. It refreshes every five seconds while the dashboard is open.
The sticky header shows Codex service account usage on every page. It shows
the weekly percentage and includes the 5-hour percentage when available.
The dashboard's Codex usage panel also shows reset times. Both views refresh
on load, every minute and when Codex reports a rate-limit change. The web
interface displays dates and times as `DD.MM.YYYY HH:mm:ss` in the browser's
local time zone.
Settings groups configuration into General, Codex, GitHub and Software Update.
General shows read-only identity and editable worker settings. GitHub groups
discovery, trusted inviters and invitations. Monitoring and manual reconciliation
remain on Repositories. Save and Discard apply to edits across configuration
tabs. Pending changes show the effective settings until the worker applies them.
Under Codex, the model selector retrieves available models from the local Codex
app-server. Choose a model or CLI default and select Save settings to apply the
configuration between jobs. If model discovery is unavailable, the model can
still be entered manually.
The header's theme selector supports light, dark and system appearance and
remembers the preference in the browser.
All five pages update automatically while connected. The header indicates
connection status and provides a manual refresh link when necessary. Job
history retains filters and pagination, and job details preserve state transitions,
GitHub links, context, execution controls and configuration. Four execution tabs
organize the information:

- **Activity** (default) shows the execution status, elapsed time, current
  operation, file and token counts, Codex's implementation plan when supplied,
  and a chronological, expandable timeline of messages, commands, file changes,
  tools, warnings and lifecycle events. The view updates existing entries as
  output arrives. Earlier activity is available by page.
- **Changes** displays captured checkout modifications for the selected attempt,
  with repository-relative paths, file status and bounded unified diffs.
  The snapshot is captured during the turn and finalized before publication.
  Changes already present at the start of an attempt are identified.
- **Statistics** shows measurements across attempts, effective configuration,
  thread and turn IDs, and per-turn tokens. Account-wide estimates are
  omitted from attempts with overlapping Codex usage measurement windows.
- **Raw Logs** provides the existing incremental, redacted diagnostic output.

Select an attempt to inspect its retained plan, timeline and file changes.
The activity and log views follow the newest output when scrolled to the
bottom. Scroll up to inspect earlier entries, or use **Jump to latest** to
resume following. Historical jobs without structured recordings still show
their existing context, statistics and logs. Settings retain unsaved edits and offer
to load the latest desired configuration if another session changes it.

### Issue-specific Codex configuration

Add `model:<model_id>` and/or `reasoning:<reasoning_effort>` labels to an
assigned issue. For example, `model:gpt-6.2-sol` and `reasoning:high` request
that model and high reasoning effort for the issue. Each prefix may occur at
most once. Labels are case-sensitive, and model identifiers must be nonempty
without whitespace. Reasoning values use Codex effort names such as `minimal`, `low`, `medium`,
`high`, and `xhigh`. The installed CLI catalog determines supported values.

Each label independently overrides the corresponding service setting. Without
a label, the service setting applies, or the Codex default if it is unset.
The worker reads current issue labels when starting each new job and stores the
resolved configuration with the job. A label change alone does not queue work.
To change the next turn, edit or remove the labels and write a manager comment
(or submit PR feedback). Running jobs retain their selected options. Each job
uses an App Server turn with explicit model and effort overrides. Follow-ups
resume compatible stored threads and send the current GitHub metadata plus
new or changed discussion. The global Codex configuration is untouched.
Independent PR reviews resolve the current PR labels and service defaults in
their own read-only conversation.

Available models and effort combinations depend on the installed Codex CLI
and authenticated account. The worker checks the local app-server model catalog
and reported effort capabilities when available, without a model invocation.
If discovery is unavailable, the worker handles configuration errors reported
by Codex during execution. Ambiguous, malformed or unsupported configurations
produce a failed job and an issue comment with correction instructions. No
alternative model is requested and the job is not automatically executed again.
Adjust or remove the labels and write a new manager comment to try again.

```mermaid
flowchart TD
    Claim[Claim issue job from monitored inventory] --> Refresh[Refresh issue and eligibility]
    Refresh --> Resolve[Resolve current labels and service defaults]
    Resolve --> Prepare[Prepare checkout]
    Prepare --> Validate{Configuration valid?}
    Validate -->|No| Reject[Record failed job and publish error]
    Validate -->|Yes| Defaults[Resolve current Codex defaults]
    Defaults --> Inspect{Compatible completed thread?}
    Inspect -->|Yes| Resume[thread/read and thread/resume]
    Inspect -->|No| Start[Record recovery reason and thread/start]
    Resume --> Intent[Persist thread and turn intent]
    Start --> Intent
    Intent --> Execute[turn/start with explicit cwd, policy, model, effort and outputSchema]
    Execute --> Events[Stream job-specific items and token usage]
    Execute -->|Configuration rejection| Reject
    Events --> Complete{Completed turn and valid structured result?}
    Complete -->|No| Failure[Record failure or uncertainty and preserve checkout]
    Complete -->|Yes| Save[Persist validated result]
    Save --> Publish[Recheck eligibility and publish result]
    Reject --> Feedback[Manager corrects labels and comments]
    Feedback --> Claim
```

The job details page and optional `execution.configuration` API metadata show
requested values, their sources, and configuration errors. Unspecified CLI
options are displayed as Codex defaults. The selected model and reasoning
effort are recorded separately for each attempt, including explicit turn
overrides and model rerouting notifications when reported. Account catalog
membership alone does not establish entitlement to use a model. Existing records without configuration
metadata remain readable. Configuration stays attached to its original job,
including during publication recovery. A final configuration failure uses the
existing version 2 publication marker with the additional `failed` state,
which prevents the same feedback from triggering execution again.

### Persistent Codex App Server

AWS directly starts one local `codex app-server` process when the service
starts. The client initializes the stdio connection once, correlates concurrent
JSON-RPC requests by ID, and independently dispatches notifications to the
thread and turn associated with each job. Account, model catalog and usage
queries share the same process while execution is active. The standalone
usage command opens its own temporary connection outside the running service's
process.

```mermaid
flowchart LR
    Runtime --> Discovery[DiscoveryWorker]
    Runtime --> Access[Repository and invitation inventory]
    Discovery --> Queue[Persistent Queue]
    Runtime --> Scheduler[JobScheduler]
    Scheduler -->|Queue.claim| Queue
    Scheduler --> SlotA[ExecutionSlot · repository A]
    Scheduler --> SlotB[ExecutionSlot · repository B]
    SlotA --> Execution[JobExecution]
    SlotB --> Execution
    Execution --> Executor[LocalExecutor]
    Execution --> GitHub[Git and GitHub publication]
    Executor --> Conversation[ConversationExecution]
    Conversation --> Client[CodexAppServerClient]
    Conversation --> Runs[Per-job journal, result, telemetry and log]
    Web[Authenticated FastAPI REST] --> Client
    Client <-->|JSON-RPC over stdio| Codex[Persistent codex app-server]
    Codex --> Issue[Repository A thread and turn]
    Codex --> Review[Repository B thread and turn]
```

Thread identities use GitHub repository and resource IDs when available.
The worker checks the latest stored turn, checkout path and ancestry,
reopening state and sandbox before resuming. Unavailable or incompatible
threads are replaced with a fresh thread and a recorded reason. Each turn
receives the current working directory, model, effort and approval policy.
Codex's current defaults are read independently of earlier turn overrides,
so removing a label restores the configured default. When a default cannot
be resolved explicitly, a fresh thread lets Codex select it without inheriting
an earlier override.

Issue execution with repository unrestricted execution disabled uses a
workspace-write policy restricted to the checkout, with network access and
shared temporary write locations disabled. Independent reviews use read-only
with network access disabled. Explicit unrestricted issue execution retains
danger-full-access. Approval policy is always `never` and requests for
additional permissions are declined. AWS continues to own Git and GitHub
writes. The App Server has no external listener and is not exposed to the
browser.

Connection failures trigger bounded exponential restart backoff, up to 30
seconds, with an initialization handshake on each reconnect. An unsupported
CLI version or required method is reported as incompatible and stops job
claims until the service is restarted with a supported version. There is no
CLI execution fallback. The worker consumes execution events in order and
streams redacted logs via the existing authenticated REST and WebSocket API.
A completed turn must supply a valid schema-constrained final result before
publication is possible.

Before sending non-idempotent thread and turn creation requests, AWS records
request intent in the job journal. If the connection fails or the result
cannot be established, the job is unsuccessful. On retry the worker inspects
available thread and turn history and only starts another turn when the earlier
turn is known to have failed or been interrupted. An unresolved outcome,
including a completed turn whose validated result was never saved, blocks
re-execution of that job. Inspect the job log, journal, Codex history and
checkout before deciding how to proceed. A new manager instruction authorizes
a new job with the current context. Never delete the journal merely to force a
retry. Saved validated results can still be published by the existing workflow.

On SIGTERM or systemd stop, AWS prevents new claims, drains every execution
through publication and cleanup, then closes the shared App Server and releases
the worker lease. The managed update gate waits for that same execution drain.
A normal pause drains the slots and leaves background discovery enabled.
Resume permits new claims. The Dashboard and Software Update page show the
remaining job count while draining.

See [Codex App Server developer notes](docs/codex-app-server.md) for protocol
details, verification and an isolated concurrent-turn feasibility procedure.

### Issue execution comments and statistics

An executing issue job posts a progress comment after repository and assignment
checks. The same comment is edited with the outcome, result and PR link when
applicable. A manager's new feedback creates a new job and comment. GitHub may
not notify subscribers about edits, so normal PR review requests remain in place.
Standalone PR reviews retain their existing workflow.

The authenticated job API includes an optional `execution` object containing
the lifecycle marker, comment ID, publication state and individual execution
attempts and aggregate totals. Historical jobs have a null execution object. Model and reasoning
effort, thread ID and turn ID are captured for both issue and review attempts.
Unspecified options are shown as Codex defaults, with resolved effective
values when available. Elapsed time measures the conversation execution,
excluding queue time, account snapshots and publication retries. Missing measurements are unknown,
and interrupted or incompletely measured attempts may have partial statistics.

Token totals come from App Server `thread/tokenUsage/updated` notifications.
The worker subtracts the appropriate cumulative-thread baseline to obtain
per-turn totals, including after a reconnect, and marks uncertain measurements
partial. Cached input and reasoning output are subsets of input and output
respectively. Account usage snapshots are
best-effort observations before and after the invocation. Only matching quota
windows with identical reset timestamps can be compared. The changes are
account-wide percentage points and may include other sessions or reporting
delays. They cannot establish exact job consumption.

Retries reconcile the persisted lifecycle marker with GitHub before writing.
A saved result can be published again without invoking Codex. An interrupted
attempt is retained when the job resumes. If eligibility or repository
admission is revoked, the local state records the outcome and the progress
comment may remain stale. The job API indicates when a publication update is
unavailable. Publication failures can be retried through the
existing job retry operation.


The REST API is versioned under `/api/v1`. Interactive OpenAPI docs are at
`/docs`, and the schema is at `/openapi.json`. Health and version are public
and contain minimal service metadata. Management operations require a
management bearer credential (or HTTP Basic with a CSRF header for mutation).

| Method | Path | Purpose |
| --- | --- | --- |
| GET | /health | Process health |
| GET | /version | Package and API versions |
| GET | /status | Phase, heartbeat, occupied slots, queue, poll schedule, settings, errors and App Server connection status |
| GET | /jobs | Paginated history, optional state, repo, kind, offset and limit |
| GET | /jobs/{id} | Context, GitHub links, state transitions, execution statistics and retry availability |
| GET | /jobs/{id}/activity | Attempt summaries, current activity, plan and cursor-paged timeline |
| GET | /jobs/{id}/changes | Captured checkout changes for the latest or selected attempt |
| GET | /jobs/{id}/logs | Redacted Codex log tail, limit 1–65536 characters |
| GET | /jobs/{id}/logs/stream | Incremental redacted log, optional opaque cursor |
| GET | /session | Current CSRF token for authenticated browser actions |
| POST | /jobs/{id}/retries | Queue eligible failed job |
| GET | /repositories | Discovered inventory, access, permission, blacklist and reconciliation states |
| POST | /repositories | Legacy registration and inventory refresh with separate registration credential |
| POST | /repositories/direct | Legacy direct registration and inventory refresh |
| DELETE | /repositories/{owner}/{repo} | Blacklist locally |
| POST | /repositories/refresh | Request immediate repository discovery |
| POST | /repository-identities/{id}/reconciliation | Queue manual reconciliation by immutable repository ID |
| PATCH | /repository-identities/{id}/monitoring | Set `enabled` to change blacklist by immutable ID |
| PATCH | /repository-identities/{id}/unrestricted | Explicit per-repository execution opt-in |
| GET | /invitations | Pending invitations, processing history and trusted identities |
| POST | /invitations/refresh | Request immediate invitation refresh |
| POST | /invitations/{id}/decision | Set `accept`; declining requires `confirmed: true` |
| POST | /trusted-inviters | Resolve and trust a GitHub `login` |
| DELETE | /trusted-inviters/{id} | Remove trust by immutable user ID |
| GET | /config | Identity and desired/effective runtime settings |
| PATCH | /config | Validated partial runtime configuration |
| POST | /polls | Request a poll, respecting cooldowns |
| PATCH | /worker | Set paused state |
| GET | /models | Available Codex models and any redacted discovery error |
| GET | /usage | Codex rate limits or unavailable reason |
| GET | /account | Codex account type and plan, without account identifiers or credentials |
| GET | /software | Running version, active and retained installations, update prerequisites and transaction |
| GET | /software/refs?source=tags or branches | Public upstream refs and exact commit SHAs |
| POST | /software/install | Confirm and queue installation of a selected source, ref and SHA |
| POST | /software/rollback | Confirm and queue activation of the retained installation |

`GET /jobs` includes a `scheduling_reason` string for each queued job.

`GET /status` includes `execution.max_concurrent_jobs`, `active_count`,
`available_slots` and `active_jobs`. Available slots report unused configured
capacity, clamped to zero after a reduction. Pause, maintenance and cooldowns
still gate claims. Each active entry includes its job, repository and resource
identity, phase, checkout once prepared, model, effort, start time, and
current activity and Codex IDs when available. `state` is the persisted job
state, which can change to cancelled or superseded before the slot is released.
Legacy `active_job` and `active` describe the oldest occupied slot and are null
only when all slots are empty. `pause_pending` means the worker is draining.
`paused` indicates that the gate is active and the slots are empty.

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
management "$base/software"
management "$base/software/refs?source=tags"
management "$base/jobs?state=failed&limit=10"
management -X POST "$base/polls"
management -X PATCH -H 'Content-Type: application/json' -d '{"paused":true}' "$base/worker"
management -X PATCH -H 'Content-Type: application/json' -d '{"model":"gpt-5.4","reasoning_effort":"high","interval":10}' "$base/config"
management "$base/config"
management -X PATCH -H 'Content-Type: application/json' -d '{"paused":false}' "$base/worker"
management "$base/jobs/1/logs?limit=8192"
management -X POST "$base/jobs/1/retries"
management "$base/repositories"
management -X POST "$base/repositories/refresh"
# Use the github_id returned by GET /repositories.
management -X POST "$base/repository-identities/GITHUB_ID/reconciliation"
management -X DELETE "$base/repositories/OWNER/REPO"
```

Change runtime fields `interval`,
`notification_overlap`, `repository_discovery_interval`, `invitation_poll_interval`
(positive integer seconds), `invitation_manager_enabled`, `auto_accept_enabled`
(booleans), `agent_id`, `model` and
`reasoning_effort` (minimal/low/medium/high/xhigh). Null clears model, effort or
agent ID. Model/effort are resolved afresh and passed to subsequent App Server
turns. Settings are persisted, with effective settings and pending updates
displayed separately while a job is busy. Pausing prevents the next job claim
while discovery can continue. Multiple poll requests coalesce. A request
to poll issues received during Codex is handled after its turn and any rate-limit
cooldown. Repository and invitation refreshes run on the independent access scheduler.
The reconciliation endpoint returns HTTP 202 for a queued or already pending
request, 404 for an unknown repository ID, and 409 for a blacklisted or
inaccessible repository. The repository records expose `last_reconciliation`
(Unix timestamp or null), `reconciliation_status` (never, queued, running,
succeeded or failed) and `reconciliation_error`. The status response includes
a `reconciliation` object with the current repository, elapsed time, pending
repositories and latest result. The former global reconciliation timestamps
are replaced by this information. Existing installations migrate the obsolete
runtime configuration field at startup. API clients must omit
`reconciliation_interval` from configuration patches.

The service uses a heartbeat and independent SQLite read connections while
the execution thread is blocked, so status, history and logs stay available.

The management-only `GET /api/v1/resource-usage` endpoint returns
`cpu_percent` (0–100) and `memory`, `swap` and `disk` objects with
`used_bytes` and `total_bytes`. CPU usage is measured over a short sample.
Memory usage is total minus Linux's estimate of available memory. An
unavailable reading is `null`. When no swap is configured, both swap counts
are zero.

### Live updates and WebSocket API

The packaged React and TypeScript application uses React Router and one shared
WebSocket at `/api/v1/ws`. Browser routes require JavaScript. Bookmarks still
work, including direct job links. The former HTML fragment and `/actions` form
handlers have been retired. Use the authenticated REST API for automation.

```mermaid
flowchart LR
    Browser[React Router and Bootstrap] -->|Read data or submit changes| API[FastAPI REST]
    API --> Runtime
    Runtime --> Store[SQLite]
    Runtime --> Client[CodexAppServerClient]
    Client <-->|stdio JSON-RPC| Codex[Codex App Server]
    Client --> Execution[ConversationExecution]
    Execution --> Logs[CodexEventLog]
    Logs --> LogFile[codex.log]
    Execution --> Recorder[ActivityRecorder]
    Recorder --> Activity[Per-job activity database and change snapshots]
    API --> Activity
    API --> LogFile
    Logs --> Hub
    Recorder --> Hub
    Client -->|Connection and rate-limit changes| Hub[Change hub]
    Runtime --> Hub
    Store -->|After commit| Hub
    Hub -->|WebSocket topics| Resources[Mounted React resources]
    Resources -->|Refresh affected data| API
    API -->|JSON| Browser
```

SQLite writes emit change
notifications after successful commits. The worker publishes changes to its
status snapshot and the existing heartbeat, and Codex emits log notifications
after flushing redacted output. A thread-safe in-process hub batches changes
for about 150 ms, coalesces repeated changes and bounds each connection's
pending notifications. Delivery cannot hold up the worker. Job activity is
recorded locally from the existing event stream, without additional GitHub
traffic or model invocations. Live activity uses WebSocket invalidations and
bounded REST reads.
The existing worker polling schedule still produces events when its state
changes.

Every event is a JSON object with a `types` array. Multiple types can appear in
one message. React refreshes the affected resources through REST, and
all state changes use the existing authenticated HTTP operations. API clients
can use the same event types as invalidations and read the authoritative state
through REST.

| Event type | Meaning |
| --- | --- |
| `sync` | Initial connection or reconnection. Read current state. |
| `worker.changed` | Worker phase, App Server connection and active turn, scheduling, errors, pause or poll request changed. |
| `usage.refresh` | Codex account reported a rate-limit change. |
| `heartbeat.changed` | Heartbeat changed. `heartbeat` contains the Unix timestamp. |
| `jobs.changed` | Job history, state, context or association changed. Optional `job_ids` narrows the change. |
| `job.log.changed` | Redacted Codex output was flushed. Optional `log_job_ids` narrows the change. |
| `job.activity.changed` | Normalized activity, plan, or checkout summary was committed. Optional `activity_job_ids` narrows the change. |
| `job.changes.changed` | A job's checkout change snapshot was replaced. Optional `changes_job_ids` narrows the change. |
| `repositories.changed` | Repository inventory, blacklist or admission state changed. |
| `configuration.changed` | Desired or effective settings, invitations or trusted inviters changed. |
| `software.changed` | Software update status changed. |

An event can omit job IDs when a change affects multiple jobs or a burst
exceeds the bounded batch. In that case, refresh the relevant job state.
Notifications are transient. On reconnection the `sync` event triggers a
fresh snapshot of the current page, including any renewed CSRF token. The
browser reconnects with exponential backoff and jitter, up to 30 seconds.
HTTP requests within each component are serialized to prevent delayed updates
from overwriting newer ones. If the socket is unavailable, the header shows a
stale data warning and Refresh requests current resources through REST.

The existing bounded log tail API is unchanged. The incremental endpoint
`GET /api/v1/jobs/{id}/logs/stream` starts with up to 64 KiB of recent output at
a line boundary and returns `log`, `cursor`, `reset` and `more`. Pass the last
returned cursor back unchanged to get subsequent output. Append the returned
text, or replace the displayed text when `reset` is true (for example after
truncation or replacement). If `more` is true, request the next chunk before
waiting for a new notification. Cursors are authenticated and survive service
restarts with the same machine credential and log file. The endpoint omits
individual lines beyond the 1 MiB capture limit to preserve redaction and
bounded memory. Ordinary responses stay within 64 KiB, with up to 1 MiB for
a single long line. The browser retains the most recent 256 Ki characters, while the
complete captured log remains in the service's run directory. Log output and
credentials are never included in WebSocket events.

`GET /api/v1/jobs/{id}/activity` returns a recent chronological page of
normalized entries, the latest implementation plan and current operation, plus
a list of recorded attempts. The optional `attempt` selects a particular
execution attempt; omission selects the latest. `limit` defaults to 30 and
accepts 0 (summary only) through 50. Pass the returned `cursor` into the next
request to receive only new or changed entries, merging them by `sequence`.
The cursor includes the attempt identity and committed revision. If `reset`
is true, replace the current timeline. If `more` is true, drain the next page
before waiting for an invalidation. If `has_earlier` is true, request
`before=<first sequence>` with the same `attempt` to inspect an earlier page.
Responses are additionally bounded by payload size. A historical job returns
`recorded: false` when structured data is absent.

`GET /api/v1/jobs/{id}/changes` accepts the same optional `attempt`. It reads
an immutable-after-execution snapshot of checkout differences against that
attempt's starting Git commit. This endpoint never reads a later checkout or
an arbitrary path supplied by a caller. Change counts and diffs may be partial
if capture limits or Git errors occur. The developer notes describe the local
storage, redaction, event normalization, limitations and update compatibility.

### WebSocket authentication and reverse proxies

WebSocket connections require the management credential via HTTP Basic or
Bearer authentication. Registration credentials cannot connect. For browser
Basic authentication, the page authenticates the API path with an HTTP
request before opening the socket. Management tokens remain in the browser's
HTTP authentication mechanism. The WebSocket URL contains no credentials.
All connections must supply an `Origin` matching the externally visible
HTTP(S) scheme, host and port. Cross-origin connections and missing origins
are rejected before sending any application data. Browser writes use the session CSRF token in
`X-CSRF-Token` and Content Security Policy, with an explicit same-origin
WebSocket source for browser compatibility.

Direct loopback access and SSH forwarding work over `http://` and `ws://`.
For HTTPS access, the browser automatically uses `wss://` on the same host and
port. Reverse proxies must support WebSocket upgrades and keep the original
`Host`, `Origin` and `Authorization` headers. They must provide the original
scheme with `X-Forwarded-Proto`. For example, a Caddy instance on the service
host can use the following configuration at the root of a dedicated domain.

```caddyfile
worker.example.com {
    reverse_proxy 127.0.0.1:8765
}
```

Keep the upstream service bound to loopback. Uvicorn trusts forwarded headers
from loopback by default. When using a separate trusted proxy, set the
`FORWARDED_ALLOW_IPS` environment variable for the service to its actual IP or
trusted network, and restrict access to the upstream accordingly. The proxy
must overwrite incoming forwarded scheme headers. Avoid a wildcard trust
configuration. The public host and scheme used for origin validation come
from the preserved Host header and Uvicorn's trusted scheme handling.

If the header reports a lost connection, open the browser's Network and
Console panels. Verify that `/api/v1/session` succeeds, that `/api/v1/ws`
receives HTTP 101, and that HTTPS uses a secure WebSocket. A denied handshake
usually means authentication or Origin does not match the public address.
Check forwarded scheme and Host preservation at the proxy, and confirm the
installed wheel has the WebSocket backend and JavaScript asset. The header's
Refresh link remains available when the connection is unavailable.

### Manual live-update verification

Use a trusted test repository and the same management login on multiple pages.

1. Open two dashboards. Pause in one, then resume through `PATCH /api/v1/worker`.
   Both pages should show the same state and controls automatically.
2. Open job history and a dashboard. Register or assign an eligible issue and
   request a poll. Observe queued, running and completed or failed states.
3. Open a running job. Confirm output arrives while Codex runs, scroll up and
   verify it stays in place, then jump to latest. Check final output and redaction.
4. Open Settings in two sessions, edit a field in one without saving, and
   change it in the other. Confirm the first session preserves its input and
   indicates newer configuration.
5. Stop and restart the service. Observe the disconnected and connected
   indicators, refreshed state and a successful management action after restart.
6. Leave an idle dashboard open with developer tools recording network traffic.
   Resource usage should refresh every five seconds and Codex usage every minute.
   Heartbeat notifications use the socket, and actual polling or job changes
   can trigger REST requests.
7. Repeat through an HTTPS proxy. Confirm `wss://`, authenticated live updates
   and reconnect after a restart.

## Systemd user service

Install the service through pipx as the non-root Linux account that will run
AWS. A regular virtual environment also supports basic systemd management.
For installation during provisioning, before initialization or a user login,
run the install command alone. It installs the packaged unit, stable launcher
and standalone update helper. The CLI reports a deferred daemon reload if the
user manager is unavailable.

```bash
agent-worker-service systemd install
agent-worker-service init --developer MACHINE_ACCOUNT --manager MANAGER_ACCOUNT --allow-unrestricted
agent-worker-service systemd install --enable-linger --enable --start
agent-worker-service systemd status
```

The options operate independently. `--enable-linger` asks logind to start the
current account's user manager at boot and keep it running after logout.
`--enable` enables the unit for automatic startup and `--start` starts it now.
Without these flags, installation leaves enablement and the running service
alone. The Linux account needs permission to enable its own lingering. If
local logind policy denies that operation, arrange lingering through the
machine administrator before enabling the unit. AWS and the updater run as the
service account.

Fresh installations listen on `127.0.0.1:8765`. In a VM with a published port,
configure the listener explicitly, restricting access to the trusted management
network with a firewall and using HTTPS for remote browser and API access.

```bash
agent-worker-service systemd install --host 0.0.0.0 --port 8765 --enable-linger --enable --start
# For a different service home, put the global option before the subcommand:
agent-worker-service --home '/srv/my worker' systemd install --enable --start
```

Initialize the selected home and install Git and the authenticated Codex CLI
before enabling or starting. Repeating installation preserves omitted settings
and never restarts the running service. If the CLI reports a pending restart,
apply the changed listener or home when convenient with
`systemctl --user restart agent-worker-service.service`. The unit is in
`${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/agent-worker-service.service`.
The stable launcher, helper and integration manifest are in
`${XDG_CONFIG_HOME:-$HOME/.config}/agent-worker-service/systemd/`.
Manually installed units must be moved aside by their owner before installing
this integration. Existing user drop-ins are preserved. Effective drop-ins
and unapplied unit changes make managed software activation unavailable.

```bash
systemctl --user status agent-worker-service.service
journalctl --user -u agent-worker-service.service -f
agent-worker-service systemd status
agent-worker-service systemd uninstall
```

Uninstall stops and disables the owned service before removing its unit and
launcher. If the stop fails, fix the failure and retry. The CLI preserves
AWS home, credentials, checkouts, job logs, pipx installations, user drop-ins,
other user services and lingering. The user manager can therefore continue
running other services at boot. An active or interrupted update blocks changes
to the managed integration until it is recovered.

Exactly one worker holds the state-directory lock. A graceful SIGTERM stops
new work and lets active Codex execution and publication finish. The unit
uses `KillMode=mixed` so the main process can finish its child work, retains the
three-hour shutdown timeout, restart-on-failure policy and restrictive umask.

## Managed software updates

A compatible pipx installation managed by the unit above can switch versions
from **Settings → Software update**. Ordinary virtualenv installations can
still use the systemd CLI. The Settings panel displays the running process's
own version, Git ref and commit when known, the committed active installation,
the retained previous installation, prerequisites and the last transaction.
Versioneer supplies build metadata and pipx's installed PEP 610 direct-source
metadata records the actual upstream revision. Unavailable provenance is
reported as unknown.

1. Select **GitHub releases / tags** or **Development branches** and load refs.
2. Select a ref from the dropdown and review its resolved commit and GitHub link.
3. Confirm the exact SHA and choose **Install selected version**. A development
   branch can execute code with all permissions of the Linux service account.
   Review the commit before installing. The service rechecks the ref and
   rejects a changed selection. It installs only the confirmed SHA from the
   official public upstream repository.
4. Observe progress. The original process remains available while pipx builds
   the candidate. At activation the service drains, stops and starts the
   candidate. The dashboard may disconnect briefly and reconnect automatically.
5. After success, choose **Restore previous version** and confirm the retained
   installation to roll back without downloading it again.

Ref requests use the public GitHub API with pagination and bounded timeouts.
They run on demand using no machine GitHub credentials. A rate limit or network
failure is reported so the operator can try again. Only the management
credential can list update state and refs or initiate an action, with the
existing CSRF requirement for browser authentication. The REST install body
contains `source` (`tags` or `branches`), `ref`, `sha` and `confirmed: true`.
For rollback, send the retained installation's `selection` from
`GET /api/v1/software` and `confirmed: true`. Concurrent requests are rejected.
There are no automatic or GitHub-activity-triggered updates.

### A/B architecture

```mermaid
flowchart TD
    Manager[systemd user manager] --> Unit[Agent Worker Service unit]
    Unit --> Launcher[Stable managed launcher]
    Launcher -->|Active target| A[Slot A pipx environment]
    Launcher -.->|Atomic switch| B[Slot B pipx environment]
    A --> Home[Persistent AWS home]
    B --> Home
    A -->|Owns process when active| Codex[Local Codex App Server]
    B -->|Owns process when active| Codex
    Manager --> Helper[Transient update helper]
    Helper --> Record[Private transaction and operation lock]
    Helper --> A
    Helper --> B
    Helper --> Launcher
    Helper -->|Drain gate and SQLite backup| Home
```

Installation adopts the current suitable pipx environment without rebuilding
it. The other slot is created on demand using pipx's `--suffix=-slot-b` (or
`-slot-a` when appropriate). Only an owned inactive slot can be reused. The
service checks pipx metadata, expected paths and ownership before modifying a
slot, rejects collisions with unrelated installations, and compares actual
candidate provenance with the requested SHA. Replacing an owned inactive
installation uses pipx uninstall followed by a clean install to avoid forced
overwrites of unrelated exposed commands. If installation fails, the active
slot stays available and an absent inactive slot can be recreated on retry.
The initial pipx environment may
have no suffix. Its normal pipx app link continues to refer to that environment.
Script entry points belonging to pipx are never repointed to the other slot.

Invoke the active CLI through the managed launcher when SSH access is needed,
regardless of which slot is active.

```bash
managed="${XDG_CONFIG_HOME:-$HOME/.config}/agent-worker-service/systemd"
"$managed/agent-worker-service" --version
"$managed/agent-worker-service" systemd status
```

Do not manually upgrade, inject into or uninstall either recorded pipx
installation while managed mode is in use. Manual changes can invalidate
ownership or compatibility and disable updates. To return to normal pipx
management, uninstall the systemd integration first, inspect the retained pipx
environments and manage them explicitly. To adopt a different installation,
reinstall the integration using that installation's own CLI. Running
`systemd install` through the active managed launcher refreshes the packaged
helper and unit with ownership checks. Resolve modified files or unfamiliar
slot collisions locally before retrying. Uninstalling the integration does not
remove pipx environments or the transaction log.

### Activation and recovery

```mermaid
flowchart TD
    Request[Confirm ref and SHA] --> Stage[Stage inactive installation]
    Stage --> Check{Compatible CLI and exact provenance?}
    Check -->|No| Failed[Report staging failure; keep active service]
    Check -->|Yes| Drain[Gate new job claims; finish active turn and publication]
    Drain --> Stop[Graceful systemd stop, reap App Server, check worker lease]
    Stop --> Backup[Consistent SQLite backup and activation record]
    Backup --> Switch[Atomically switch launcher]
    Switch --> Start[Start candidate with persistent gate]
    Start --> Verify{Health, version, PID, readiness and schema match?}
    Verify -->|Yes| Commit[Commit active slot; reopen gate]
    Verify -->|No| Restore[Stop candidate; restore transaction snapshot and launcher]
    Restore --> VerifyOld{Previous installation healthy?}
    VerifyOld -->|Yes| RolledBack[Record rollback; reopen gate]
    VerifyOld -->|No| Recovery[Retain gate; require local recovery]
```

The independent systemd user transient unit runs the standard-library-only
helper under the system Python, outside the two installation environments and
outside the service's cgroup. The interprocess operation lock serializes
requests, staging, rollback and integration changes. The worker's separate
claim lock synchronizes its next job claim with a persistent maintenance gate.
The operator's pause preference remains in SQLite. During draining, current
work and publication can finish, including repository revocation. After the
worker reaches quiescence, writes are blocked during activation. The helper
checks all occupied slots through `update_quiescent`. Older helpers also see a
non-null legacy `active_job` until the last slot is released. The helper
stops the service and acquires the worker lease before taking the backup.

The candidate is started with the same service home, credentials, queue,
repository inventory and checkouts. It cannot claim jobs or poll GitHub while
the gate is set. The helper checks `/api/v1/health`, `/api/v1/version` and the
authenticated status on the local listener, with bounded timeouts, including
systemd MainPID, expected installation prefix, version, commit and worker
readiness. Only after verification is the active slot committed and the gate
cleared. The previous installation remains available until its inactive slot
is reused for another update.

Managed activation requires the same explicit startup protocol and persistent
state generation, currently protocol `1` and state `3`. Versions predating this mechanism or
advertising a different generation are rejected before stopping AWS. The
helper also compares the actual SQLite schema and `user_version` before and
after candidate startup. The existing schema is initialized by `Queue` and
`Store` using idempotent creation and legacy migrations. Future changes that
break the startup contract or shared state compatibility must increment the
corresponding value in `managed_update.COMPATIBILITY` and establish a new
migration/recovery procedure before they can be deployed through managed mode.
The concurrency limit is stored in the existing SQLite settings key-value
table, alongside the strictly validated runtime configuration. This preserves
the database schema and runtime JSON format for generation 3 rollback. A
compatible older worker runs serially and retains the stored limit for a later
upgrade.

The helper uses SQLite's backup API after the service has stopped, including
committed WAL contents. A failed, uncommitted activation may restore only its
own backup, before work resumes. A deliberate rollback following a successful
update runs the same drain and validation sequence against current shared
state. It does not restore an older snapshot, preserving jobs, repositories
and configuration written since the update. Incompatible rollback is refused.
For an incompatible migration, stop the service and retain a private backup
of the entire current home before arranging a compatible manual migration.

Update records and the bounded redacted `update.log` are stored in the managed
directory, outside both slots. `activation.sqlite3` is the latest transaction's
private SQLite backup. It is not a general-purpose historical backup. A helper
crash or VM reboot leaves the durable transaction and gate in place. If the
launcher was switched before interruption, even a boot-started candidate stays
paused until recovery. Recovery restores the prior slot and verifies it, or
verifies an already committed activation before reopening the gate. If recovery
fails, the gate stays closed and the failure is recorded.

Use these commands as the service account when the dashboard is unavailable.

```bash
"$managed/agent-worker-service" systemd status
journalctl --user -u agent-worker-service-update.service
cat "$managed/update.log"
"$managed/agent-worker-service" systemd recover --confirm
"$managed/agent-worker-service" systemd rollback --confirm
```

If the managed launcher cannot execute, the copied helper works independently.
Use the base Python recorded under `python` in `installation.json` (normally
`/usr/bin/python3`). The recovery and rollback requests still launch a transient
systemd user unit.

```bash
/usr/bin/python3 -I "$managed/update-helper.py" status
/usr/bin/python3 -I "$managed/update-helper.py" request-recovery --confirm
/usr/bin/python3 -I "$managed/update-helper.py" request-rollback --confirm
```

Inspect `update.json`, `update.log` and the unit's journal if recovery reports
failure. Repair the underlying service, pipx ownership, unit or disk error and
retry recovery. Keep the persistent gate and transaction record while the
active slot is uncertain. After a successful activation, a manual rollback
must pass the same compatibility and ownership checks. If neither slot is
usable, preserve the current AWS home, the recorded backup and the helper
state for offline recovery with a known compatible wheel. Never restore an
older snapshot over newer shared state merely to change software versions.

## Upgrade, backup, rollback and old-worker cutover

1. Stop the old GitHub worker and confirm it is inactive. In the old
   installation, use `agent_worker github stop`. Back up its old guest
   configuration, queue, run results, checkout directories and logs. Keep the
   original directory untouched and do not start both workers on the same
   machine-account assignments.
2. Install and initialize the new service in its own directory, verify each
   repository with the trusted command and start it. Ensure issue assignments
   are appropriate before startup because repositories are discovered automatically.
   Use the browser or API to pause while checking admission and recovered job history.
3. Eligible issue publications and associated workflow branches/PRs can be
   recovered from GitHub, as can still-relevant standalone review markers.
   Manager feedback added after the most recent publication triggers one new
   turn. Local-only unpublished changes, failed Codex outputs, prior queue
   transitions and deferred investigations in old local state cannot be
   recovered from GitHub. Save and resolve those manually before cutover.
4. For manual upgrades outside managed mode, pause, stop via systemd or SIGTERM, wait until the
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
CSS, JavaScript, the WebSocket backend and systemd unit from an independent wheel installation. CI runs all
four Python environments and the CLI check once on Linux without live
credentials. Missing required interpreters fail their matrix jobs.

Versioneer derives the package and running service version from Git using
unprefixed release tags such as `0.1.0`, following the original project's
convention. Untagged checkouts report a development version including the
commit hash. Use a full Git checkout with tags when building releases.
The build embeds the calculated version in the wheel and source distribution,
so installed packages can report their version independently of Git.
`/api/v1/version` also returns `build_time`, the wheel build timestamp in UTC.
The header displays it in browser-local time below the version. Wheel builds honor
`SOURCE_DATE_EPOCH` when set. Source and editable installs return `null`.
The build configuration remains in `pyproject.toml`, with `setup.py` providing
Versioneer's setuptools hooks and recording the wheel build timestamp.

### Frontend development

The [frontend guide](frontend/README.md) covers the directory structure,
development proxy, theme selection, browser tests and asset regeneration.
Use Node.js 22.22.1 for frontend work. With a local FastAPI instance running,
run `cd frontend`, `npm ci` and `npm run dev` for hot reload. Before submitting,
run `npm run build`, `npx playwright install chromium --only-shell` and
`npm test`. Commit the generated production assets together with the source
and lockfile. CI verifies the bundle against a clean build.

Production installs use those bundled assets directly, including
`pipx install agent-worker-service` and
`pipx install "git+https://github.com/twyleg/agent_worker_service.git@<commit-sha>"`.
A compatible branch or tag also works. No npm step or separate frontend
server is needed during installation, A/B activation or rollback.

Packaged resources live under `agent_worker_service/resources/`, with
`frontend/` and `systemd/` subdirectories. Existing manually installed systemd units can continue to be used for manual upgrades.
Move them aside before adopting the managed integration. Start with a clean
generated `build/` directory when rebuilding a checkout with the old resource
layout to avoid including stale files in the wheel.

The CLI uses `simple-python-app` 0.4.1 for command registration and dispatch.
Existing commands, options, exit codes, credential prompts, service data
directories and the systemd unit work with this release. The inventory migration extends the existing SQLite database while retaining job and event history.
Managed activation requires versions that advertise the compatible startup and state contract.

Tests use local HTTP servers for the real PyGithub adapter, fake GitHub representations
for workflow tests, temporary Git repositories and mock Codex App Servers. The transport tests
exercise startup, concurrent requests, interleaved notifications, denied
approval requests, interruption, reconnect, malformed messages and uncertain
turn outcomes without model inference.
The end-to-end service test discovers an accessible repository and assigned issue, starts a turn, checks a responsive browser
and API during execution, publishes the result, restarts, recovers in a fresh
database and processes one follow-up turn. Other coverage includes
authentication, CSRF, admission, revocation during execution, settings,
redaction, pause/resume, retries and duplicate-worker locking. Reactive tests
cover WebSocket authentication, origin checks, simultaneous clients, committed
changes, coalescing, disconnection, recovery and incremental redacted logs.
Managed-update tests use fake systemd, pipx, GitHub ref and local health
responses plus real temporary SQLite databases and the fake Codex executable.
No actual user service, pipx installation or lingering setting is modified.
Inventory tests exercise authenticated paginated discovery, local ID reconciliation,
blacklist persistence, repository name reuse and invitation decisions with fake
GitHub responses. Development entry points are `Inventory.discover`,
`Inventory.refresh_invitations` and `Inventory.process`; scheduler deadlines
and management operations are coordinated by `Runtime`. Browser and REST
mutations share the same runtime methods and management authorization. Manual
reconciliation tests cover repository scoping, durable requests, API cooldowns,
configuration migration, serial reconciliation and WebSocket invalidations.
Parallel tests exercise atomic claims, resource ownership during supersession
and publication, live settings changes, shared App Server failure, GitHub
cooldown and multi-job drain. They use independent temporary repositories, a
fake App Server and a controlled release for each active turn.
The [disposable VM acceptance procedure](tests/disposable_vm.md) covers the
boot and UI activation checks that require a real guest.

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
| agent_worker/guest/codex_usage.py | codex_usage.py and codex_app_server.py (shared account and model queries) |
| agent_worker/github.py | protection.py (observable machine checks and trusted manager verification) |
| agent_worker/guest/dashboard.py, README.md | Behavior references for the React web interface and this documentation |

The seven upstream GitHub/Codex test modules listed in issue #1 are carried
over with imports and fixtures adapted. VM/SSH upload, guest bootstrap and
service installation, host CLI dispatch, host configuration and dashboard
text/status-file assertions are intentionally omitted. Their relevant
operations are exercised through the new service APIs, browser, trusted verify
command and tests. The standalone service has no old Agent Worker dependency,
VM control, SSH orchestration, tmux integration, host upgrade or settings
distribution.
