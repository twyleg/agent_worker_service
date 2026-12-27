# Systemd acceptance checks in a disposable Linux guest

Run as a non-root service account with a systemd user manager, pipx, Git and
authenticated Codex. Use a disposable GitHub repository and separate manager
and machine credentials. Keep a private application-state backup.

1. Install a wheel with pipx, initialize an alternate `--home` and run
   `systemd install` with a custom loopback port and `--enable-linger --enable
   --start`. Use `systemctl --user cat agent-worker-service.service` to verify
   the base `ExecStart` points directly to the exported pipx executable.
   Use `agent-worker-service systemd status` to verify the running version,
   home, listener and enablement. Reboot and confirm the service starts.
2. Add a drop-in with `systemctl --user edit agent-worker-service.service`.
   Use a trusted proxy's actual source address for `FORWARDED_ALLOW_IPS` if
   testing via a separate proxy. Test authenticated WebSocket connections
   through the proxy and verify that a mismatched Origin is rejected.
   Reinstall the unit with no flags and verify that the running PID, port,
   home, enablement and drop-in are unchanged.
3. Queue multiple jobs and pause execution during an active turn. Verify it
   finishes publication and queued work remains queued after a graceful stop.
   Back up the state and install a second pipx package version with
   `pipx install --force`. Start through systemd without reinstalling the
   unit. Verify the journal, web header and API report the new running
   version and the earlier job history and queued work remain. Resume the
   worker and check publication.
4. For a legacy installation, use a separate guest or state snapshot. Set up
   a custom home, listener, enablement and drop-in. Follow the README
   migration procedure with a different normal pipx version from the active
   slot. Check the application state and user configuration after cutover.
   With an interrupted legacy transaction, verify migration stops before
   replacing the base unit and retains the transaction and its backup.
5. Uninstall the base unit. Verify it is stopped and disabled, with the
   drop-in, service home, pipx installation and lingering preference intact.
