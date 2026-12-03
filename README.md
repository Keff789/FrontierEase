# FrontierEase

*Formerly InferSplice.*

**Frontier intelligence. Efficient execution.**

Observable, measurable orchestration for heterogeneous AI models and coding agents.

FrontierEase is an early-stage open-source project for delegating software engineering tasks across local models, hosted model APIs and existing coding agents through the Model Context Protocol (MCP).

> **Project status: pre-alpha / development.** The product is not yet available for installation. The architecture and capabilities below describe the intended design, not implemented or validated functionality.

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

The intended package, CLI and MCP server identifier is `frontierease`, with configuration under `~/.config/frontierease/`. These are planned identifiers, not published packages or supported commands. Installation instructions and verified integration examples will be published after the first working prototype. No package or release is currently advertised.

## Project documentation

- [Vision and architecture](docs/architecture.md)
- [Roadmap](docs/roadmap.md)
- [Observability and feedback](docs/observability.md)
- [Evaluation methodology](docs/evaluation.md)
- [Development guidelines](CONTRIBUTING.md)
- [Coding agent instructions](AGENTS.md)
- [Security policy](SECURITY.md)

## License and upstream

[Rutherford](https://github.com/chapmanjw/rutherford-mcp-server) (MIT) is the selected primary upstream for the planned MCP/ACP agent foundation. FrontierEase adds direct inference, independent verification, telemetry and resource-aware orchestration. PAL and OpenClink remain conceptual references. The migration is planned, not implemented. Upstream selection, license compatibility and attribution must be verified before importing code. No new license grant is asserted by this planning README.
