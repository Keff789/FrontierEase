# Shared scheduling for local MCP clients

By default, each FrontierEase stdio server schedules its own work. To coordinate multiple Codex or Claude Code processes for one local user, point every participating server at the same private directory on a local Linux filesystem. Keep this directory outside all approved workspaces.

```yaml
shared_scheduling:
  state_directory: /absolute/private/frontierease/scheduler
  group_limits:
    subscription-account: 1
    shared-gpu: 1
  agents:
    subscription-agent: [subscription-account]
  endpoints:
    first-model-endpoint: [shared-gpu]
    second-model-endpoint: [shared-gpu]
```

Agent and endpoint IDs use their configured `max_parallel` as shared limits. Use consistent IDs and limits in every process that reaches the same underlying resource. Distinct endpoint IDs admit work independently unless they share a group. Assign group names by agent, endpoint or provider to represent shared accounts, provider limits or hardware. Reused ACP profiles are also serialized. In shared mode, use a group for an aggregate limit spanning multiple routes. `max_parallel` at the configuration root controls the default process-local scheduler.

Admission checks all needed resource and workspace leases in one transaction. Competing requests keep their sequence. Work requiring independent resources can proceed while a different route waits. Concurrent reads can share a workspace. A write conflicts with operations on the same workspace and overlapping roots. The operating system sandbox remains responsible for containment.

Shared scheduling uses the development timeout profile by default. `job_queue_timeout_seconds` applies while waiting for admission, and the 600-second task budget starts on grant. Both are configurable. Choose a caller wait that accommodates the queue and execution together, or submit with `delegate_async` and collect using a blocking `wait_jobs`. A caller wait timeout leaves the job running. `cancel_job` cancels the submitted job and its worker cleanup retains any active lease until completion.

## Timeout profile for slow self-hosted endpoints

For a slow or multi-user self-hosted endpoint (for example, when KV-cache restoration or prompt processing causes a long pause after the initial SSE role event before the first token arrives), configure `first_token_timeout_seconds` on the endpoint so the relay waits for the first non-empty delta (`content`, `reasoning_content`, `reasoning`, or `tool_calls`) or `finish_reason` before switching to `inactivity_timeout_seconds`. `connect_timeout_seconds` remains independent so unreachable endpoints still fail fast.

The effective execution deadline is the minimum across global `timeout_seconds`, agent `timeout_seconds`, and endpoint `timeout_seconds`, so all three must be raised together. `read_timeout_seconds` (when set) and `timeout_seconds` on the endpoint must be at least `first_token_timeout_seconds`. `job_queue_timeout_seconds` (queue admission wait) and `job_wait_timeout_seconds` (caller blocking wait) are separate from the execution budget.

The configuration below shows **example values** for a slow multi-user self-hosted endpoint; these are **not** defaults:

```yaml
timeout_profile: development
timeout_seconds: 1800
job_queue_timeout_seconds: 600
job_wait_timeout_seconds: 2400

endpoints:
  self-hosted:
    provider: local
    base_url: http://127.0.0.1:8000/v1
    timeout_seconds: 1800
    connect_timeout_seconds: 10
    first_token_timeout_seconds: 600
    read_timeout_seconds: 600
    inactivity_timeout_seconds: 600

agents:
  coder:
    backend: opencode
    locality: local
    models: [local-model]
    timeout_seconds: 1800
    initialize_timeout_seconds: 60
```

## Connection ownership and recovery

Each stdio server owns one caller connection and keeps its Rutherford jobs, request deduplication, results and continuation handles in memory. Closing the connection requests cancellation and teardown. A reconnect starts a new owner and cannot resume old job IDs or continuation handles. Native authentication can be shared through a reviewed profile without sharing conversation handles. The local operator can still inspect historical task records. Shared journal feedback and issue writes require the originating service instance for updated MCP writers.

A crashed owner loses queued requests. The scheduler uses Linux process-exit notifications where available. When the kernel restricts them, it rechecks process ownership locally while callers remain in their blocking waits. Running grants move to quarantine because a process exit alone cannot establish that every descendant stopped. Independent backends and remaining capacity of partially quarantined resources can keep working. A quarantined workspace still blocks conflicting writes. The local operator can recover a quarantine after verifying that its worker and descendants have stopped. Use the same reviewed FrontierEase installation and state directory.

```python
from pathlib import Path
from frontierease.scheduler import SharedScheduler

scheduler = SharedScheduler(Path('/absolute/private/frontierease/scheduler'))
try:
    print(scheduler.diagnostics(), scheduler.quarantine_ids())
    # After confirming teardown, supply the specific quarantine ID here.
    # scheduler.clear_quarantine('<verified-id>', cleanup_confirmed=True)
finally:
    scheduler.close()
```

All participating processes must use the shared directory for its limits to apply. This is logical isolation for a single local user. A user with direct access to the operating system account and its files remains within the trusted boundary.

## Output and reasoning budgets for self-hosted workers

Reasoning tokens usually count against the completion limit of an OpenAI-compatible server, so a high default reasoning level can exhaust `max_output_tokens` before a large tool call (for example a whole-file write) is complete. OpenCode then ends the step with `finish_reason=length`; FrontierEase reports this as `output_limit`. If the worker can continue its session, it gets one more turn within the same time limit, but the cut reply is not part of the conversation: a model that spent the whole budget on thinking starts that thought again and may well be cut a second time. Set `reasoning_effort` on the model entry to a value the endpoint actually supports (verify with a direct request; unsupported parameters such as a generic `thinking` object may be ignored silently) and set `max_output_tokens` large enough for the expected file sizes and for the longest thought (reviews need the most). Use a separate agent entry for a higher-effort profile of the same endpoint; agents that share an endpoint share its `max_parallel` limit.

Each endpoint admits `max_parallel` active jobs across all local processes. Additional jobs wait in the shared queue until `job_queue_timeout_seconds` expires, which is independent of the execution deadline. Choose the queue deadline from the expected number and duration of queued jobs.
