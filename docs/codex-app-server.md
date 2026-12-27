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
    participant W as Worker
    participant E as LocalExecutor / ConversationExecution
    participant C as CodexAppServerClient
    participant S as codex app-server
    participant G as GitHub
    R->>C: start()
    C->>S: initialize
    S-->>C: CLI version
    C->>S: initialized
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
    loop Execution
        S-->>C: item and token usage notifications
        C-->>E: thread-specific events
        E->>E: Flush redacted log and telemetry
        Note over C,S: Other account or model queries can interleave
    end
    S-->>C: turn/completed
    C-->>E: terminal event
    E->>E: Validate and persist final result
    E-->>W: Structured result
    W->>G: Recheck eligibility and publish using existing markers
    R->>W: Stop claiming jobs and drain active work
    R->>C: close()
    C->>S: Close stdin and reap process group
```

The scheduler still executes one job at a time. Parallel scheduling,
approval UI, interactive steering, remote servers and alternate agents
are outside this implementation.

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
  worker releases the checkout. Unexpected exit and protocol-stream
  failures fail pending requests and active executions and trigger a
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
a model. The actual billing, server-side turn overrides, concurrent
inference and sandbox tool behavior require an authenticated live test.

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

For an unauthenticated development environment, this procedure can be
deferred without consuming model usage. The production scheduler must remain
serial regardless of the outcome.
