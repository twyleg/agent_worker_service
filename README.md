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

Existing AWS databases retain their job and event history through supported
inventory migrations at startup. See [manual upgrades and backups](#manual-upgrades-and-backups)
before replacing the package. Keep the persistent Codex history and
authentication when moving to another host.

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

Use **Reset and reconcile** in the same expanded row when an obsolete
investigation or stale discovery state needs to be discarded. The row lists
pending investigations, their GitHub resources, which jobs they can block and
any investigation errors observed by the current worker. Closure checks remain
non-blocking. The confirmation explains that the worker stops claiming jobs
for this repository and waits for all its active jobs to finish. Other
repositories continue to schedule work.

The reset clears the selected repository's responsibilities, observations,
issue-to-PR associations, pending investigations and in-memory discovery
errors and verification blockers. It preserves repository registration,
admission and execution settings, fingerprint identities and aliases, job
history, queued jobs, results, logs, usage, Codex sessions, publication
recovery metadata and Git checkouts. Global GitHub notification cursors,
notification history and API rate-limit state remain in place.
Checkout garbage collection defers deleting data from repositories awaiting
recovery.

The worker verifies admission and rebuilds assignments, issue contexts and
open PR state from GitHub using the existing reconciliation scan. Queued
jobs are reevaluated for eligibility. Published fingerprints recover matching
job states and prevent repeated execution. An incomplete publication can still
resume using its saved job and execution result. The reset scan only reads
GitHub, including for existing workflow PRs. Notifications arriving during
the scan are picked up by subsequent polling.

Recovery progress and errors update live. Temporary connection errors and API
cooldowns are retried automatically. After a terminal failure, use **Reset
and reconcile** again once the reported problem is resolved. The repository
stays blocked for scheduling until recovery succeeds. Interrupted scans are
queued again on restart. The worker adds a nullable recovery status column
to the existing database at startup. Finish pending recovery before rolling
back to a release that does not recognize this scheduling hold.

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
cooldown expires. Worker shutdown waits for those slots.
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
memory and swap, and storage on the checkout filesystem. It also shows the
state filesystem when it is on a different device. The dashboard refreshes
CPU and memory every five seconds while open and receives live storage changes
through the worker's WebSocket.
The sticky header shows Codex service account usage on every page. It shows
the weekly percentage and includes the 5-hour percentage when available.
The dashboard's Codex usage panel also shows reset times. Both views refresh
on load, every minute and when Codex reports a rate-limit change. The web
interface displays dates and times as `DD.MM.YYYY HH:mm:ss` in the browser's
local time zone.
Settings groups configuration into General, Codex, GitHub and Storage.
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
the worker lease. A normal pause drains the slots and leaves background discovery
enabled. Resume permits new claims. The Dashboard shows the remaining job
count while draining.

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

The former `/api/v1/software` routes and `software.changed` event were
removed with the managed updater. Use `/api/v1/version` for the running version.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | /health | Process health |
| GET | /version | Running package version, Git commit and build time when available, and API version |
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
| POST | /repository-identities/{id}/reconciliation | Queue manual reconciliation by immutable repository ID. Pass `?reset=true` to reset discovery first. |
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

`GET /jobs` includes a `scheduling_reason` string for each queued job.

`GET /status` includes `execution.max_concurrent_jobs`, `active_count`,
`available_slots` and `active_jobs`. Available slots report unused configured
capacity, clamped to zero after a reduction. Pause and cooldowns gate claims. Each active entry includes its job, repository and resource
identity, phase, checkout once prepared, model, effort, start time, and
current activity and Codex IDs when available. `state` is the persisted job
state, which can change to cancelled or superseded before the slot is released.
Legacy `active_job` and `active` describe the oldest occupied slot and are null
only when all slots are empty. `pause_pending` means the worker is draining.
`paused` indicates that the gate is active and the slots are empty.

`GET /status` includes `error_timestamps` keyed by worker error scope and adds
`recorded_at` and `event_id` to recent failed jobs. `GET /repositories` includes
`error_recorded_at` for current repository errors. Timestamps are Unix seconds
and may be null for older records with no recorded error time. Existing state
directories gain the repository timestamp field automatically at startup.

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
management -X POST "$base/repositories/refresh"
# Use the github_id returned by GET /repositories.
management -X POST "$base/repository-identities/GITHUB_ID/reconciliation"
management -X POST "$base/repository-identities/GITHUB_ID/reconciliation?reset=true"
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
succeeded or failed) and `reconciliation_error`. A normal reconciliation request
also returns 409 when discovery recovery is required. Repository records expose
`recovery_status` (null, requested, waiting, resetting, reconciling, completed or
failed) and `investigations` with the resource number, kind, blocking status and
available error. The status response includes
a `reconciliation` object with the current repository, elapsed time, pending
repositories and latest result. The former global reconciliation timestamps
are replaced by this information. Existing installations migrate the obsolete
runtime configuration field at startup. API clients must omit
`reconciliation_interval` from configuration patches.

The service uses a heartbeat and independent SQLite read connections while
the execution thread is blocked, so status, history and logs stay available.

The dashboard's Recent errors panel shows job, worker and repository errors
with timestamps in the browser's local time. Use **Dismiss** for an individual
error or **Clear all** for the displayed list. Dismissals are saved in that
browser and affect only the panel. New errors and later failures of the same
job can still appear.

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
| `repositories.changed` | Repository inventory, blacklist, admission, reconciliation, recovery or investigations changed. |
| `configuration.changed` | Desired or effective settings, invitations or trusted inviters changed. |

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
port. Reverse proxies must support WebSocket upgrades and preserve the original
`Host`, `Origin` and `Authorization` headers. Strip untrusted client-supplied
forwarded headers and set `X-Forwarded-Proto` to the original scheme. Origin
validation uses the preserved Host and the scheme Uvicorn accepts from the
trusted proxy. For example, a Caddy instance on the service host can use the
following configuration at the root of a dedicated domain.

```caddyfile
worker.example.com {
    reverse_proxy 127.0.0.1:8765
}
```

For a proxy on the same host, keep AWS bound to loopback and use Uvicorn's
default loopback trust. For a separate proxy, use the
[systemd option](#systemd-user-service) or set `FORWARDED_ALLOW_IPS` when
starting AWS directly. Use the actual source address of the proxy's connections
to AWS, or a CIDR dedicated to trusted proxies. Restrict upstream access with a
firewall or equivalent network control. Keep the upstream on a trusted private
network or use encrypted upstream transport, and restrict management access to
a LAN or VPN.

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


### Checkout storage management

The worker inventories its independent issue and pull request review checkouts
and periodically collects eligible storage. The dashboard reports checkout
usage, protected storage and estimated reclaimable space. It counts artifacts
inside a checkout eligible for complete removal only once. Estimates use
allocated filesystem blocks and can differ from actual free space gained,
especially on filesystems with shared blocks, compression or hard links.
The detailed inventory is cached between scans.

| Storage setting | Default |
| --- | --- |
| Automatic garbage collection | Enabled |
| Cleanup interval | 3600 seconds |
| Completed checkout retention | 24 hours |
| Inactive development artifact retention | 24 hours |
| Low disk warning | 5 GiB |
| Minimum free space for execution | 2 GiB |

**Settings → Storage** applies these settings to existing installations using
the same persistent configuration. Retention considers recorded job activity
and local filesystem activity. A checkout must also satisfy the retention
period of any artifacts it contains before automatic complete removal.

Artifact cleanup can reclaim an inactive checkout's ignored Python virtual
environments (`venv` and `.venv`), tox 4 environments, npm installations
with tracked lockfiles, and pytest caches. Cleanup checks tool-specific
markers and the Git index. It recognizes tox lock files and bootstrap
environments, and uses the tracked npm lockfile and installed package
manifests so npm's generated installation lock is optional. It can remove
recognized nested artifacts, such as `frontend/node_modules`. Keep local
configuration and one-off work outside
tool-managed environments and caches. A subsequent job may need to recreate
its development environment or reinstall dependencies.

Complete cleanup considers terminal implementations, closed issues, merged
workflow pull requests, completed reviews and unmonitored repositories. The
worker checks that the checkout belongs to the expected repository, verifies
its working tree and local Git objects against GitHub, and preserves checkouts
when it cannot establish safety. Untracked and unrecognized ignored files,
local commits or tags without remote evidence, unusual Git layouts, and
inaccessible remotes can all prevent complete removal. Empty directories
are eligible for complete removal. Nested Git repositories and linked Git
metadata protect the affected paths. Inert `.git` fixtures inside recognized
artifacts can be removed with those artifacts. Running or queued jobs,
interrupted execution, pending publication and recoverable failed or
waiting jobs protect their checkout. The collector does not follow directory
symlinks or traverse mounted subdirectories.

Open **Checkout storage** in the dashboard's **Resource usage** panel and
select **Run cleanup** even if automatic cleanup is disabled. Expand the
cleanup diagnostics to review individual protection reasons and errors.
Read the preview and confirm to remove the
eligible checkouts and artifact directories. To include items still within
retention, select the checkbox before requesting a preview. The worker checks
eligibility again when it runs. The dashboard shows progress, results,
protected items, errors and available disk space after cleanup. The same
authenticated operations are available through `GET /api/v1/storage`,
`POST /api/v1/storage/preview` and `POST /api/v1/storage/cleanup`. The
preview accepts `bypass_retention`. Confirmation requires the returned
`preview.id` as `preview_id` and `confirmed: true`.

The warning threshold alerts without stopping work. Below the execution
threshold on either filesystem, new Codex executions wait in the queue.
Active jobs continue. A saved result with a prepared checkout can still
complete lightweight publication when sufficient space remains. Under
critical pressure the worker requests automatic cleanup if enabled, with
a cooldown between attempts. Scheduling resumes when space recovers.
If cleanup leaves too little space, use the protection reasons to inspect
valuable local work and free space on the affected filesystem. Active jobs
can still fill the disk.

An interrupted removal may leave a hidden `.aws-gc-*` staging directory under
the checkout root. Check the cleanup diagnostics and its `restore.json` for
the original location. The worker retries removal of intact, approved staged
data. For unverified or partially removed data, inspect and back up the
remaining files. With the service stopped, restore a verified intact checkout
only if the original path is vacant. Otherwise recover needed work separately
from the staged files before discarding them. Future jobs can recreate the
original checkout independently of the staging directory.

Checkout removal leaves the GitHub issue, pull request, published fingerprints,
job history, results, logs, statistics and Codex session references intact.
The worker uses published fingerprints to avoid rerunning old task contexts
after cleanup. New manager feedback can create a fresh checkout through the
normal job workflow.

## Systemd user service

Run the CLI as the non-root Linux account that will run AWS. The base unit
directly invokes the installed console executable. With pipx, it uses the
stable exported path when that path points to the current installation. The
Python package, the application home and the systemd configuration have
independent lifecycles.

```bash
agent-worker-service systemd install
agent-worker-service init --developer MACHINE_ACCOUNT --manager MANAGER_ACCOUNT --allow-unrestricted
agent-worker-service systemd install --enable-linger --enable --start
agent-worker-service systemd status
```

`--enable-linger` asks logind to keep the account's user manager running after
logout and to launch it at boot. If logind denies that operation, arrange
lingering through a machine administrator. `--enable` enables automatic service
startup and `--start` starts the service now. The flags are independent.
Initialize the selected home and make Git and the authenticated Codex CLI
available to the service before enabling or starting it. Installing the base
unit without these flags works during provisioning. If the user manager is
unavailable, log in or enable lingering, then run `systemctl --user daemon-reload`.

Fresh units listen on `127.0.0.1:8765`. For a custom listener or home, run:

```bash
agent-worker-service --home '/srv/my worker' systemd install --host 127.0.0.1 --port 9877
```

Installation preserves omitted listener, home and proxy settings and existing
enablement. Reinstallation leaves the running process alone. To apply a
changed configuration, pause the worker, wait for active jobs and publication
to finish, run `systemctl --user restart agent-worker-service.service`, then
resume the worker. The CLI owns the base unit at
`${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/agent-worker-service.service`.
Move an unrelated base unit aside yourself before installing.

For a TLS-terminating reverse proxy such as Traefik connecting to AWS at
`192.168.1.100:8765`, restrict access to that listener with a firewall or an
equivalent network control. Observe a proxied connection on the AWS host
and use its TCP peer address. Docker NAT and VM networking can change the
source address AWS sees.

```bash
# Example only. Set PROXY_IP to the source address observed on the AWS host.
PROXY_IP=192.168.1.50
agent-worker-service systemd install --host 192.168.1.100 --port 8765 \
    --forwarded-allow-ips "$PROXY_IP"
agent-worker-service systemd status
```

`--forwarded-allow-ips` accepts comma-separated IPv4 or IPv6 addresses and CIDR
networks. Wildcards and trust covering an entire address family are rejected.
`systemd status` reports the base unit's installed `forwarded_allow_ips` value.
A value of `null` means the base unit leaves trust to Uvicorn and its environment.
Set `--forwarded-allow-ips 127.0.0.1` to explicitly restore IPv4 loopback trust.

Normal systemd drop-ins still work and can override the base setting. If a
drop-in already sets `FORWARDED_ALLOW_IPS`, update that drop-in or remove that
assignment before relying on the CLI setting. Inspect the base unit and
drop-ins with `systemctl --user cat agent-worker-service.service`.
Reinstalling or uninstalling the base unit preserves drop-ins.

```bash
systemctl --user status agent-worker-service.service
journalctl --user -u agent-worker-service.service -b
agent-worker-service systemd status
agent-worker-service systemd uninstall
```

Uninstall stops and disables the owned service and removes its base unit. AWS
home, pipx installations, drop-ins and the account's lingering preference stay
on disk. SIGTERM stops new work and lets active jobs finish execution and
publication. The unit uses `KillMode=mixed`, a three-hour stop timeout, restart
on failure and a restrictive umask.

## Manual upgrades and backups

When appropriate, pause execution in the Dashboard and wait for the active job
count to reach zero. Stop AWS gracefully with systemd or send SIGTERM to a
foreground service and wait for it to exit. Take a private backup of the
application home, including SQLite and its WAL files, credentials, execution
results, journals and checkouts. Back up the service account's Codex history
and configuration, including a custom `CODEX_HOME` if configured. Keep the
previous package version or its exact source revision.

```bash
systemctl --user stop agent-worker-service.service
# Take the offline backup here.
pipx install --force 'git+https://github.com/twyleg/agent_worker_service.git@master'
systemctl --user start agent-worker-service.service
```

Use your intended branch, tag or commit SHA after `@`, or install a wheel with
`pipx install --force ./dist/agent_worker_service-VERSION-py3-none-any.whl`.
After upgrading a foreground installation, start it again with `agent-worker-service serve` and
the same home and listener arguments. Deployment automation can use the same
stop, backup, pipx install, unit configuration, start and verification steps.
The installed base unit and its proxy allowlist persist across package changes
through the stable pipx export. For a manual rollback, keep that unit in
place and verify that the target release supports the configured proxy rules.
CIDR support requires Uvicorn 0.31 or newer.

`agent-worker-service --version` and `agent-worker-service systemd metadata`
report the installed package invoked by the shell. Check the version of the
running process in the browser or at `GET /api/v1/version`. Check
`GET /api/v1/health` for availability and resume scheduling after verification.
The startup journal includes the version, commit and build time where available.
`agent-worker-service systemd status` includes the CLI's version and the
running version when the current invocation's startup record is available in
the journal. If startup fails, inspect `systemctl --user status` and
`journalctl --user -u agent-worker-service.service -b` for the cause.

Supported database migrations run against the existing database at startup.
A migration failure prevents startup. Installing an older package does not
reverse database migrations or downgrade execution data. For an incompatible
downgrade, stop AWS, save its current data separately and restore the
matching pre-upgrade backup before starting the older package. Restoring a
backup cannot reverse remote GitHub writes. Check publications and branch
state before resuming execution.

### Migrate a managed A/B installation

Perform the cutover as the existing service account. Use the same
`XDG_CONFIG_HOME` as the original installation.

1. Inspect the active version, effective unit, drop-ins, service home and
   enablement. The active slot can differ from the package returned by
   `pipx list` or the executable found by your shell.

   ```bash
   legacy="${XDG_CONFIG_HOME:-$HOME/.config}/agent-worker-service/systemd"
   "$legacy/agent-worker-service" --version
   "$legacy/agent-worker-service" systemd status
   systemctl --user cat agent-worker-service.service
   systemctl --user is-enabled agent-worker-service.service
   ```

2. Complete any [interrupted legacy update](#recover-an-interrupted-legacy-update)
   before starting the cutover. Pause job claims, wait for the active jobs and
   publications to finish, stop the service with `systemctl --user stop
   agent-worker-service.service`, and confirm it is stopped. Back up the service
   home and Codex state as described above. Also save the old base unit,
   drop-ins and legacy installation directory. Record the active slot's
   version and source so it can be reinstalled if needed. If the slot uses the
   normal pipx environment, the next command explicitly replaces that environment.

3. Install the intended replacement with pipx and check its version and Git
   metadata from the normal exported executable. Use the release or source
   containing this migration command. If the old base unit was edited, save
   those edits into appropriate drop-ins and restore the backed-up, originally
   generated base unit before migrating. An `ExecStart` override must invoke the
   intended executable directly and retain any custom arguments.

   ```bash
   pipx install --force 'git+https://github.com/twyleg/agent_worker_service.git@REVISION'
   agent-worker-service systemd metadata
   agent-worker-service systemd install --migrate-from-managed EXPECTED_VERSION
   ```

   Replace `EXPECTED_VERSION` with the exact installed version you verified.
   The migration requires the service to be stopped and checks that systemd
   loads the intended executable after reloading the manager. It keeps the
   existing base unit's listener, home, PATH and proxy allowlist, all drop-ins, and the current
   enablement and lingering settings. It leaves the old installation files in
   place and keeps the service stopped.

4. Inspect the new unit with `systemctl --user cat agent-worker-service.service`.
   Start it with `systemctl --user start agent-worker-service.service` if desired.
   Verify the running version, health, listener, repositories and job history
   before resuming. Keep the existing service home and credentials. After
   successful verification, optionally archive the legacy integration
   directory from step 1 and remove unused suffixed pipx environments shown by
   `pipx list`. Leave the normal pipx environment, drop-ins, application home
   and Codex state in place.

#### Recover an interrupted legacy update

An incomplete or unreadable transaction or a leftover `software-update.freeze`
marker blocks migration. Keep the original installation, helper, transaction
record, freeze marker and SQLite snapshot until recovery is complete. Inspect
`$legacy/update.log` and the journal for
`agent-worker-service-update.service`. Use the old CLI and its documented
recovery procedure before replacing either executable:

```bash
"$legacy/agent-worker-service" systemd recover --confirm
```

If the old launcher cannot run, use the base Python recorded in
`$legacy/installation.json` with `-I "$legacy/update-helper.py"`, first with
`status`, then with `request-recovery --confirm`. Allow recovery to finish and
verify the old service and shared data before stopping it again. If recovery
fails, retain all evidence for offline recovery using the matching old release
and a consistent backup. Do not remove the freeze marker or restore a
transaction snapshot solely to bypass the migration check.

### Cut over from the original Agent Worker

Stop the old GitHub worker with `agent_worker github stop`. Back up its old
guest configuration, queue, run results, checkouts and logs. Initialize AWS
in its own directory, verify the repositories, and check the issue assignments
before starting AWS. Only one worker should process the assignments.

AWS can recover eligible issue publications, workflow branches and PRs and
still-relevant standalone review markers from GitHub. Manager feedback after
the latest publication triggers a new turn. Save unpublished changes, failed
Codex output, old local job history and deferred investigations separately.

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
A branch or tag also works. The Python package includes the frontend.

Packaged resources live under `agent_worker_service/resources/`, with
`frontend/` and `systemd/` subdirectories. Existing manually installed systemd units can continue to be used for manual upgrades.
Move them aside before installing the AWS base unit. Start with a clean
generated `build/` directory when rebuilding a checkout with the old resource
layout to avoid including stale files in the wheel.

The CLI uses `simple-python-app` 0.4.1 for command registration and dispatch.
Existing commands, options, exit codes, credential prompts, service data
directories and the systemd unit work with this release. The inventory migration extends the existing SQLite database while retaining job and event history.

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
Systemd tests use a fake user manager, temporary pipx exports, and real temporary
SQLite databases to verify installation, migration and preservation of state.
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
boot, drop-in and manual upgrade checks that require a real guest.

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
