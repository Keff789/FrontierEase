# Usage, cost and savings reporting

A local, optional ledger (`usage.sqlite3` next to the telemetry database) records premium-caller usage and joins it with FrontierEase worker tasks at report time. Worker usage stays in the telemetry database; nothing is counted twice. Unknown values stay `null`. No prompts, source code, reasoning text, credentials or tool output are stored; only allowlisted numeric and identity fields.

## Collecting caller usage (no extra LLM calls)

`frontierease usage collect --port 4320` starts a loopback-only OTLP/JSON log receiver. Point the official clients at it:

- Claude Code: `CLAUDE_CODE_ENABLE_TELEMETRY=1 OTEL_LOGS_EXPORTER=otlp OTEL_EXPORTER_OTLP_PROTOCOL=http/json OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4320`. One `api_request` log event per model request carries tokens, request id, session id, TTFT and a client-side cost estimate. Metrics are ignored because they duplicate these events.
- Codex: `-c 'otel.exporter={otlp-http={endpoint="http://127.0.0.1:4320/v1/logs",protocol="json"}}' -c otel.log_user_prompt=false` (run `codex exec` with `</dev/null`). The `codex.sse_event` `response.completed` records carry per-request token counts, including a small prewarm request that `exec --json` does not show.
- Files: `frontierease usage ingest FILE --format claude-result|codex-exec|claude-otlp|codex-otlp` for `claude -p --output-format json` and `codex exec --json` output.

Token categories are normalized to non-overlapping parts (uncached input, cache read, cache write, output; reasoning is a subset of output). Codex input includes cached tokens and is reduced by them. Re-ingesting the same events is idempotent. Where a session has request-level events, its turn-level events are not added again. Verified: collected totals equal the native client reports exactly for Claude Code 2.1.x and Codex 0.172.0.

## Reports

`frontierease report today|week|session ID|project ID|export --format csv` with `--json`, `--ledger`, `--database`, `--prices`. Output separates measured tokens, estimated costs (client-reported, API-equivalent from the price catalog) and unknowns. Subscription spend and quota are never derived from tokens. A worker is attributed to a caller session only when exactly one caller session is active around the task; otherwise it stays unattributed.

The price catalog (`prices.default.json`, schema `catalog_version: 1`) ships empty. Add operator-supplied entries with source, effective dates and per-category prices; without a price the API-equivalent cost is unknown, never partial.

## Savings

`frontierease report savings --manifest PAIRS.json [--database TELEMETRY.sqlite3]` compares measured paired arms. A claim needs both arms independently verified, the same caller/model/reasoning, and known baseline usage; otherwise the status is `no_verified_claim`. Negative savings are reported as negative. Historical estimates are excluded. `frontierease usage bench --spec SPEC.json` runs one arm (fresh copy of an equal snapshot, official non-interactive client with telemetry, independent acceptance command). Codex non-interactive runs need `mcp_servers.<name>.default_tools_approval_mode="approve"` for the benchmark server, otherwise MCP calls are denied.

First measurement (one small task, `t4_multi`, five modules): Claude Code with FrontierEase used 65 % fewer output tokens and a lower client-reported cost, but total premium tokens were about equal because cached context dominates, and wall time was about 4.4 times longer. Codex with FrontierEase used more premium tokens than the baseline. Both arms passed the independent acceptance tests. One pair per caller is not a statistical result; small packages do not pay for the delegation overhead.
