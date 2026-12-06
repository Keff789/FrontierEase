# Roadmap

Proposed product milestones; no delivery promises. Track actionable tasks in issues. A milestone is complete only after its acceptance gate is verified.

## Current priority: a reliable foundation

FrontierEase v0.1.0 established the native Linux MCP foundation with reproducible installation and a reviewed Rutherford import. The next development baseline extends the same local server to [Claude Code](claude.md), strengthens caller ownership and adds opt-in [cross-process scheduling](shared-scheduling.md).

Finish the v0.2 integration with explicit delegation, endpoint-level diagnostics and independent verification of agent results. The self-hosted DeepSeek template stays disabled until the operator supplies the actual base URL, served model and transport settings. Investigate the observed OpenCode terminal-stream stalls using comparable direct and mediated runs. Keep billing, intelligent routing and the management interface outside this iteration.

| Milestone | Outcome | Acceptance gate |
| --- | --- | --- |
| v0.1 | Native foundation | Verified upstream/license and clean integration, reproducible installation, stdio MCP, deterministic CI and real Codex smoke test |
| v0.2 | Universal agent and model connectivity | Verify real self-hosted consultation and coding delegation; evaluate ACP reuse and upstream independence; generic ACP integration with Antigravity as the first new candidate, basic discovery/setup with official client-managed login, verified OpenCode or another local-model runtime, capability matrix, TLS policy, baseline telemetry and feedback |
| v0.3 | Agent lifecycle, usage and evaluation foundation | Codex as ACP worker, delegation-first instructions, local usage ledger with Claude Code/Codex OpenTelemetry ingestion and versioned price catalog, automatic evaluation of real delegations (quality, timing, rework, coverage), structured caller review, isolated paired benchmarks; remote access via SSH stdio |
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
