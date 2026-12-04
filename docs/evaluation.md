# Evaluation methodology

Proposed protocol; no comparative performance claims are established. Report local smoke tests as functional evidence, not proof of an orchestration advantage.

## Questions

Measure independently: (1) verified coding quality, (2) efficiency of heterogeneous delegation, (3) reliability and overhead of the orchestration layer.

Compare standalone Claude Code and Codex, native subagents where supported, original PAL/OpenClink, FrontierEase with identical backends and settings, hybrid local Qwen/DeepSeek plus frontier agents, and local-only execution. Include direct backend execution for infrastructure overhead. Keep task revisions, models, reasoning settings and budgets fixed. Separate equal-budget comparisons from maximum-quality comparisons.

Investigate Harbor, Terminal-Bench, SWE-bench and SWE-Team-Bench; verify current versions, task validity and licenses before adoption. Start with a small deterministic in-repo suite and independent verifiers. Hidden tests must not be modifiable by agents. Repeat runs from clean states; report paired differences and uncertainty, not only means. Distinguish model, orchestration, infrastructure and benchmark failures.

## Metrics

- Task resolution rate (pass@1 under a defined run budget); absolute change in percentage points.
- Orchestration gain: success rate / baseline success rate - 1 (undefined at zero baseline).
- Frontier token reduction: 1 - frontier tokens / baseline frontier tokens (undefined at zero baseline).
- Tokens, cost, energy and wall time per resolved task: totals across all attempts divided by number resolved; include failed attempts.
- End-to-end latency and p50/p95/p99, queue time, CLI startup and MCP overhead with direct/mock baselines.
- Delegation success, timeout, cancellation, retry, fallback and security violation counts.
- Input/output/reasoning/cache tokens separately where observable; report tokenizer limitations and missing values.
- CPU/RAM, measured local energy when available; distinguish unavailable cloud energy and estimated costs.

## Operational quality metrics

Dogfooding complements controlled benchmarks; its heterogeneous tasks and changing configurations do not establish causal performance gains. Define one eligible delegation per task ID, count retries separately as attempts and report the time window, sample size, model/runtime revision and task category.

- Feedback coverage: tasks with a completed caller evaluation / eligible terminal delegation tasks.
- First-pass acceptance: tasks accepted without corrective rework / evaluated tasks. A partially accepted or rejected outcome is not first-pass acceptance.
- Rework rate: evaluated tasks requiring corrective work / evaluated tasks with known rework status.
- Technical delegation failure rate: terminal technical failures (including timeout) / terminal eligible tasks; show cancellations separately and report attempt-level failures even when recovered.
- Fallback rate: eligible tasks using an alternative backend / eligible tasks with observed routing history.
- Verified success rate: independently verified successful tasks / tasks with a completed independent verification. Also report verification coverage over eligible tasks and unresolved/unknown outcomes.
- Rework time and tokens: separately observed or explicitly estimated corrective effort. Count preparation, delegation, retries, verification and correction in workflow totals where observable.
- Net frontier-token savings: compare full workflow totals, including caller effort, against matched standalone baselines; if caller token use is inaccessible, report partial visibility rather than claiming savings.

For all ratios report numerator, denominator and missing-data coverage; zero denominators are undefined. Never equate exit code zero or a model's success claim with verified task resolution. Avoid a single opaque quality score. Compare success rate and resource metrics jointly, including Pareto trade-offs when enough data exists. See [observability](observability.md) for collection and feedback semantics.

## Telemetry and reproducibility

Record unique task IDs and parent links, timestamps, model/backend/runtime versions, config and repository revision, budget, outcome, error class and observed resource metrics. Use null for unavailable values; never infer consumption from subscription fees alone. Prevent double counting across spans. Prefer OpenTelemetry-compatible metadata and JSONL/CSV export without raw prompts or secrets. Store raw run outputs outside Git.

## CI separation

Mock-based protocol, permission, timeout and fault tests run on every PR. Real model integration and Harbor experiments are explicit opt-in, with budgets and approved data routing. Public CI must not contact private inference endpoints.

## Hybrid subscription and open-weight delegation evaluation

Compare premium-agent-only execution with explicit delegation to authorized existing subscription-backed agents, configurable open-weight agent runtimes and mixed workflows. Compare direct runtime execution against ACP/MCP-mediated execution using identical model/runtime settings where feasible. Record independent task resolution, caller preparation/review/rework, failed attempts, premium-agent token or quota consumption where officially observable, worker consumption and marginal spend, total latency and measured local energy. Distinguish fixed subscription fees from incremental costs; do not claim quota savings from token counts when the provider's quota accounting is unknown. A successful delegation is not proof of net savings. Test setup effort separately: manual configuration steps, supported-client login reuse, time to first verified task and failure recovery. These comparisons inform later routing; no automatic optimization required in the current MVP.

## Future routing and cost evaluation

Compare explicit/manual routing, deterministic rules, optional LLM-assisted routing and later adaptive routing using matched tasks, model versions, budgets and verifiers. Record quality, latency, provider usage, estimated and reconciled monetary cost, quota consumption and locally measured energy separately. Include routing-model calls, planning, retries, failures, verification and rework in total workflow cost. Compare cost per resolved task and verified success at equal budgets; report coverage and uncertainty rather than inventing prices or subscription-equivalent token rates. Do not claim that a lower token price improves end-to-end efficiency without evidence.

Record decision overhead, policy/budget violations, fallback behavior, unknown/stale pricing and quota data, and adviser recommendation acceptance. An optional adviser must demonstrate net benefit against the deterministic baseline before being recommended as a default. These experiments are deferred until the basic runtime is reliable.

## Matched streaming diagnosis

Use one synthetic workspace, one native executable, one served model, the same generation options and the same deadlines. Capture the native request body using a deterministic fixture. Identify auxiliary requests such as session titles separately from agent turns. Replay the exact agent request through the direct API, and compare it with native OpenCode and FrontierEase using the same authorized endpoint. Keep nonessential auxiliary responses deterministic when measuring a single turn.

Record the first headers, first bytes, first complete SSE event, finish reason, usage, terminal marker and end of HTTP framing as separate milestones. Record which deadline fired and how long teardown took. Verify final exit status and the expected workspace artifact independently. Keep raw request bodies, response text and private routing configuration out of the report. Record a measurement as unavailable when the endpoint or caller did not emit it.
