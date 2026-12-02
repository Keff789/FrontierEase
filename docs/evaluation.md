# Evaluation methodology

Proposed protocol; no results measured yet.

## Questions

Measure independently: (1) verified coding quality, (2) efficiency of heterogeneous delegation, (3) reliability and overhead of the orchestration layer.

Compare standalone Claude Code and Codex, native subagents where supported, original PAL/OpenClink, InferSplice with identical backends and settings, hybrid local Qwen/DeepSeek plus frontier agents, and local-only execution. Include direct backend execution for infrastructure overhead. Keep task revisions, models, reasoning settings and budgets fixed. Separate equal-budget comparisons from maximum-quality comparisons.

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

## Telemetry and reproducibility

Record unique task IDs and parent links, timestamps, model/backend/runtime versions, config and repository revision, budget, outcome, error class and observed resource metrics. Use null for unavailable values; never infer consumption from subscription fees alone. Prevent double counting across spans. Prefer OpenTelemetry-compatible metadata and JSONL/CSV export without raw prompts or secrets. Store raw run outputs outside Git.

## CI separation

Mock-based protocol, permission, timeout and fault tests run on every PR. Real model integration and Harbor experiments are explicit opt-in, with budgets and approved data routing. Public CI must not contact private inference endpoints.
