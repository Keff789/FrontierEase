<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/frontierease-logo-dark.svg">
    <img src="docs/assets/frontierease-logo.svg" width="420" alt="FrontierEase">
  </picture>
</p>

<p align="center"><strong>Frontier intelligence. Efficient execution.</strong></p>

<p align="center">FrontierEase lets a premium coding agent delegate whole work packages to self-hosted or other authorized workers through the Model Context Protocol (MCP), with server-side acceptance checks and measurable results.</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue.svg" alt="License Apache-2.0"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.11%20%7C%203.12-blue.svg" alt="Python 3.11 | 3.12"></a>
  <a href="docs/install.md"><img src="https://img.shields.io/badge/platform-Linux-lightgrey.svg" alt="Platform Linux"></a>
  <a href="docs/architecture.md"><img src="https://img.shields.io/badge/MCP-stdio-green.svg" alt="MCP"></a>
</p>

<p align="center">
  <a href="https://github.com/Keff789/FrontierEase/releases/latest">Latest release</a> ·
  <a href="docs/README.md">Documentation</a>
</p>

<p align="center"><sub><em>Formerly InferSplice.</em></sub></p>

## Why

Premium coding agents spend most of their tokens re-reading context and typing code that cheaper workers could produce. FrontierEase lets them delegate whole packages — modules, tests and docs — to self-hosted open-weight models or other authorized subscriptions, while server-side acceptance checks verify the result. The premium agent plans and reviews instead of typing; the worker does the package.

## Measured result

XL fixture (seven dependent modules, 30+ tests, README; hidden validator with 14 checks), caller Claude Code with the same model in all runs:

| Setup | Caller cost | Caller output tokens | Wall time | Checks |
| --- | --- | --- | --- | --- |
| Claude alone (3 runs) | 1.10-1.31 USD | 31-40k | 244-305 s | 14/14 |
| FrontierEase, module packages (0.8.0) | 0.40-0.58 USD | 5.5-7.7k | 960-1591 s | 14/14 |
| FrontierEase, one `feature` package to a pi worker with a shell (0.8.1, 3 runs) | 0.31 USD | 3.7-4.0k | 520-630 s | 14/14 |

Caveats: one fixture, few runs, self-hosted worker speed varies; wall time is about 2x longer. Method and older runs: [usage reporting](docs/usage-reporting.md).

## How it works

<img src="docs/assets/frontierease-overview.svg" alt="Overview: an MCP caller selects a template, FrontierEase routes and runs a sandboxed worker, verifies the result server-side, applies changes and records telemetry" width="100%">

1. The caller picks a template and supplies short `vars` instead of writing a prompt.
2. FrontierEase routes the package to a worker using hints, observed success, `routing` tiers (`standard`, `strong`, `reserve`) and fallback.
3. The worker runs sandboxed with Bubblewrap and writes in a private copy of the workspace.
4. The server-side `verify` check runs the configured acceptance command.
5. Changes are applied back to the workspace: declared paths scope them, conflicts are reported, and deletions apply only when named.
6. The caller receives a compact result with telemetry; after substantial delegated work it calls `review_task`.

<details>
<summary>Technical architecture diagram</summary>

```mermaid
flowchart TD
    C["MCP caller: Claude Code, Codex, other clients"] --> M["FrontierEase MCP server"]
    M --> T["Templates and batch expansion"]
    T --> R["Routing and policy: tiers, fallback, data policy"]
    R --> I["Sandboxed execution: Bubblewrap, private copy"]
    I --> W["Workers: pi, OpenCode, ACP agents"]
    W --> E["Self-hosted endpoints"]
    W --> H["Hosted APIs"]
    I --> V["Server-side verification"]
    V --> A["Apply changes: paths, conflicts, deletions"]
    A --> O["Compact result and telemetry"]
    O --> L["Telemetry and usage ledger"]
    O --> C
    C -. "review_task" .-> L
```

</details>

## Features

**Delegation**
- Built-in templates `feature`, `module`, `tests`, `change`, `fix`, `docs`, `explore`, `spec`, `review`; operators add or replace templates with `prompt_templates`.
- `batch` starts 1–10 packages of one template in a single `delegate_async` or `delegate_blocking` call, all-or-nothing.
- `delegate_async`, `wait_job`, `wait_jobs`, `cancel_job` and `job_result` for asynchronous jobs; `delegate_blocking` for one blocking call.
- `agent: "auto"` routing tiers `standard`, `strong` and `reserve`, with fallback and `fallback_chain`; the next worker goes on with the files of the one before.
- `peer_review` (experimental, off by default) adds a read-only review session after the acceptance check.

**Workers**
- `pi` backend pinned to 1.10.0, with optional sandboxed shell (`pi_shell`), read-only tool paths, session continuation and stall detection (`pi_stall_test_runs`, `pi_stall_seconds`).
- OpenCode and ACP agents, including Codex and Antigravity through official interfaces.
- Self-hosted OpenAI-compatible endpoints and hosted APIs; credentials stay outside the sandbox.
- `pi_mask_tool_results` (experimental, off by default) masks old tool results to keep the cached prompt prefix stable.

**Safety**
- Private workspace copies under `.frontierease-jobs/` for isolated write packages; changes apply only to files unchanged since the start.
- Server-side acceptance checks (`verify`) with bounded output, one repair turn by the same worker after a failed check, and `verification_status` telemetry.
- Tests the caller wrote (`accept`) decide in their original version; worker tests that pass without the work, or that never ran, are named.
- Declared `paths` scope write packages; out-of-scope changes are reported as `outside_paths` and must not be needed for the check, conflicts are reported as `conflicts`, and deletions apply only for exactly named files.
- Data policy: `allow_external`, `confidential` and operator-approved external agents (`external_approved`); local routes require loopback addresses.

**Observability**
- Local telemetry and automatic evaluation records for tasks, attempts, timing and quality.
- Usage ledger, price catalog and `frontierease report` for usage, cost and savings comparisons.
- `review_task` records structured caller quality, completeness, tests, corrective actor and rework in one atomic call.
- `report_feedback`, `report_issue` and task diagnostics for bounded feedback and failure analysis.

## Quick start

Install on Linux with Python 3.11 or 3.12. From a reviewed source checkout:

```sh
uv sync --locked --no-dev --python 3.12
.venv/bin/frontierease --help
```

Or install a reviewed wheel bundle with hash-checked dependencies:

```sh
uv pip install --python /absolute/path/to/venv/bin/python --require-hashes \
  -r /absolute/path/to/bundle/requirements.lock.txt
uv pip install --python /absolute/path/to/venv/bin/python --no-deps \
  /absolute/path/to/bundle/*.whl
```

Keep a private configuration outside the checkout and pass it explicitly. See [installation and first MCP connection](docs/install.md) for the offline readiness check and Codex setup.

Register the server with Claude Code (user scope, 900-second tool timeout, optional delegation instructions):

```sh
python3 scripts/setup_claude.py --command /absolute/path/to/frontierease \
  --arg=--config --arg /absolute/path/to/private/config.yaml --instructions
```

Then ask Claude to call `frontierease.health_check` once. For blocking delegation in an interactive Claude session, start it with `CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS=0 claude`. See [Claude Code setup](docs/claude.md).

A minimal `delegate_async` call (configure a `pytest` entry under `verification_commands` with `allow_args: true` first):

```json
{
  "agent": "auto",
  "workspace": "/srv/project",
  "template": "feature",
  "vars": {
    "spec": "docs/spec.md",
    "tests": "tests",
    "files": "src/app.py, tests"
  },
  "verify": {"command": "pytest"}
}
```

Wait for the returned `job_id` with one `wait_jobs` call. The `feature` template sets `write: true`, derives `paths` from `files` and passes `tests` as the default `verify` arguments.

## Documentation

| Document | What it answers |
| --- | --- |
| [Documentation index](docs/README.md) | Entry point to every guide in `docs/`. |
| [Installation and first MCP connection](docs/install.md) | Locked source or wheel install, offline MCP check and Codex setup. |
| [Claude Code as an MCP caller](docs/claude.md) | Claude Code registration, delegation instructions and features since 0.7. |
| [Remote access](docs/remote-access.md) | SSH stdio today and planned authenticated Streamable HTTP access. |
| [Shared scheduling and recovery](docs/shared-scheduling.md) | Cross-process queues, shared limits, leases and timeout profiles. |
| [Rutherford integration decision](docs/rutherford.md) | ACP foundation, authenticated external agents, jobs, isolation and checks. |
| [Usage, cost and savings reporting](docs/usage-reporting.md) | Caller and worker usage collection, reports and paired savings comparisons. |
| [Evaluation methodology](docs/evaluation.md) | Quality, efficiency and reliability metrics and benchmark protocol. |
| [Observability and feedback](docs/observability.md) | Telemetry signals, task correlation, feedback tools and ownership. |
| [Architecture and vision](docs/architecture.md) | Product layers, hybrid delegation, adapter contracts and upstream direction. |
| [Roadmap](docs/roadmap.md) | Proposed milestones, acceptance gates and near-term priorities. |
| [Continuous integration and release gates](docs/ci.md) | CI checks, fault tests, observability contracts and release policy. |
| [Licensing and source provenance](docs/source-provenance.md) | Apache-2.0 and MIT terms, upstream attribution and contribution clearance. |
| [Bootstrap implementation](docs/bootstrap.md) | Foundation-first setup sequence and integration constraints. |
| [Contributing](CONTRIBUTING.md) | Contribution workflow and project standards. |
| [Security policy](SECURITY.md) | Security reporting and handling policy. |
| [Coding agent instructions](AGENTS.md) | Instructions for human and AI-assisted changes. |
| [Changelog](CHANGELOG.md) | Released user-visible changes from 0.1.0 to 0.10.0. |

## Status

Early stage, Linux only, Python 3.11 and 3.12. The native stdio MCP server, delegation jobs, prompt templates, server-side checks, private copies, telemetry, usage reports and `review_task` are implemented. Experimental and off by default: `peer_review` and `pi_mask_tool_results`. See the [roadmap](docs/roadmap.md) for milestone gates.

## License

FrontierEase product contributions are distributed under [Apache-2.0](LICENSE). The vendored Rutherford source retains its [MIT license](third-party/rutherford/LICENSE) and upstream attribution. See [NOTICE](NOTICE) and the [source provenance and licensing record](docs/source-provenance.md).
