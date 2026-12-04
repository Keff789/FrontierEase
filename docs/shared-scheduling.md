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
