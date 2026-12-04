# InferSplice

**Observable, measurable orchestration for heterogeneous AI models and coding agents.**

InferSplice is an early-stage open-source project for delegating software engineering tasks across local models, hosted model APIs and existing coding agents through the Model Context Protocol (MCP).

> **Project status: pre-alpha / development.** This branch provides a locally installable foundation candidate. The roadmap tracks release gates and future capabilities.

## Why InferSplice?

**Bring your own agents, subscriptions and open-weight models.** The primary use case is to offload suitable work from a premium coding agent to other authorized subscription-backed clients and self-hosted models, while preserving independent verification and measuring the complete workflow. Existing client logins should be reused through official supported interfaces; users should not need duplicate API keys for subscription-backed delegation.

Different models and agent runtimes excel at different tasks. InferSplice aims to make them interchangeable without requiring the calling agent to understand every provider, authentication method or execution environment.

- **Provider independence:** connect hosted and self-hosted inference through configurable adapters.
- **Two execution modes:** consult a model directly or delegate a complete task to an existing agent, preferably through the Agent Client Protocol (ACP), with headless CLI/SDK adapters where needed.
- **Low-friction setup:** discover installed clients and available capabilities, reuse official client-managed authentication, and offer guided configuration for custom inference endpoints.
- **Local-first control:** explicit workspace permissions, execution limits and data-routing policies.
- **Observable collaboration:** trace delegated tasks, surface recovered failures and capture independently verified outcomes alongside agent feedback.
- **Continuous improvement:** use InferSplice in its own development to identify integration friction and improve reliability through regression tests.
- **Measurable outcomes:** evaluate task success, resource consumption and orchestration overhead against reproducible baselines.

## Intended architecture

![InferSplice architecture: MCP clients, orchestration, agent and model adapters, local and hosted inference, and the feedback loop](docs/assets/infersplice-architecture.png)

*Conceptual overview of the intended architecture, including planned capabilities.*

<details>
<summary>Technical architecture diagram</summary>

```mermaid
flowchart TD
    C["MCP clients: Claude Code, Codex, Grok Build, others"] --> M["InferSplice MCP interface"]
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
.venv/bin/infersplice --help
```

Configure one MCP stdio server with the executable `.venv/bin/infersplice` from this checkout. Pass `--config` with the absolute path of a local copy of the [sample configuration](examples/infersplice.yaml). The server starts with zero configured routes when no configuration is supplied. Run it as an unprivileged user. The [Rutherford integration decision](docs/rutherford.md) describes the active compatibility paths and release gates.

## Project documentation

- [Vision and architecture](docs/architecture.md)
- [Roadmap](docs/roadmap.md)
- [Observability and feedback](docs/observability.md)
- [Evaluation methodology](docs/evaluation.md)
- [Development guidelines](CONTRIBUTING.md)
- [Coding agent instructions](AGENTS.md)
- [Security policy](SECURITY.md)

## License and upstream

InferSplice integrates the MIT-licensed [Rutherford](https://github.com/chapmanjw/rutherford-mcp-server) source for ACP. The pinned revision, file provenance and integration changes are documented in the [Rutherford integration decision](docs/rutherford.md). The [upstream MIT notice](third-party/rutherford/LICENSE) applies to Rutherford files. Product-level publication remains subject to provenance and dependency review.
