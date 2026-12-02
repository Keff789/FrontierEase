# Roadmap

Proposed product milestones; no delivery promises. Track actionable tasks in issues. A milestone is complete only after its acceptance gate is verified.

| Milestone | Outcome | Acceptance gate |
| --- | --- | --- |
| v0.1 | Native foundation | Verified upstream/license and clean integration, reproducible installation, stdio MCP, deterministic CI and real Codex smoke test |
| v0.2 | Universal backends and dogfooding | Real self-hosted model consultation, verified OpenCode coding task where supported, explicit capability matrix, provider TLS policy, baseline telemetry and feedback |
| v0.3 | Agent lifecycle and integrations | Verified additional CLI integrations (Claude/Grok Build where available), cancellation, persistent task metadata, bounded concurrency and isolated workspaces |
| v0.4 | Evaluation and observability | Local diagnostic reports, feedback coverage, independent verifiers, reproducible comparisons against standalone agents and upstream, measured overhead and resource efficiency |
| v0.5 | Management console | Validated provider configuration, health, task/trace/benchmark views, authenticated API and controlled approvals |
| v0.6 | Remote access | Authenticated MCP, policy enforcement, verified Grok Bot/mobile workflow where supported |
| v0.7 | Evaluation-driven routing | Reproducible evidence for model/task matching, policy-aware routing and explicit fallback |
| v1.0 | Stable product | Supported interfaces, release checks, install/upgrade docs and security review |

## Near-term priorities

1. Preserve and consolidate the existing implementation with the canonical repository; verify clean public history, upstream attribution and CI.
2. Validate real self-hosted inference using small, authorized, non-sensitive fixtures. Establish direct API and actual agent-runtime compatibility separately.
3. Delegate suitable development tasks through InferSplice and independently verify results. Record technical failures, recovered errors, rework and caller feedback.
4. Implement the smallest useful local diagnostic report and regression-test recurring defects. Expand evaluation before introducing adaptive routing.

Observability starts in v0.2 rather than waiting for the management console. Evaluation, security and CI are continuous work. Do not implement future milestones before the core works. See [architecture](architecture.md), [observability](observability.md) and [evaluation](evaluation.md).
