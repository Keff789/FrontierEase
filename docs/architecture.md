# Architecture and vision

Status: proposed, pre-alpha. FrontierEase coordinates existing coding agents and inference systems; it is not itself a new coding agent. The product goal is observable and measurable heterogeneous agent orchestration: improve verified task quality and resource efficiency, rather than maximize the number of agents involved.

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

The MCP server exposes model, agent and provider discovery, health, direct consultation, delegation and feedback. Rutherford owns the background job store used by compact synchronous and asynchronous delegation. Session continuation and richer trace queries remain future work. Public schemas validate arguments and return structured errors. See [Rutherford integration](rutherford.md) for job and timeout semantics.

Native first: ordinary user, isolated Python environment, no containers required for server. Containers may be used for reproducible benchmark environments. No public endpoint in MVP. Official subscription-backed CLI authentication is distinct from API credentials.

## Hybrid delegation and simple onboarding

The primary use case is offloading appropriate work from premium coding subscriptions to other existing authorized subscriptions and open-weight models without assuming a net saving. Users bring their own agents and endpoints; FrontierEase exposes both through one MCP tool surface.

- MCP is the caller-facing tool interface. ACP is the preferred candidate for controlling external agent sessions, not a raw inference protocol. Official headless CLI and SDK adapters remain valid alternatives.
- A subscription-backed agent manages its own login and model selection. No duplicate provider key, token extraction, private endpoint reuse or conversion of subscription access into a raw model proxy. Verify current provider terms and supported interfaces.
- A self-hosted or hosted open-weight model can be used via an existing configurable ACP/headless runtime (e.g. OpenCode, Goose or Qwen Code) when the model, endpoint and tools are compatible. Model weights alone are not a coding agent. Retain the direct inference adapter for lightweight consultation, including models without tool calling.
- Discover trusted installed executables, versions, protocols, advertised model choices and authentication state where officially available. Distinguish installed, unknown authentication, login required, reachable, verified and explicitly enabled. No paid probes or new installs without permission.
- Target a minimal setup workflow: install FrontierEase, discover/select agents, use each vendor's official login where needed, add an authorized custom model endpoint where needed, and register one MCP server with the caller. Generate configuration with review, preserve existing client settings and provide diagnostics. A declarative agent registry should minimize per-agent code and allow manual overrides. The ACP registry is an optional discovery source, not a trust or authorization boundary.

### Primary upstream and differentiation

Select [Rutherford](https://github.com/chapmanjw/rutherford-mcp-server) as the primary source for the future MCP/ACP agent transport, discovery and session lifecycle, using the [official ACP Python SDK](https://github.com/agentclientprotocol/python-sdk). The initial reference is Rutherford 3.3.0 at [57dd9d2](https://github.com/chapmanjw/rutherford-mcp-server/tree/57dd9d22f6f111cf9d8d2a0d8205ae3c2081b943), whose LICENSE is standard MIT. This is a design decision, not approval of any unreviewed code or dependency. ACP Gateway, MCP-ACP Bridge, PAL and OpenClink remain architectural references; no license-uncertain PAL/OpenClink code or ancestry may enter a public replacement branch without sufficient rights clearance.

Rutherford already documents ACP delegation, agent discovery, local-model runtimes, structured events, sessions, consensus and debate. Reuse these capabilities where technically suitable rather than rebuilding them. FrontierEase extends this foundation with direct model consultation, independent provider/model/endpoint/runtime registries, capability and execution policies, generic inference/hardware telemetry, independent verification, caller acceptance and rework metrics, and reproducible evaluation of premium-agent offloading. Later usage, quota, price and resource-aware routing and the optional routing adviser build on measured outcomes. Do not equate Rutherford's existing token/event reporting with the planned end-to-end evaluation.

Review the current local iteration before any migration. Compare a dependency boundary versus reuse of selected modules or a fork, using actual compatibility tests and maintenance costs. Verify exact source provenance, all relevant licenses and dependencies; retain MIT notices and required attribution. Start from a clean, authorized public base and port only independently developed or clearly licensed FrontierEase components, preserving the old development history privately. Audit the entire reachable public Git history, not only the final tree. Retain direct inference, existing regression tests and stronger workspace, credential and network isolation where enforceable. Rutherford's ACP permission handling and worktrees are not a complete OS security boundary; do not inherit unrestricted environment forwarding or unapproved agent launches. No migration or source import has been performed by this decision.

## Universal adapter contracts

Keep inference, agent runtime, telemetry, execution and verification as logically separate, optional extension points. The core must operate on capabilities rather than provider names; distinguish configured, advertised, verified and unknown capabilities. Validate compatibility across actual model, protocol, runtime and execution policy. The first self-hosted deployment is a test fixture, not a product-specific architecture. Prefer existing standards and libraries; do not require a separate service per adapter. Optional telemetry must not block inference.

## Future usage, pricing and quota management

A later usage/billing adapter may normalize official API usage and cost reports, subscription/CLI quota windows where exposed, prepaid balances, free-tier limits and locally measured resource usage. API credentials and subscription authentication are distinct; do not assume administrative billing access or invent quotas. Support optional read-only credential references scoped to billing, separate from inference secrets. Keep provider-specific behavior outside the core.

Preserve token categories (input, output, cached input, cache writes, reasoning where separately billed), model/version, provider/account scope, currency, rate units and effective dates. Use a versioned pricing catalog with user overrides and provenance; evaluate existing catalogs such as LiteLLM before implementing one. Separate estimated marginal costs, provider-reported charges, subscription quotas/fixed fees and self-hosted energy/resource costs. Unknown, stale and unavailable values are explicit; subscription use is not automatically free. Hard budgets require conservative reservation across concurrent work and reconciliation; if enforcement cannot be guaranteed, expose that limitation or reject execution under strict policies.

## Future routing intelligence

Explicit manual delegation remains the default. Introduce deterministic routing first, filtering by required capabilities, permissions, approved destinations, hard budgets and quotas before ranking eligible candidates by configurable quality, cost, latency, resource availability and historical verified outcomes. Unknown data must not be interpreted as zero cost or unlimited quota.

Later, optionally authorize one configured model as a routing adviser using the existing inference adapter. Having a credential configured does not grant permission to invoke it for routing. The adviser may classify tasks, recommend eligible model/runtime IDs and, in a later opt-in mode, propose a bounded dependency-aware task decomposition. Use minimal permitted task metadata, never credentials, unrestricted environment or unauthorized code. Validate structured recommendations against deterministic policies and budgets before execution; the adviser cannot grant itself access, change policies or recursively delegate. Bound calls, tokens, latency, depth and spend; provide deterministic fallback or a clear refusal. No extra model call in manual mode.

Record decision reasons, input metric freshness, eligible alternatives, actual route and adviser overhead; compare to manual and rule-based baselines before enabling adaptive routing. Optimize verified outcomes and total workflow resources including failed attempts, verification, retries and caller rework, not token price alone. Keep these features deferred until the foundation in [roadmap](roadmap.md) is stable.

## Real backend integration

First validate a configurable OpenAI-compatible self-hosted model (Qwen as the initial test candidate), then an actual coding delegation through OpenCode. Test discovery or explicit model selection, authentication, chat, streaming, reasoning, usage, tool-call parsing and error handling. Test tool execution and independent file/test verification separately. Do not infer agentic support from a working chat UI or simulated CLI. Keep optional capabilities and unsupported features explicit. Prefer standard adapters and use provider-specific extensions only for demonstrated protocol differences.

Allow per-provider TLS trust configuration with secure defaults and explicit development exceptions, as specified in [security](../SECURITY.md). Do not assume a self-hosted endpoint is loopback. Keep real deployment details outside the public repository.

## Development feedback loop

Use the project in its own development (dogfooding). The main agent chooses bounded subtasks, delegates through MCP, verifies artifacts, and reports acceptance or issues. FrontierEase captures observed failures and recovered errors even if the caller omits feedback. Developers triage patterns, add regression tests, implement fixes on branches and compare results. The system must not automatically rewrite its own deployed code. Future routing can use measured quality, reliability, latency and resource data subject to hard privacy and permission constraints. See [evaluation](evaluation.md).

## Grok integration

Investigate Grok Build as MCP client, noninteractive coding backend and Grok Bot as potential remote/mobile client. Verify official documentation, actual CLI flags, auth, output, network reachability and MCP transport before claiming support. Inference hooks are experimental until validated. Grok must remain optional.

## Future web UI

Management console, not another chat app. Display actual health, task state and measured resources, not invented percentages. Add a diagnostics view with task traces, failure categories, feedback coverage, acceptance/rework, capability gaps and evidence for improvement; distinguish verified metrics from estimates and unknowns. Future views may expose provider usage, quotas and reset windows, pricing provenance, budget reservations and routing preferences/decision explanations. Use masked credential references and authorization. Consider FastAPI and TypeScript after core stability. Remote access requires authentication and explicit workspace/data policies.

## Local multi-client operation

Each Codex or Claude Code stdio connection starts its own FrontierEase process. Rutherford jobs, continuation handles and caller authorization stay with that process. An opt-in local SQLite scheduling catalogue coordinates resource and workspace leases across participating processes without storing prompts or results. See [shared scheduling](shared-scheduling.md) for admission, cancellation and recovery semantics.
