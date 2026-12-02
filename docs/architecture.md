# Architecture and vision

Status: proposed, pre-alpha. InferSplice coordinates existing coding agents and inference systems; it is not itself a new coding agent.

## Layers

- MCP transport: stdio first; authenticated Streamable HTTP and management REST API later, sharing application services.
- Registries: model, provider, endpoint and execution runtime are distinct entities; validated capabilities, locality, credential references, resource limits and compatible runtimes.
- Orchestration: consultation vs coding delegation, explicit selection first, policy-aware routing later; timeout, cancellation, bounded concurrency and sessions.
- Adapters: OpenAI-compatible API first, optional LiteLLM, extensible native protocols; Codex and OpenCode first, then Claude Code, Grok Build, Gemini CLI and other verified runtimes.
- Execution: explicit workspace policies, safe subprocess supervision, isolated Git worktrees and stronger sandboxing as needed.
- Storage and telemetry: task/parent IDs, provenance, redacted resource measurements, optional SQLite for persistent metadata.
- Management console later: provider configuration, health, tasks, results, diffs, cancellation, approvals and benchmarks. No duplicate business logic.

Consultation sends a prompt to a model without autonomous shell/file access; delegation starts a coding runtime with authorized tools. Model API compatibility does not guarantee agentic tool-calling compatibility.

Initial tools: list_models, list_agents, ask, delegate, health_check. Later: capabilities, providers, parallel delegation, task status/result/cancel, session continuation, consensus. Retain useful upstream tools during migration. Validate public schemas and return structured errors.

Native first: ordinary user, isolated Python environment, no containers required for server. Containers may be used for reproducible benchmark environments. No public endpoint in MVP. Official subscription-backed CLI authentication is distinct from API credentials.

## Grok integration

Investigate Grok Build as MCP client, noninteractive coding backend and Grok Bot as potential remote/mobile client. Verify official documentation, actual CLI flags, auth, output, network reachability and MCP transport before claiming support. Inference hooks are experimental until validated. Grok must remain optional.

## Future web UI

Management console, not another chat app. Display actual health, task state and measured resources, not invented percentages. Use masked credential references and authorization. Consider FastAPI and TypeScript after core stability. Remote access requires authentication and explicit workspace/data policies.
