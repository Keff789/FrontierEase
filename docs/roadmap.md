# Roadmap

Proposed product milestones; no delivery promises. Track actionable tasks in issues. A milestone is complete only after its acceptance gate is verified.

## Current priority: a reliable foundation

Complete v0.1 and the minimum v0.2 integration before expanding scope. Preserve the existing working prototype, resolve upstream licensing and public-history review, consolidate the implementation, verify hosted CI and establish reproducible native installation. Prioritize reliable explicit delegation, real backend compatibility, timeout/cancellation handling and minimal diagnostics over new orchestration features.

The primary product use case is to reduce premium-agent workload by delegating suitable work to existing lower-cost subscriptions and open-weight models via official interfaces. Rutherford is the selected primary upstream for future agent connectivity, using ACP and its official SDK. PAL and OpenClink remain conceptual references, not sources of license-uncertain code. Preserve direct inference as a separate path. Finish and review the current stabilization iteration before implementing the migration or choosing its exact integration approach; do not interrupt it.

Usage accounting, provider quotas, pricing, automated routing and the optional routing LLM are future design requirements, not additional acceptance gates for the current prototype. Capture already available metadata through stable extension points, but do not implement a billing service, autonomous planner, web UI or large provider catalog now.

| Milestone | Outcome | Acceptance gate |
| --- | --- | --- |
| v0.1 | Native foundation | Verified upstream/license and clean integration, reproducible installation, stdio MCP, deterministic CI and real Codex smoke test |
| v0.2 | Universal agent and model connectivity | Verify real self-hosted consultation and coding delegation; evaluate ACP reuse and upstream independence; generic ACP integration with Antigravity as the first new candidate, basic discovery/setup with official client-managed login, verified OpenCode or another local-model runtime, capability matrix, TLS policy, baseline telemetry and feedback |
| v0.3 | Agent lifecycle and integrations | Verified additional ACP/CLI/API integrations, guided setup refinement, cancellation, persistent task metadata, bounded concurrency and isolated workspaces; optional usage/billing adapter and versioned price catalog after the core is stable |
| v0.4 | Evaluation and observability | Local diagnostics, feedback coverage, independent verifiers, baseline comparisons, request/task usage, cost and quota visibility where available, measured overhead and resource efficiency |
| v0.5 | Management console | Validated provider configuration, health, task/trace/benchmark views, usage and budget views, authenticated API and controlled approvals |
| v0.6 | Remote access and deterministic routing | Authenticated MCP, verified Grok Bot/mobile workflow where supported; opt-in capability-, policy-, budget- and quota-aware routing with explainable decisions |
| v0.7 | AI-assisted routing | Optional explicitly authorized routing model, bounded calls and spend, schema-validated proposals, deterministic enforcement and comparison against rules/manual baseline |
| v0.8 | Adaptive orchestration | Evidence-driven task/model matching, optional task decomposition and bounded parallel delegation; measured improvement including router overhead and rework |
| v1.0 | Stable product | Supported interfaces, release checks, install/upgrade docs and security review |

## Near-term priorities

1. Preserve and consolidate the existing implementation with the canonical repository; verify clean public history, upstream attribution and CI.
2. Validate real self-hosted inference using small, authorized, non-sensitive fixtures. Establish direct API and actual agent-runtime compatibility separately; confirm generic adapter contracts with heterogeneous mock backends.
3. Delegate suitable development tasks through FrontierEase and independently verify results. Record technical failures, recovered errors, rework and caller feedback.
4. Implement the smallest useful local diagnostic report and regression-test recurring defects. Capture available usage metadata without requiring provider billing APIs.
5. Review the current local iteration before further implementation. Prepare a clean Rutherford-based foundation, comparing dependency integration, selective module reuse and a fork. Verify licensing and provenance, protect private history, preserve independently developed functionality and require regression/security checks before replacement or publication. ACP Gateway and MCP-ACP Bridge remain secondary references.
6. Prioritize a small, verified mixed workflow: premium caller delegates one task to an officially authenticated subscription-backed agent (Antigravity candidate) and one to a configured open-weight coding agent; independently verify both. Provide discovery and guided setup without duplicate credentials. Expand only after this path works.
7. Defer automated routing, full usage/billing integration and the management console to their later milestones.

Observability starts in v0.2 rather than waiting for the management console. Evaluation, security and CI are continuous work. Manual explicit routing must remain usable without billing information, telemetry services or a routing LLM. See [architecture](architecture.md), [observability](observability.md) and [evaluation](evaluation.md).
