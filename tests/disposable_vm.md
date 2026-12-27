# Disposable VM acceptance test

Run this test on a throwaway Linux VM with systemd, Python 3.11+, Git, pipx and
an authenticated Codex CLI 0.180.0 or newer. Use disposable GitHub machine credentials and a
separate trusted manager account with a test repository configured as described
in the README. Publish guest TCP port 8765 to a restricted host interface.
Use HTTPS or a trusted isolated test network for the published port. Keep the
manager token outside the guest.

The test uses two distinct upstream commits that implement managed-update
protocol 1 and state generation 3, plus an older incompatible commit available
through an upstream tag or branch. Record the expected full SHAs before the
test. A suitable base release must contain the new systemd and update code.
Choose refs that differ from the starting commit. Do not run these operations
on the developer's existing service or pipx environments.

## 1. Provision before initialization

As the guest's dedicated, non-root service account, install a pinned compatible
revision with pipx and install the integration without flags. Provisioning can
use the guest console or a noninteractive account command before the user bus
is running.

```bash
pipx install "git+https://github.com/twyleg/agent_worker_service.git@BASE_SHA"
agent-worker-service --version
agent-worker-service systemd install --host 0.0.0.0 --port 8765
agent-worker-service systemd status
```

Check that the unit and launcher exist and initialization has not occurred.
If the user bus is unavailable, the status should report deferred daemon reload.
Initialize with the disposable machine token, then enable lingering, startup
and immediate start. Record the output, including the active pipx environment.

```bash
agent-worker-service init --developer MACHINE_ACCOUNT --manager MANAGER_ACCOUNT --allow-unrestricted
agent-worker-service systemd install --enable-linger --enable --start
agent-worker-service systemd status
```

Create and enable an unrelated harmless user service (for example a oneshot
that writes a marker to the guest user's temporary test directory) to check
uninstall isolation. Save the management credential privately on the host for
subsequent requests. Register a test repository from the trusted host and
record its registry and any existing job IDs.

## 2. Reboot and check before SSH login

Reboot the VM from the hypervisor or guest console. Do not log in via SSH or
start any user session in the guest. From the host, poll health for up to two
minutes and check the version through the published port.

```bash
base=http://127.0.0.1:8765/api/v1
for attempt in $(seq 1 60); do
    curl --max-time 2 -fsS "$base/health" && break
    sleep 2
done
curl --max-time 5 -fsS "$base/health"
curl --max-time 5 -fsS "$base/version"
```

Expected: `{"status":"ok"}` and the starting version before the first SSH
login. Record the boot time and host request timestamp.

## 3. Install a development branch through Settings

Open the published dashboard with the management credential. In Settings,
select Development branches, load refs, select the compatible branch, review
and copy the displayed full SHA, then confirm and install. Keep the page open.

Expected: the original version remains running during staging. The status shows
draining, stopping, activation and verification, the page reconnects, and the
running commit equals the exact copied SHA. Slot B is active and the initial
slot is retained. Verify through authenticated `/api/v1/software` and public
`/api/v1/version`. The normal pipx link must still refer to its original slot.

## 4. Update with an active job

Assign a disposable test issue that holds Codex in a predictable long-running
turn and queue another eligible issue. While the first is running, select and
confirm another compatible upstream revision. Observe that staging occurs while
work continues and activation waits for the active job and its publication.
Release the job's test hold. Check that the first job completes, including its
publication, and the next job remains queued until activation verifies and the
worker is released. Repeat with the operator initially paused and verify that
it stays paused following activation. Record the job transitions and update
stage timestamps.

## 5. Exercise failed candidates and recovery

Select the incompatible upstream ref, confirm its SHA and observe staging
failure. Confirm the original service stays healthy, its running SHA is
unchanged and the error appears in Settings.

To exercise failure after staging, use a disposable upstream test ref that
advertises the same compatibility contract but intentionally fails startup or
verification. Select it in Settings. Confirm the candidate is stopped, the old
launcher target restored, the previous version verified healthy and the
outcome reports automatic rollback. If no such public test ref exists, record
this step as unavailable; the fake-systemd suite exercises the failure path.

For interrupted activation, reboot or terminate the transient updater after
the launcher switches while the gate is set. Confirm that no new job runs on
boot, then execute `systemd recover --confirm` through the retained CLI or
standalone helper as documented. Verify the previous version and gate status.

## 6. Restore the retained version

After another successful update, add a new repository or job while the new
version runs. Record the registry, identity, existing jobs and new state.
Choose Restore previous version in Settings and confirm. Expected: no download
is necessary, the previous compatible version starts, and the newer registry,
queue, job history and credentials are still present. Verify management and
registration authentication with their existing credentials. Check the original
machine token file hash locally without printing its content.

## 7. Uninstall

As the guest service account, run `agent-worker-service systemd uninstall` via
the active managed launcher. Check that the managed unit is inactive and
disabled, the unrelated service and lingering remain, and the AWS data
(directory, credentials, registry, queue, checkouts and logs) and both pipx
environments still exist. Reboot and verify the unrelated user service starts.

Record each step as passed, failed or unavailable, with the starting and
selected SHAs, version outputs, transaction outcomes, job transitions and any
errors. Destroy the disposable VM after collecting redacted evidence.


## Manual repository reconciliation

With a monitored repository and a Codex job in progress, open Repositories,
expand the repository row and select **Reconcile**. Verify that the button is
disabled while queued or running, the operation and elapsed time update live,
and the expanded row and filters survive updates. Verify both checkboxes
are accessible in the collapsed row, with descriptive header tooltips.
Check that the reconciliation log appears below the details, updates live,
includes investigation results and failures, and remains available after
completion or restart. Check both themes and a
narrow browser viewport for horizontal overflow. Verify that the request is
queued until the running job finishes, repeated requests coalesce, and the
dashboard shows the repository,
operation, elapsed time and result. Verify that only the selected repository
receives reconciliation requests and its last successful timestamp survives a
service restart. Normal responsibility, notification and inventory polling
should continue on their usual schedules. A missed event or inconsistency
outside normal polling may require this manual action.
