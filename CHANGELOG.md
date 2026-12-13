# Changelog

## 0.10.0

- Let change tasks request a local branch before launching the worker, and give both reviewers the starting commit and task ref so committed changes verify cleanly.
- Keep the full independent review pool available when a task pins its worker CLI or model.
- Carry verified Antigravity (`agy`) hook session context across handoffs and independent reviews.
- Deduplicate terminal error notifications and classify account-wide auth failures surfaced through the `ai-memory` ledger as `account_stop`.
- Run review sandboxes with a disk-backed temporary directory (`review-tmp/<task_id>`) and add a disk-headroom check to `doctor` / `setup --check`.
- Overhaul `README.md` for clarity and accuracy while preserving moved operational details across `docs/`.

## 0.9.1

- Fix Gemini routing evidence and track verified Hermes Code updates (#4).
- Migrate the pinned Hermes Code checkout atomically (#5).
- Offer GPT-6.2 Sol and Astra to Jev (#6).

## 0.9.0

- Add compact Hermes error notices for blocked and failed-verification tasks.
- Add editable wait progress updates and configurable notification settings.
- Reject acceptance criteria a read-only analysis worker can never satisfy (file_changed; file_exists on a missing path) at submit time.
- Stop trying further routes after two consecutive identical acceptance failures with no file changes, name the failing criteria in the attempt reason, and echo the effective route pin in the submit reply.
- Fix CI test collection: test modules that import repository-root code now insert the repository root on sys.path instead of relying on collection order.

## 0.8.0

- Full ai-memory integration for Antigravity (AGY): verify attempt markers directly against hook-captured session pages, enabling managed memory handoffs and cross-attempt repair rotation for AGY.
- The quota reserve is configurable (`quota-reserve`, default 30): a subscription route is excluded when any window has that percent or less remaining.
- `hermes cli-router setup` accepts --ai-memory, --jev, --no-input, --strict and --json for headless installs; Jev and ai-memory are recorded as chosen only when you say so or when ai-memory is installed.
- Report chosen ai-memory and Jev failures as structured `degraded` records with stable codes, documented in docs/troubleshooting.md.
- Honor direct plugin-relative settings, use safe Jev failure causes, and validate existing configs without overwriting them; setup choice flags apply only when creating a config.

## 0.7.0

- Doctor reads the Jev connection from plugin-relative settings, avoiding a false missing-configuration warning.
- Expose the existing repository-scoped recover action in the tool schema.
- submit accepts an optional short label, shown in status and wait.
- status and wait now show which CLI and model run the task (`route`, `routes_used`)
- hermes cli-router setup: one-command first run (creates cli-router.yaml, checks the machine); install is now two commands.
- doctor no longer reports a fresh install as failing plugin-wiring when no platform_toolsets list exists.

## 0.6.0

- The OpenRouter free fallback is now opt-in (providers.opencode.enabled: true), so default installs no longer fetch the catalog or warn on every task.
- Add a `cli-router.yaml` config file in the Hermes home for providers, model exclusions, Jev, ai-memory, review and worker limits.
- Independent review can be switched off, and a skipped review is recorded as skipped, never as passed.
- A bounded worker pool replaces the single host-wide slot, so different repositories run side by side; the default is 2 workers and same-repository changes stay exclusive.
- Configuration errors fail loudly.
- Task handoff waits up to 90 seconds for the ai-memory ledger before stopping, so a slow write no longer blocks a healthy task.
- Align the `plugin.yaml` version with `pyproject.toml`.

## 0.5.0

- Add a local diagnostic journal (`runtime/cli-tasks/events.log.jsonl`, 30 days / 1 MB retention) and a `diagnose` action that writes a redacted bundle for bug reports. No telemetry and no network calls.
- Route creative tasks using Design Arena ELO evidence in the benchmark index and profiles, with a per-model routing toggle.
- Make ai-memory integration optional with `enabled`, `disabled`, and `auto` modes; standalone mode runs workers and reviewers without managed memory.

## 0.4.1

- Add a tokenless `recover` action: reaps dead tasks of a repository to `interrupted` with a checkpoint capture, guarded by the repository lock, so a crashed orchestrator no longer needs the owner token to clean up.
- Make the Jev handoff gate resilient: the assessment retries once and falls back to a deterministic continue-on-progress decision recorded as a route warning, instead of blocking tasks whose work is already done.
- Let analysis-mode tasks share the repository lock under a shared non-blocking lock while change tasks keep exclusivity; conflicting submissions get an immediate busy error and analysis submits never reap orphaned tasks.
- Check the repair-attempt marker against every fetched ledger event before rendering the bounded context, so byte-limit truncation can no longer hide the marker and block the repair leg.

## 0.4.0

- Initial public release. Routes coding tasks across Codex, Claude Code, Kimi and Antigravity with quota-aware rotation, sandboxed execution and independent review.
