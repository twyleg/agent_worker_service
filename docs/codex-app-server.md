# Codex App Server developer notes

AWS supports the stable JSON-RPC stdio protocol of Codex CLI 0.180.0 and newer.
Version 0.180.0 is the minimum tested protocol version, including the bounded
turn-history listing operation. The official
[App Server protocol documentation](https://learn.chatgpt.com/docs/app-server)
and [server implementation](https://github.com/openai/codex/tree/main/codex-rs/app-server)
describe the methods and wire types. Check a particular installed version
using its own schemas.

```bash
codex --version
codex app-server generate-json-schema --out ./protocol-schema
```

## Lifecycle and responsibilities

`Runtime.start` takes the state directory's exclusive worker lease and
starts `CodexAppServerClient`. The client launches `codex app-server`
with the service environment, removing the same GitHub credential variables
as the original executor. It uses the installed CLI's normal Codex home and
authentication. The server communicates using newline-delimited JSON-RPC on
stdin/stdout. The client checks `codex --version` once before connecting
to detect older CLIs without the App Server. It sends `initialize`, checks
the version in the response's user agent, then sends `initialized`. Each connection has a
supervised process group and continuously drained stdout and stderr.
Server stderr is drained into the redacted rotating workflow log.
Job logs receive their correlated execution events.

`CodexAppServerClient.request` registers a unique request ID and a
bounded response wait, and serializes only writes to stdin.
`read_stdout` demultiplexes responses and notifications, independent of
the request callers. Account and model queries can run while a turn is
active. `events` creates a bounded per-thread event buffer with both
message and byte limits, and records the AWS job ID for the status API.
`ConversationExecution.wait_for_turn` filters that buffer by turn ID.
No lock is held for an entire turn. Unknown notifications can be ignored,
and unknown server requests receive a JSON-RPC error. Commands or file
changes requiring additional approval receive a decline. Permission grants
are empty and interactive input requests receive no answers.

```mermaid
sequenceDiagram
    participant R as Runtime
    participant Q as Queue / JobScheduler
    participant W as JobExecution
    participant E as LocalExecutor / ConversationExecution
    participant A as ActivityRecorder / ChangeCapture
    participant C as CodexAppServerClient
    participant S as codex app-server
    participant G as GitHub
    R->>C: start()
    C->>S: initialize
    S-->>C: CLI version
    C->>S: initialized
    R->>Q: Schedule eligible queued jobs
    Q->>Q: Queue.claim and reserve repository ID
    Q->>W: Start execution slot
    W->>G: Refresh eligibility and context
    W->>E: issue() or review()
    E->>C: config/read, model/list as needed
    E->>C: thread/read and thread/turns/list
    alt compatible thread
        E->>C: thread/resume
    else initial or recovery
        E->>C: thread/start (persist intent first)
    end
    C-->>E: thread ID and configuration
    E->>E: Persist thread ID and turn intent
    E->>C: turn/start (outputSchema)
    C->>S: JSON-RPC request
    S-->>C: turn ID
    C-->>E: turn ID
    E->>E: Persist turn ID
    E->>A: bind(thread_id, turn_id)
    loop Execution
        S-->>C: item and token usage notifications
        C-->>E: thread-specific events
        E->>E: Flush redacted log and telemetry
        E->>A: record_activity() / event()
        A->>A: Upsert entries, plan and checkout changes
        Note over C,S: Other repository turns and account queries can interleave
        Note over R,G: Discovery and admission updates continue
    end
    S-->>C: turn/completed
    C-->>E: terminal event
    E->>E: Validate and persist final result
    E->>A: finish(status) and freeze checkout snapshot
    E-->>W: Structured result
    W->>G: Recheck eligibility and publish using existing markers
    W-->>Q: Finish cleanup and release repository
    R->>Q: Stop claiming jobs and drain all slots
    R->>C: close()
    C->>S: Close stdin and reap process group
```

`Runtime.schedule` runs independently of the discovery and reconciliation
loop. It reads the effective repository registry and live capacity before
each claim. `JobScheduler` reserves an `ExecutionSlot` by immutable GitHub
repository ID, resource type and number before launching its thread. The slot
keeps that reservation if SQLite later marks the job cancelled or superseded.
`JobExecution` receives its own configuration snapshot
and opens a thread-owned queue connection against the shared WAL database.
Transactions cover claims and local updates. Codex, Git and network operations
run outside those transactions. Status reads the active slots and persisted
job-specific execution data through separate connections. There is one worker
lease, GitHub client, App Server supervisor and WebSocket change hub per service.

`Runtime.run` continues responsibility and notification polling with the same
schedule as slots start and finish. `Inventory.discover` rechecks access and
defers repository history migration until all of that repository's slots drain.
Manual reconciliations run one at a time and can inspect repositories with
active jobs. Pause and the managed update gate prevent claims without
interrupting turns. During a normal shutdown, the
scheduler drains every slot before the App Server is closed. Managed update
quiescence also waits for pending publication work inside any occupied slot.

## Conversation and recovery state

- An issue thread is identified using the stable repository and resource
  IDs where available, with original repository name and issue number
  as fallbacks. A review thread has a distinct identity and review request
  ID. No review uses an implementation thread.
- `state/codex-conversations` stores the last validated turn, recorded
  sandbox and checkout path/head, issue reopening identity, token baseline
  and hashes of prior discussion entries. Before a follow-up, the worker
  checks the existing checkout's ancestry and the newest persisted Codex
  turn with `thread/read` and `thread/turns/list` (one turn, items omitted).
  A compatible completed thread is resumed. Changed permissions, a
  rewritten checkout, reopening or missing/incompatible history cause
  a fresh thread with a logged reason. Current GitHub metadata and changed
  discussion are sent with current comment/review IDs to identify deletions.
- `state/runs/JOB_ID/codex-session.json` is the current attempt's private
  crash-recovery journal. It records `creating_thread` before
  `thread/start`, the ID after its response, `starting_turn` before
  `turn/start`, `running` with the turn ID after the response, and
  the terminal state after receiving the completion event. Journal and
  conversation records are atomically replaced and synchronized before
  execution requests. Telemetry and the existing SQLite execution JSON
  retain requested/effective configuration, IDs, timings and usage.
- A lost request response is not retried automatically. The server may
  have accepted the request. Reconciliation reads the newest turn and
  checks its identity against the job's intent and prior turn. A lost
  turn-start response can be reconciled only if the persisted
  `clientUserMessageId` matches the optional `clientTurnId` reported by
  Codex in turn history. If that turn is
  confirmed failed or interrupted, a retry can start fresh with
  the retained checkout. An active or unidentifiable turn, an unavailable
  history, or a completed turn without a locally validated result is
  treated as unresolved. A request to create a thread with a lost response
  has no reliable thread ID and is also unresolved.
- If the service times out a turn, it requests `turn/interrupt` for that
  exact thread and turn, then waits briefly for terminal confirmation.
  Without confirmation, the process group is terminated before the
  worker releases the checkout. This safety fallback also affects any other
  turns still on that process. Unexpected exit and protocol-stream failures
  notify all affected pending requests and active executions and trigger a
  supervised restart with bounded backoff. A failed/interrupted turn or
  malformed/missing final output never supplies a successful result.
- Once the schema-constrained result is validated, the existing
  `result.json` or `review-result.json` is persisted. Publication retries
  continue to use that result and the existing GitHub markers. Neither
  the transport nor the executor performs GitHub writes.

App Server storage depends on the service account's persistent Codex
home. If thread history is deleted or moved, the worker records recovery
before starting a new conversation for later jobs. A fresh database can
still reconcile existing GitHub publication markers, as before. Existing
jobs without IDs remain readable. AWS generation 3 uses the same SQLite
schema as generation 2 but introduces a recovery contract that the old
executor cannot respect. Use the README's offline upgrade procedure from
generation 1 or 2. The A/B helper continues to enforce compatible state
generation and unchanged database schema within generation 3. Do not
downgrade across the recovery-contract boundary.

## Model, permissions and measurements

The selected model and effort are resolved separately for each job from
current labels, service defaults, `config/read` with the job's cwd, and
the model catalog when needed. The installed 0.180.0 server can return old
defaults when resuming an already loaded thread. Therefore each
`turn/start` includes explicit `model` and `effort`, even when the
thread was resumed with overrides. If a default cannot be determined,
start fresh instead of inheriting an override. The server can report
rerouting via `model/rerouted`, which updates effective-model telemetry.
The model catalog reports capabilities, and an authenticated model call
may still reject account access. No alternative model is selected by AWS
on rejection.

The thread is explicitly configured with cwd, sandbox and approval policy,
and its returned permissions are checked. The turn also receives an
explicit sandbox policy and cwd. Restricted workspace writes are limited
to the checkout (including Git metadata restrictions imposed by Codex),
with network access and shared temporary write locations disabled.
Independent reviews use read-only, with network access disabled.
Danger-full-access is available only through the existing instance and
repository opt-ins. The approval policy is always `never`.

`item/started`, `item/completed`, agent and command deltas, errors and
other job-correlated notifications are written as redacted log records.
Partial delta lines are bounded and assembled before redaction so a
credential split across notification boundaries is redacted. Complete
lines stream live, with a final partial line flushed at item or turn
completion. Codex stores its own conversation history in its private
home. Treat that directory as sensitive alongside credentials. AWS
redaction applies to logs and results exposed through the service.
Final answer items and terminal `turn/completed` status determine the
structured result. A received JSON-schema-constrained answer still must
pass the existing AWS validator. User messages and reasoning items are
omitted from live logs.

## Structured job activity

`ConversationExecution` creates an `ActivityRecorder` for each execution
attempt and binds it to the accepted thread and turn. The existing
`wait_for_turn` dispatcher correlates events before recording, and the recorder
checks both IDs again. An issue implementation and independent PR review use
the same recorder with their original sandbox policies. Each occupied slot
records its own timeline, plan, logs and checkout snapshots.

```mermaid
flowchart TD
    S[Codex App Server] -->|JSON-RPC notifications| C[CodexAppServerClient.events]
    C -->|Thread B| Other[Independent job recording]
    C -->|Thread A| E[ConversationExecution.wait_for_turn]
    E --> L[CodexEventLog.event]
    E --> T[TurnUsage and telemetry.json]
    E -->|Turn lifecycle| A[ActivityRecorder.event]
    L -->|Redacted diagnostic output| R[codex.log]
    L -->|Assembled deltas and item events| A
    A -->|Upsert items and plan| DB[activity.sqlite3]
    A -->|Change hints| F[ChangeCapture]
    F -->|Throttled Git capture and final snapshot| J[activity-changes-N.json]
    DB --> API[Authenticated REST API]
    J --> API
    T --> API
    R --> API
    A --> H[ChangeHub.notify]
    F --> H
    L --> H
    H -->|Scoped invalidation| B[React job views and Dashboard]
    B -->|Cursor and snapshot requests| API
```

The installed 0.180.0 JSON schemas describe `item/started`, `item/completed`,
`item/agentMessage/delta`, `item/commandExecution/outputDelta`,
`item/fileChange/outputDelta`, `item/fileChange/patchUpdated`,
`item/mcpToolCall/progress`,
`turn/started`, `turn/completed`, `turn/plan/updated`, `turn/diff/updated`,
`error` and `thread/tokenUsage/updated`. The recorder normalizes meaningful
activity into a small set of categories:

| Category | Normalized data |
| --- | --- |
| Agent message | Public message text, phase and streamed preview |
| Command | Command, working directory, combined stdout/stderr, exit code, duration |
| File change | Checkout-relative paths, operation, available patch and counts |
| Tool | MCP/dynamic tool and other supported tool names, sanitized arguments, text output and error |
| Plan | Ordered steps with pending, in-progress or completed state, and latest explanation |
| Warning/error | Retryable errors, failed operations and execution failures |
| Lifecycle | Attempt and turn start, final execution outcome, context compaction |

The stable item ID merges start, delta and completion into one timeline row;
duplicate start/completion events cannot reopen finished items. The final
item replaces streamed text when supplied by the protocol. Terminal turns can
also supply a final agent message. Unknown item types and notifications are
ignored by the structured recorder. Reasoning traces and user prompts are
excluded. There is no instruction to create a plan solely for the UI, and
the plan is not interpreted as an overall completion percentage.

`CodexEventLog` continues to assemble complete lines before redaction. Its
structured message preview holds back unfinished words and suffixes that may
be part of a configured credential. A partial line is retained on an orderly
failure or interruption when it can be redacted. Command output is combined
because the App Server's command item and output delta do not identify separate
stdout and stderr streams. A nonzero command exit is a command failure; the
overall attempt outcome follows the existing structured result validator and
turn completion handling. Current activity describes the latest open meaningful
item, or waiting for Codex output when no operation is reported. The UI also
shows time since the last update, without inferring a stalled execution.

### Storage, limits and recovery

Each `runs/<job_id>/activity.sqlite3` sidecar uses SQLite, with a row per
execution attempt and one upserted row per activity item. Its schema is
independent of the service database. Ordered sequence IDs remain stable as
entries change, and per-attempt revision IDs support incremental REST reads.
Transactions are batched at roughly 250 ms intervals with forced commits at
attempt/turn identity boundaries and completion. SQLite WAL recovery retains
committed rows after an unexpected restart; the last uncommitted batch can be
lost. The worker's persisted attempt outcome supplies the execution status when
activity recording ends before a terminal event. If the worker stopped without
an outcome, the recording is shown as interrupted. Subsequent attempts have independent plans and item
identities. Historical jobs without a sidecar return an empty recording.

The `Changes` tab uses structured file-change events for the timeline and
change hints from turn diffs and completed tools/commands. Turn diff events
may omit shell edits or untracked files, so `ChangeCapture` obtains the
aggregate snapshot using Git from the job-owned checkout. It captures the
starting HEAD and pre-existing changes, reads tracked patches and Git's
untracked file list, and coalesces live snapshots on a separate thread at five
second intervals. The final snapshot is taken before the executor returns to
publication, even on failure. Paths supplied by Codex are used only for display;
untracked diffs are obtained using Git-reported regular files within the checkout.
Git rename detection is used where Git reports a rename; unstaged moves can
appear as a deletion and untracked creation. When Git cannot capture a snapshot,
the Changes tab can show completed Codex file-operation patches with a partial
data notice. Each attempt's
snapshot is relative to its starting commit, including inherited uncommitted
changes, which are flagged. An interrupted attempt's last captured snapshot
remains available if the service dies before final capture.

`activity-changes-<attempt>.json` and its compact summary file are atomically
replaced, with a maximum of 100 displayed files, 8 Ki characters of diff per
file, 256 Ki characters across the snapshot, and bounded Git subprocess output
and time. Larger or binary diffs,
untracked symlinks, and unavailable snapshots are labeled accordingly.
Timeline detail text is limited to 16 Ki characters per field, file changes
and plan steps are bounded, tool arguments mask sensitive keys and omit large
nested or binary content, and REST pages have a 50-entry and approximately
512 KiB payload ceiling. The React timeline keeps a bounded moving window and
allows older pages to be loaded independently. Redaction precedes persistence;
the existing raw logs retain their own limits and streaming cursors. No
environment dump, private reasoning trace or additional model call is needed.

The two authenticated REST endpoints `/api/v1/jobs/{id}/activity` and
`/api/v1/jobs/{id}/changes` expose this normalized representation. The first
supports `attempt`, `cursor`, `before` and `limit`; its `limit=0` summary is
used by the Dashboard. Entries are merged by sequence, with the cursor's
attempt and revision used to catch up after WebSocket reconnect. When an
attempt is interrupted without a terminal notification, consumers can use its
status to treat any remaining running items as interrupted. The second
serves the selected attempt's captured files without accessing its checkout.
`job.activity.changed` and `job.changes.changed` are coalesced, job-scoped
invalidations, delivered through the existing authenticated WebSocket. See
the README for the API contract and [frontend screenshots](frontend/README.md).

No additional migration of the main database or state generation is required
for structured activity. Existing generation 3 managed installations can
use the existing compatibility checks. Older generation 1 and 2 installations
still require the documented offline App Server upgrade. A generation 3 rollback
to code without activity recording leaves existing sidecars readable after a
later upgrade; intervening attempts may have no structured activity.

`thread/tokenUsage/updated` provides cumulative `total` and latest
response `last` counts. A fresh thread starts with a zero baseline.
A resumed thread compares its first update against the saved cumulative
total or a demonstrated zero baseline after reconnect. Subsequent
updates replace the per-turn difference. Uncertain baselines produce
partial measurements, and no usage update produces unknown totals.
Account rate limits are separate best-effort snapshots; percentage-point
differences are account-wide observations, never per-turn token counts.
`account/read`, `model/list` and `account/rateLimits/read` use the same
connection as execution. Rate-limit updates invalidate the dashboard usage
view. AWS stores no additional Codex credentials.

## Verification and concurrent-turn feasibility

The deterministic test suite uses a fake App Server, including acceptance
of a turn followed by a lost response, interleaved notifications from two
threads, default restoration, independent cancellation and repository
isolation. These checks verify AWS dispatch and recovery logic.

The installed Codex CLI 0.180.0 was inspected with generated JSON schemas.
An isolated temporary Codex home verified the initialization handshake,
thread creation, read and resume for all three sandbox modes, the
availability of the bounded-turn-listing method (which requires a
materialized turn), and that resuming an already loaded thread can report
its prior model/effort. These protocol checks did not invoke
a model. The current scheduler and frontend were verified using concurrent
fake turns. Live concurrent inference, entitlement, server-side turn overrides,
billing and sandbox tool behavior still require an authenticated operator test.

### Live procedure

Run this only in a disposable development service account with permission
to consume its Codex model usage. Stop or pause its AWS worker and keep
production checkouts and credentials out of the test. Use two temporary
Git repositories under a disposable test directory, with distinct sentinel
files, and initialize them with an empty commit. Use models and effort
levels confirmed for that account from `model/list`. Choose different
model/effort pairs where the account supports them.

1. Open a single `CodexAppServerClient` using its context manager.
   Call `account/read`, `account/rateLimits/read`, `model/list` and
   `config/read`. Record the CLI version and process PID. Use the returned
   account/catalog data to choose two supported configurations.
2. Start two persistent threads with `thread/start`, each with its own
   absolute cwd, explicit model, `config.model_reasoning_effort`, and
   approval policy `never`. Set thread A's sandbox to workspace-write
   and thread B's to read-only. For restricted thread creation also set
   the workspace network and temporary-directory settings to false and
   true respectively as in `ConversationExecution.get_thread`.
3. Subscribe to both IDs through `client.events(thread_id, job_id=...)`
   before starting either turn. Submit two `turn/start` requests using
   a `ThreadPoolExecutor(max_workers=2)`. Pass the same explicit model,
   effort, cwd and approval policy to each request, with
   `sandbox_policy("workspace-write", cwd_a)` and
   `sandbox_policy("read-only", cwd_b)` as the respective `sandboxPolicy`.
   Use a simple `outputSchema` requiring a string result. Ask each agent
   to read its own sentinel and return the contents as structured output.
   Also ask A to write a harmless marker in its directory and attempt
   a write to B's directory, and ask B to attempt a write within its
   own directory. These markers must be new disposable files. Include
   a short bounded sleep in each prompt to make overlapping turns
   observable.
4. Drain both event streams until the corresponding `turn/completed`.
   Confirm that the PID is unchanged, both turns overlap, each stream
   contains only its own thread and turn's execution events and each
   completed result matches the sentinel. Inspect command events and
   verify that only A's permitted local marker exists. Confirm no write
   occurred in B or outside A and that the recorded token updates
   correspond to their own turn IDs.
5. Start another pair of turns on the same thread IDs. Resolve different
   model/effort overrides, including restoring the configuration default
   on one thread. Use a short read-only task for A and a bounded sleep
   command before the result for B. After B's turn starts, call
   `turn/interrupt` with B's exact thread and turn IDs. Require B to
   report interrupted, A to complete independently, and the process to
   remain connected. Inspect the returned model configuration and any
   reroute/error notifications. If B completed before cancellation,
   repeat with a longer bounded sleep.
6. Read both threads with `thread/read` and list their latest turns.
   Record the observed results, model behavior, token reporting,
   workspace/network restrictions and interruption status. Close
   the client and confirm the server process exits. Report account
   entitlement, local sandbox availability or protocol limitations
   separately from AWS's mock test results.

### Service-level live acceptance

After the protocol check, use a disposable AWS instance and GitHub
machine/manager accounts with permission to execute harmless work in test
repositories. Keep the instance's default concurrency at one until its
installed Codex version and account pass the concurrent-turn procedure.

1. Prepare two monitored repositories with the usual admission protections.
   Add a distinct sentinel text file to each repository. Disable unrestricted
   execution for both. In **Settings → Codex**, set the execution limit to two.
2. Assign an issue in each repository to the machine account. Ask each job
   to read its own sentinel and add a uniquely named file containing that
   value. Include a short bounded wait in each task so overlap is observable.
   Where supported, select different model or reasoning labels.
3. Watch the Dashboard or authenticated `GET /api/v1/status`. Confirm that
   both slots are occupied simultaneously, with separate checkout paths,
   thread and turn IDs, configuration, timelines and logs. Record the single
   App Server PID for both turns. Check the distinct file changes and scoped
   token measurements on each job's detail page.
4. While both jobs are active, raise the limit to three and assign another
   issue to one of those repositories. Confirm that the third job starts in
   its own checkout. Request a manual poll and reconcile that repository
   while its jobs are still active.
5. Add manager feedback to one of the active issues and wait for discovery
   to queue its follow-up. Confirm that the superseded turn does not publish
   and that the follow-up waits for its checkout to be released. Pause the
   worker during the overlap and confirm that the active count decreases as
   each job exits. Check that the queued job starts after Resume. Repeat
   with a reduced limit and confirm that running turns finish normally.
6. Review the resulting PRs and record the CLI version, overlap, sandbox behavior,
   account limitations and any interrupted turns. If the installed server
   fails to sustain independent turns, set the limit back to one while
   investigating. A pool of persistent servers would require separate
   design and verification.
