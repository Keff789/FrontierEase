# InferSplice

**Observable, measurable orchestration for heterogeneous AI models and coding agents.**

InferSplice is an early-stage open-source project for delegating software engineering tasks across local models, hosted model APIs and existing coding agents through the Model Context Protocol (MCP).

> **Project status: pre-alpha / development.** The product is not yet available for installation. The architecture and capabilities below describe the intended design, not implemented or validated functionality.

## Why InferSplice?

Different models and agent runtimes excel at different tasks. InferSplice aims to make them interchangeable without requiring the calling agent to understand every provider, authentication method or execution environment.

- **Provider independence:** connect hosted and self-hosted inference through configurable adapters.
- **Two execution modes:** consult a model or delegate a complete coding task to an agent.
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
    A --> CLI["Coding CLIs"]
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

Installation instructions and verified integration examples will be published after the first working prototype. No package or release is currently advertised.

## Project documentation

- [Vision and architecture](docs/architecture.md)
- [Roadmap](docs/roadmap.md)
- [Observability and feedback](docs/observability.md)
- [Evaluation methodology](docs/evaluation.md)
- [Development guidelines](CONTRIBUTING.md)
- [Coding agent instructions](AGENTS.md)
- [Security policy](SECURITY.md)

## License and upstream

The implementation is intended to build on existing open-source work where appropriate. Upstream selection, license compatibility and attribution must be verified before importing code. No new license grant is asserted by this planning README.
