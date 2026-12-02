# Bootstrap implementation

Use the existing InferSplice repository as the canonical product repository. Start with native installation on an authorized development host; inspect the environment without exposing secrets or disturbing existing services.

1. Compare OpenClink (xenodeve/openclink), original PAL (BeehiveInnovations/pal-mcp-server), serpro69/pal-mcp-server, zombopanda/agent-crossbar and EffortlessMetrics/agent-backplane. Verify existence, architecture, license, security, tests and actual capabilities. Record upstream URL, pinned commit, tradeoffs and provenance in an ADR. Preserve upstream history and attribution; integrate into this existing repository on a dedicated branch without rewriting main. Resolve overlapping docs/config intentionally. No unapproved public import of private code.
2. Establish isolated native Python environment and lockfile, preserve upstream tooling where justified. Start stdio MCP and run original tests. Set up full [CI](ci.md) in the same milestone.
3. Implement list_models, list_agents, ask, delegate and health_check with validated config and explicit permissions. Codex CLI (official existing auth), OpenCode + configurable OpenAI-compatible endpoint first. Optional LiteLLM; no requirement for separate service. Mock backends for missing credentials/endpoints.
4. Verify true MCP discovery/invocations, timeout, cancellation, permission, path, credential and recursion handling. Use a disposable test repository for a real coding smoke test when authorized; verify actual file changes and independent tests. Investigate Grok Build/Grok Bot integration, document verified findings.
5. Implement basic task telemetry, deterministic benchmark fixtures and a small end-to-end experiment. No paid runs without approval. Use [evaluation protocol](evaluation.md).
6. Report test commands and results, blockers, available backends and next steps in PR. Update existing docs instead of creating handover dumps. No deployment, merging or publishing without approval.

The later web management console, task scheduling and intelligent routing remain roadmap items.
