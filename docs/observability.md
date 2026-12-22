# Observability and feedback

Status: product design, not a claim of implemented functionality.

FrontierEase should expose problems that would otherwise be hidden when one coding agent delegates work to another. Instrument common application boundaries rather than building separate logging systems per provider. Keep observability useful without requiring an external collector. Start with local structured events and, where persistence is needed, SQLite and JSONL/CSV export. Align with [OpenTelemetry GenAI semantic conventions](https://github.com/open-telemetry/semantic-conventions-genai) where practical; version the internal schema and do not assume all conventions are stable.

## Signals and visibility

Correlate MCP request, task, attempt and observable child operations using trace/task/parent IDs. Record tool, caller (when known), selected model/provider/runtime and versions, task category, timestamps, monotonic durations, queue time, API/CLI latency, first-token latency, generation rate, token usage categories, observed tool calls, server-measured workspace change counters (`files_changed`, `lines_added`, `lines_removed` on write delegations), server-side verification counters (`verification_status`, `verification_command`, `verification_ms`, `repair_attempts`, never `output_tail`), retries, fallback, exit status, timeout and policy denial where available. Mark each measurement as observed, estimated or unavailable; identify its source. External CLIs may not expose inner calls or caller token use. Avoid double counting parent aggregates and child usage. Do not report unobserved internals as facts. MCP stdio must remain protocol-only on stdout.

Distinguish these independent outcomes:

| Signal | Meaning |
| --- | --- |
| Technical completion | Backend invocation completed or failed, timed out or was cancelled |
| Independent verification | Tests or another reproducible verifier passed, failed or were not run |
| Caller evaluation | Accepted, partially accepted, rejected or not evaluated |

Record every attempt, including recovered failures. The absence of feedback is not acceptance.

## Optional backend telemetry and accounting (later)

Collect response usage first; optionally add read-only Prometheus or provider-specific collectors through capability-based adapters. Record metric units, scope (server, process, session, request or task), timestamp, freshness, source and correlation confidence. Do not equate prompt-cache hits with expert-cache hits or attribute shared-server power/usage to a task without reliable correlation or isolation. Handle counter resets, sampling gaps and optional endpoint failures without interrupting inference.

When usage/billing and routing are implemented, distinguish provider-observed usage, estimated cost, reconciled charges, subscription usage windows and local resource consumption. Record pricing version, account scope, remaining budget/quotas where observable, reservation/reconciliation and routing adviser overhead. No additional polling, administrative credentials or model invocations by default. Keep missing or stale data explicit and avoid collecting other users' payloads.

## Feedback interface

Proposed tools (names and schemas subject to implementation review):

| Tool | Purpose |
| --- | --- |
| report_feedback | Attach structured acceptance, rework and verification evidence to an existing task |
| review_task | Record structured initial/final quality, completeness, independent tests, corrective actor and rework in one atomic call |
| report_issue | Report a bounded, sanitized problem and possible improvement |
| get_task_trace | Retrieve authorized, redacted task/attempt history |
| get_diagnostics | Group recurring failure signatures and capability gaps |
| get_statistics | Retrieve aggregate metrics with coverage and denominators |

The MCP service binds newly created tasks to a random internal owner for that service instance. Feedback and issue writes require that owner in the journal transaction. Ownership values never come from MCP arguments and are omitted from task results and exports. A new service instance cannot report against another instance's task or claim historical ownerless tasks. The trusted local operator API retains access to historical records. The additive ownership table preserves older journal readers. Older executables retain their previous write behavior, so shared metadata isolation requires updated writers. This is logical caller isolation for one local user.

Prioritize report_feedback and report_issue plus automatic failure capture; add query tools as required. Task results should expose an ID for correlation. Validate task existence, authorized access and schema; define how duplicate submissions and corrections are handled. Distinguish reporter assertions from server-observed facts. Record test evidence as independently verified only when a trusted verifier actually ran. Do not make subjective scores mandatory. Keep simple consultations lightweight; capture missing feedback explicitly for delegated work.

Worker discovery joins local telemetry with the evaluation records in the neighboring `usage.sqlite3` and caches the result for 60 seconds per server. New delegation records include the configured agent ID. Historical records without that ID remain readable and are excluded from agent summaries. A missing or unreadable database leaves observations unavailable. Discovery reads counts, outcomes and measurements without recording prompt, file or output contents.

Example proposed feedback payload (synthetic):

```json
{
  "task_id": "example-task",
  "outcome": "partially_accepted",
  "rework_required": true,
  "verification": {"source": "caller_reported", "passed": 8, "failed": 2},
  "issue_category": "missing_edge_cases",
  "suspected_component": "model",
  "suggestion": "Include boundary conditions in the task specification."
}
```

## Error classification and diagnostics

Separate observed symptoms from suspected causes and confidence. Cover connectivity, authentication, TLS, API/streaming incompatibility, adapter parsing, tool calls, context limits, timeout/cancellation, permission denial, invalid output, failed verification, missing context, unsuitable delegation and unknown causes. Normalize signatures without secrets or raw payloads. Group by backend, model/runtime version, task category and adapter; include resolved retries and repeated failures.

A local CLI report should show task counts, technical success, evaluation and verification coverage, acceptance, rework, fallback, latency and available usage; highlight recurring issues and actionable hypotheses. Filter by time, backend, category and status. Expose the same aggregate data to the future management console. See [evaluation](evaluation.md) for metric definitions.

Run `python -m frontierease.telemetry diagnostics --task-id TASK_ID` to see the last 32 observed tool events per native CLI attempt in `observed_cli[].recent_tools`, including attempts interrupted by timeout or cancellation. Each entry contains a validated tool identifier, status and error category. A successful retry can mark an earlier read-before-write error as `recovered`. Older attempts without a tool history report `null`.

## Improvement loop

1. Delegate a bounded task using FrontierEase.
2. Independently inspect artifacts and run verifiers.
3. Record feedback and automatic traces, including corrections.
4. Triage recurring symptoms into model, adapter, runtime, orchestration, infrastructure or verifier hypotheses.
5. Reproduce a defect with a minimal test; fix it on a reviewed development branch.
6. Run regression checks and repeat the same or matched task to evaluate improvement.

Use this loop during development of FrontierEase itself. No automatic code rewriting, publication, cloud fallback or GitHub issue creation from untrusted feedback. Future routing can use accumulated evidence only within explicit policy and with uncertainty/coverage visible.

## Privacy and retention

Local-only storage by default; no external telemetry sink without explicit configuration. Do not capture raw prompts, responses, reasoning text, source code, environment variables, credentials or private endpoint details by default. Treat stderr, error strings and free-text feedback as untrusted and potentially sensitive. The words of an ACP agent that did not start reach the caller masked and bounded, but are not stored. Bound and redact fields before persistence and export; use file permissions, configurable retention and deletion. Keep raw diagnostic artifacts out of public Git and CI. See [security policy](../SECURITY.md).

For private debugging, set `FRONTIEREASE_DEBUG_TRACE_DIR` in the server environment to a local directory outside the workspace and Git. FrontierEase creates the directory with mode `0700` if its parent exists. If it already exists, it must have that mode and belong to the server user. Each delegation gets a task-ID JSONL file with mode `0600`. Native CLI tool events are flushed as they arrive. Entries include the tool, status, up to 600 characters of error text, input key names and a reported file path when available. Error text and paths can contain sensitive workspace contents. Keep these files private and remove them when no longer needed. SQLite telemetry and evaluation receive no trace contents.
