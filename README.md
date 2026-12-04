# FrontierEase

*Formerly InferSplice.*

**Frontier intelligence. Efficient execution.**

Observable, measurable orchestration for heterogeneous AI models and coding agents.

FrontierEase is an early-stage open-source project for delegating software engineering tasks across local models, hosted model APIs and existing coding agents through the Model Context Protocol (MCP).

> **Project status.** FrontierEase has a published native Linux foundation. This branch develops local multi-client orchestration, with publication gates listed in the roadmap.

## Why FrontierEase?

**Bring your own agents, subscriptions and open-weight models.** The primary use case is to offload suitable work from a premium coding agent to other authorized subscription-backed clients and self-hosted models, while preserving independent verification and measuring the complete workflow. Existing client logins should be reused through official supported interfaces; users should not need duplicate API keys for subscription-backed delegation.

Different models and agent runtimes excel at different tasks. FrontierEase aims to make them interchangeable without requiring the calling agent to understand every provider, authentication method or execution environment.

- **Provider independence:** connect hosted and self-hosted inference through configurable adapters.
- **Two execution modes:** consult a model directly or delegate a complete task to an existing agent, preferably through the Agent Client Protocol (ACP), with headless CLI/SDK adapters where needed.
- **Low-friction setup:** discover installed clients and available capabilities, reuse official client-managed authentication, and offer guided configuration for custom inference endpoints.
- **Local-first control:** explicit workspace permissions, execution limits and data-routing policies.
- **Observable collaboration:** trace delegated tasks, surface recovered failures and capture independently verified outcomes alongside agent feedback.
- **Continuous improvement:** use FrontierEase in its own development to identify integration friction and improve reliability through regression tests.
- **Measurable outcomes:** evaluate task success, resource consumption and orchestration overhead against reproducible baselines.

## Intended architecture

[Original conceptual architecture illustration (legacy InferSplice branding)](docs/assets/infersplice-architecture.png). The current conceptual diagram is below.

<details>
<summary>Technical architecture diagram</summary>

```mermaid
flowchart TD
    C["MCP clients: Claude Code, Codex, Grok Build, others"] --> M["FrontierEase MCP interface"]
    M --> O["Orchestration and policy"]
    W["Management UI (planned)"] -.-> O
    O --> A["Agent adapters"]
    O --> P["Model / provider adapters"]
    A --> CLI["ACP / official headless CLI / SDK"]
    A --> OC["Generic coding runtime"]
    OC --> P
    P --> L["Local inference"]
    P --> H["Hosted APIs"]
    O --> T["Task telemetry and diagnostics"]
    C -. "Task feedback" .-> T
    T -. "Evidence for future routing" .-> O
```

</details>

For the detailed design, see [Architecture and vision](docs/architecture.md).

## Getting started

The local candidate has been verified on Linux with Python 3.11 and 3.12. Follow the [installation and first MCP connection guide](docs/install.md) for a locked source or wheel installation, an offline readiness check and Codex setup. OpenCode and explicitly configured ACP agents require Bubblewrap.

```sh
uv sync --locked --no-dev
.venv/bin/frontierease --help
```

Configure one MCP stdio server with the executable `.venv/bin/frontierease` from this checkout. Pass `--config` with the absolute path of a local copy of the [sample configuration](examples/frontierease.yaml). The server starts with zero configured routes when no configuration is supplied. Run it as an unprivileged user. The [Rutherford integration decision](docs/rutherford.md) describes the active compatibility paths and release gates.

## Project documentation

- [Vision and architecture](docs/architecture.md)
- [Roadmap](docs/roadmap.md)
- [Observability and feedback](docs/observability.md)
- [Claude Code setup](docs/claude.md)
- [Shared scheduling and recovery](docs/shared-scheduling.md)
- [Evaluation methodology](docs/evaluation.md)
- [Development guidelines](CONTRIBUTING.md)
- [Coding agent instructions](AGENTS.md)
- [Security policy](SECURITY.md)

## License and upstream

FrontierEase product contributions are distributed under [Apache-2.0](LICENSE). The vendored Rutherford source retains its [MIT license](third-party/rutherford/LICENSE) and upstream attribution. See [NOTICE](NOTICE) and the [source provenance and licensing record](docs/source-provenance.md).
