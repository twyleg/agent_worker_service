# Working on agent_worker_service

This is a standalone Python 3.11+ service. It must run without the original `agent_worker` package, a VM, or a host controller.

## Readability and Clean Code

Apply Robert C. Martin’s Clean Code principles pragmatically. Prefer code that a maintainer can understand on the first reading, even when it takes more lines.

- Use names that express intent in the vocabulary of the workflow. Distinguish an issue, a pull request, a review request and a queued job.
- Give each function one clear responsibility. Keep the main workflow readable from top to bottom. Extract a helper when its name explains a meaningful step or decision.
- Prefer guard clauses and named conditions to deep nesting. Use a plain loop when a comprehension would combine filtering, transformation and side effects.
- Put independent assignments and state changes on separate lines. Reserve tuple unpacking for values that belong together.
- Keep decisions separate from side effects where practical. Make database writes, subprocess launches and GitHub mutations easy to spot.
- Keep each business rule in one place. Allow similar code when it represents different rules that can change independently.
- Explain the reason for a constraint, workaround or unusual ordering in a comment. Remove comments that merely repeat the code.
- Leave touched code easier to understand. Keep unrelated refactoring out of the change. Avoid speculative abstractions and arbitrary function-length limits.

## Python conventions

- Use absolute imports rooted at `agent_worker_service` for internal modules. Separate standard library, third-party and application imports with blank lines.
- Add type hints to new or changed function signatures. Prefer domain types for stable data structures. Validate external input at the boundary.
- Catch specific exceptions where recovery or useful context is possible. Preserve the original cause when translating an exception. Make failures visible without exposing secrets.

## Architecture and behavior

- Use `simple_python_app.subcommand_application.SubcommandApplication` for CLI registration and dispatch. Keep handlers thin and reuse the service’s configuration, validation and redaction. Keep framework dependencies out of the workflow and web layers.
- Keep HTTP handlers thin. The browser and REST API must use the same validation, authorization and workflow operations.
- Keep blocking GitHub, Git and Codex calls off the HTTP event loop. Preserve a single active worker for each state directory.
- Keep execution and publication separate. Codex produces results. The workflow decides whether and how to publish them.
- Recheck eligibility before irreversible actions. Repository removal during a job must prevent subsequent publication. Preserve the synchronization that makes this guarantee possible.
- Keep retries and restart recovery safe. If GitHub accepted a write but the response was lost, reconcile the remote state before repeating it.
- Preserve the separation of manager, registration and management credentials. Keep the manager token off the service. Keep reviews read-only and unrestricted execution opt-in.
- Preserve existing API contracts, persisted state and GitHub publication markers. For intentional changes, document compatibility and migration.

## Verification

Read the relevant code and tests before editing. For bug fixes, reproduce the failure with a regression test when practical. Test observable behavior, including the failure path, using fake services, temporary repositories and a fake Codex executable.

Set up the standard development environment from the repository root.

```bash
python -m venv venv
source venv/bin/activate
pip install -e '.[dev]'
```

In Fish, activate the environment with `source venv/bin/activate.fish`. Editable installations expose changes to Python source files and install the CLI entry point. Reinstall after changing package metadata, dependencies or entry points.

Declare development dependencies in `[project.optional-dependencies]` in `pyproject.toml`. Keep `test` (pytest, HTTPX, build), `lint` (Black, Ruff), `type` (mypy) and `docs` (Sphinx and its theme) independently installable with `pip install -e '.[EXTRA]'`. Compose `dev` from those extras plus tox and Twine. Keep development tools out of runtime dependencies and avoid duplicate requirements files.

Use tox 4 as the shared test entry point for local development and CI. Keep supported Python environments and checks in `tox.ini`. Run these commands from the repository root.

```bash
tox -e pytest -- tests/test_service.py  # Focused pytest run
tox -e py311                          # One Python version
tox -e cli                            # Installed wheel and CLI checks
tox                                   # Full matrix and packaging checks
```

The full matrix is `py311`, `py312`, `py313`, `py314` and `cli`. Use `tox -e pytest` for the current interpreter, `tox -e py311,cli` for a local subset and `--` to forward arguments to pytest. Tox tests the installed wheel using the `test` extra in pytest environments and only runtime dependencies in the CLI environment. Each environment should install only the dependencies required for its task.

Report any skipped or unavailable interpreters separately from passing environments. CI must run each configured matrix entry. For packaging, entry point or web asset changes, verify the installed wheel outside the source tree.

Use Versioneer for Git-derived versions, with unprefixed release tags. Keep package metadata in `pyproject.toml` and the setuptools Versioneer hooks in `setup.py`. Keep packaged templates, static assets and systemd units under `agent_worker_service/resources/`.

Update the README when setup, configuration, API behavior or operating procedures change. Report what changed, which checks ran, failures and anything still unverified.
