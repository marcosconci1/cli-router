<p align="center">
  <img src="docs/banner.png" alt="cli-router" width="360"/>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue" alt="License: MIT"/></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+"/>
  <a href="https://github.com/marcosconci1/cli-router/actions/workflows/tests.yml"><img src="https://github.com/marcosconci1/cli-router/actions/workflows/tests.yml/badge.svg" alt="Tests"/></a>
</p>

<p align="center">
  <b>Quota-aware task routing across AI coding CLIs, with independent code reviews.</b><br/>
  A <a href="https://github.com/NousResearch/hermes-agent">Hermes Agent</a> plugin.
</p>

AI coding subscriptions carry separate usage limits and reset windows. When one CLI hits its limit mid-task, other subscriptions often have idle capacity.

`cli-router` adds quota-aware task delegation to [Hermes Agent](https://github.com/NousResearch/hermes-agent), pooling multiple installed AI coding CLIs.

## Features

- **Live quota routing** — Reads usage windows from configured providers and picks a CLI with headroom.
- **Quota reserve** — Excludes a subscription route at or below `quota-reserve` (default 30%).
- **Benchmark model selection** — Ranks eligible models from public coding benchmarks.
- **Controlled execution** — Runs under `bwrap` write restrictions and `systemd-run` limits, committing on the selected branch.
- **Independent reviews** — Two distinct models in fresh contexts and disposable snapshots review changes by default.
- **Cross-CLI continuity** — Persists checkpoints with `ai-memory` so another CLI can continue after quota limits or failures.

## How it works

```mermaid
flowchart LR
    Submit[Task submission] --> Route[Quota-aware routing]
    Route --> Worker[Worker execution]
    Worker --> Commit[Commit]
    Commit --> Review{"Independent reviews (default)"}
    Review -->|Both pass| Done[Completion]
    Worker -->|Quota limit or check fail| Handoff{ai-memory active?}
    Review -->|Fail| Handoff
    Handoff -->|Yes, handoff| Route
    Handoff -->|No, standalone| Stop[Stop after 1 attempt]
```

**Standalone** (`ai-memory: disabled`, or `auto` when unavailable) runs one worker attempt without cross-attempt handoff, stopping on quota exhaustion or failed review with partial changes preserved. **Managed `ai-memory`** confirms attempts in the ledger and hands off across CLIs on quota limits, failed checks, or failed review, failing closed if confirmation fails. Independent reviews are on by default (`independent-review: true`) and configurable.

## Quick start

```bash
hermes plugins install marcosconci1/cli-router --enable
hermes cli-router setup
```

Restart the gateway (`hermes gateway restart`), then ask Hermes:

> "Use `cli-router` to fix the failing test in `tests/api.py` in `/path/to/repo` on branch `fix/api-test`."

See [Installation](docs/install.md#first-run) for `cli_router` JSON parameters (`submit`, `wait`, `label`, `branch`, route pinning).

## Supported CLIs

`codex`, `claude`, and `kimi` include live quota fetchers; `agy` is supported with unknown quota (benchmark-ranked); `opencode` is an experimental opt-in OpenRouter free fallback. See [Quota behavior](docs/quota.md) for caching, custom fetchers, and reserve rules.

## Optional integrations

Neither is required for basic routing: without Jev, routing uses deterministic benchmark ranking and progress-based retries; without `ai-memory`, tasks run standalone (one worker attempt).

- **[ai-memory](https://github.com/akitaonrails/ai-memory)** — Persistent task context, cross-CLI handoffs, and ledger-confirmed attempts.
- **Jev** — Task-aware model selection and retry-handoff decisions, with deterministic fallback.

See [Optional integrations](docs/optional-integrations.md) for setup, authentication, and plugin/model configuration.

## Requirements and limitations

- **Platform**: Linux with `bwrap`, Git, and `systemd-run`; Hermes Agent >= 0.22; Python >= 3.11; one or more authenticated CLIs ([Requirements](docs/install.md#requirements) covers Ubuntu 24.04+ AppArmor userns).
- **Sandbox limitations**: `bwrap` mounts host `/` read-only and masks `.env`, `.env.*`, and `credentials*` under `$HOME` outside the repo, while other host files and repo secrets stay readable and network access remains open; Codex implementation attempts use Codex's native sandbox (Codex reviews use the outer sandbox). See [The sandbox](docs/sandbox.md).

## Configuration and documentation

Settings live in `<hermes-home>/cli-router.yaml`; run `hermes cli-router setup --check` to verify readiness or `diagnose` for a redacted local bundle.

[Installation](docs/install.md) · [Configuration](docs/configuration.md) · [Optional integrations](docs/optional-integrations.md) · [Quota behavior](docs/quota.md) · [The sandbox](docs/sandbox.md) · [Troubleshooting](docs/troubleshooting.md) · [Wiki](wiki/Home.md)

## License and acknowledgments

`cli-router` is not affiliated with Anthropic, OpenAI, Moonshot AI, or Google. It reads local provider CLI credentials to check quota; you are responsible for provider ToS compliance.

MIT. Quota fetchers (`quota_providers/`) adapt [rarf/hermes-quota-plugin](https://github.com/rarf/hermes-quota-plugin) (MIT); `benchmarks/` derives from [Akita's LLM benchmark post](https://akitaonrails.com/2026/10/28/llm-benchmark-v4-gemini-4-argon-gpt-sol-6-1-terra-kimi-k3-1-pro-claude-sonnet-5-5/).
