# Architecture and vision

Status: proposed, pre-alpha. InferSplice coordinates existing coding agents and inference systems; it is not itself a new coding agent. The product goal is observable and measurable heterogeneous agent orchestration: improve verified task quality and resource efficiency, rather than maximize the number of agents involved.

## Layers

- MCP transport: stdio first; authenticated Streamable HTTP and management REST API later, sharing application services.
- Registries: model, provider, endpoint and execution runtime are distinct entities; validated capabilities, locality, credential references, resource limits and compatible runtimes.
- Orchestration: consultation vs coding delegation, explicit selection first, policy-aware routing later; timeout, cancellation, bounded concurrency and sessions.
- Adapters: OpenAI-compatible API first, optional LiteLLM, extensible native protocols; Codex and OpenCode first, then Claude Code, Grok Build, Gemini CLI and other verified runtimes.
- Execution: explicit workspace policies, safe subprocess supervision, isolated Git worktrees and stronger sandboxing as needed.
- Observability and feedback: correlate MCP requests, delegated tasks and observable backend activities; distinguish technical completion, independent verification and caller acceptance. Surface recovered failures and aggregate recurring issues. See [observability](observability.md).
- Storage: local, versioned task and diagnostic metadata; prefer SQLite with structured export where appropriate, independent of transport.
- Management console later: provider configuration, health, tasks, results, diffs, cancellation, approvals and benchmarks. No duplicate business logic.

Consultation sends a prompt to a model without autonomous shell/file access; delegation starts a coding runtime with authorized tools. Model API compatibility does not guarantee agentic tool-calling compatibility.

Initial tools: list_models, list_agents, ask, delegate, health_check. Later: capabilities, providers, parallel delegation, task status/result/cancel, session continuation, consensus. Proposed feedback tools: report_feedback, report_issue, get_task_trace, get_diagnostics and get_statistics; prioritize the first two. Retain useful upstream tools during migration. Validate public schemas and return structured errors.

Native first: ordinary user, isolated Python environment, no containers required for server. Containers may be used for reproducible benchmark environments. No public endpoint in MVP. Official subscription-backed CLI authentication is distinct from API credentials.

## Real backend integration

First validate a configurable OpenAI-compatible self-hosted model (Qwen as the initial test candidate), then an actual coding delegation through OpenCode. Test discovery or explicit model selection, authentication, chat, streaming, reasoning, usage, tool-call parsing and error handling. Test tool execution and independent file/test verification separately. Do not infer agentic support from a working chat UI or simulated CLI. Keep optional capabilities and unsupported features explicit. Prefer standard adapters and use provider-specific extensions only for demonstrated protocol differences.

Allow per-provider TLS trust configuration with secure defaults and explicit development exceptions, as specified in [security](../SECURITY.md). Do not assume a self-hosted endpoint is loopback. Keep real deployment details outside the public repository.

## Development feedback loop

Use the project in its own development (dogfooding). The main agent chooses bounded subtasks, delegates through MCP, verifies artifacts, and reports acceptance or issues. InferSplice captures observed failures and recovered errors even if the caller omits feedback. Developers triage patterns, add regression tests, implement fixes on branches and compare results. The system must not automatically rewrite its own deployed code. Future routing can use measured quality, reliability, latency and resource data subject to hard privacy and permission constraints. See [evaluation](evaluation.md).

## Grok integration

Investigate Grok Build as MCP client, noninteractive coding backend and Grok Bot as potential remote/mobile client. Verify official documentation, actual CLI flags, auth, output, network reachability and MCP transport before claiming support. Inference hooks are experimental until validated. Grok must remain optional.

## Future web UI

Management console, not another chat app. Display actual health, task state and measured resources, not invented percentages. Add a diagnostics view with task traces, failure categories, feedback coverage, acceptance/rework, capability gaps and evidence for improvement; distinguish verified metrics from estimates and unknowns. Use masked credential references and authorization. Consider FastAPI and TypeScript after core stability. Remote access requires authentication and explicit workspace/data policies.
