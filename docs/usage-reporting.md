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

For the execution details behind an individual timeout, run `python -m frontierease.telemetry diagnostics --task-id TASK_ID`. Native CLI attempts include a bounded history of tool names, statuses and error categories. See [observability](observability.md).

## Savings

`frontierease report savings --manifest PAIRS.json [--database TELEMETRY.sqlite3]` compares measured paired arms. A claim needs both arms independently verified, the same caller/model/reasoning, and known baseline usage; otherwise the status is `no_verified_claim`. Negative savings are reported as negative. Historical estimates are excluded. `frontierease usage bench --spec SPEC.json` runs one arm (fresh copy of an equal snapshot, official non-interactive client with telemetry, independent acceptance command). Codex non-interactive runs need `mcp_servers.<name>.default_tools_approval_mode="approve"` for the benchmark server, otherwise MCP calls are denied.

First measurement (one small task, `t4_multi`, five modules): Claude Code with FrontierEase used 65 % fewer output tokens and a lower client-reported cost, but total premium tokens were about equal because cached context dominates, and wall time was about 4.4 times longer. Codex with FrontierEase used more premium tokens than the baseline. Both arms passed the independent acceptance tests. One pair per caller is not a statistical result; small packages do not pay for the delegation overhead.

## Evaluation (performance, quality, efficiency)

Evaluation extends the usage ledger; it does not add a second task ledger. Five dimensions stay separate and
are never merged into one score: premium tokens, financial cost, duration, result quality and energy/compute.
Each value carries provenance (`measured`, `estimated`, `subjective`, `unknown`); a missing value is unknown,
never zero. Aggregates are documented, deterministic and make no LLM call. Gate-failing results (mandatory
requirements or security checks) are never preferable, whatever the other dimensions say.

- **Quality observations** record the delegated worker result and, separately, the final (corrected) result:
  correctness, completeness, acceptance and hidden tests, static analysis, security, scope, regressions, `change_size` (measured `files_changed` from server-side write-job snapshots), and a
  disposition (`accepted`, `partial`, `rejected`, `not_evaluated`). A technically successful job is not a
  correct artifact, and a corrected result is never credited as first-pass.
- **Task contracts** (`frontierease usage contract`) hash an immutable specification (sha256) and list
  mandatory and optional requirements. Requirement results are checked against the original contract and
  failures are attributed (decomposition, missing requirement in delegation, worker defect, runtime/provider,
  integration, primary correction).
- **Interventions** (`frontierease usage record`) account rework by kind with tokens, time and cost, failed
  attempts included.
- **Timing** keeps client-side and server-side spans. Overlapping spans are merged by interval union, so
  concurrent work is never double counted; reports show wall clock, critical path, overlap and effective
  parallelism, plus percentiles when enough samples exist.
- **Worker profiles** are keyed by the full worker configuration (provider, endpoint, model, version, runtime,
  effort, limits, task category, complexity). Incompatible configurations are never merged; every profile
  shows sample size, coverage and variability. Profiles are data for future routing policies; no routing
  decision is made from them.

```bash
frontierease report quality [--by worker|model|runtime|task_category|complexity|project|caller|workflow|period] [--origin production|benchmark|all] [--period today|week|all] [--json|--csv]
frontierease report workers [--origin production|benchmark|all] [--period today|week|all] [--json|--csv]
frontierease report timing [--workflow ID] [--origin production|benchmark|all] [--period today|week|all] [--json]
frontierease report workflow WORKFLOW_ID [--json|--csv]
```

### Everyday reports

Everyday (production) observations (`arm=None`) and benchmark runs (`arm` set) are tracked separately and never mixed in worker comparisons. Production reports never claim savings (`claim: "none"`, `reason: "no comparable baseline"`), and missing values remain `null` with explicit coverage counts:

```bash
frontierease report quality --origin production --period today
frontierease report quality --origin production --period week --by worker --json
frontierease report workers --origin production --period all
frontierease report timing --origin production --period week
frontierease report workflow WORKFLOW_ID
```

The MCP `list_agents` tool summarizes the last 30 days of finished delegations for each configured agent ID with a known production workflow. It reports technical completions over all included tasks, acceptances over caller-reviewed tasks, median task duration, median effective output tokens per second where measured, and the number of timeouts. Partial acceptance and rejection count as reviews. The throughput calculation uses the backend round-trip time. Unavailable measurements and acceptance without reviews are `null`. These summaries are descriptive and do not drive routing.

API-equivalent cost is a price-catalog calculation, not money saved; prices come from an operator-supplied,
versioned catalog.

## Benchmark methodology

Paired benchmarks run each arm in an isolated client home that keeps the official login but loads no
FrontierEase instructions or tools, so the baseline is a genuine direct run. Arms carry a kind (direct
sequential, native parallel, delegated) and share one specification, snapshot, model, effort, environment and
hidden acceptance validator; cache differences are reported rather than hidden. Negative results are kept.
Fixtures in `benchmarks/` carry a complexity class (XS to XL) derived from observable properties (files,
independent packages, cross-file dependencies, requirements), never from generated size.

## Observed benchmark (isolated profiles, one pair)

Observation, not a conclusion: Claude Code on the `t4_multi` multi-module fixture (complexity M), one run per
arm, isolated client homes, same snapshot and hidden validator. Both arms passed the validator first pass.

| Arm | Wall clock | Requests | Output tokens | Cache read | Client-reported cost estimate |
|---|---|---|---|---|---|
| direct sequential | 62.6 s | 6 | 7,670 | 137,141 | 0.330 USD |
| FrontierEase delegated | 467.0 s | 9 | 3,912 | 240,370 | 0.315 USD |

Delegation halved premium output tokens but raised cache reads, saved about 5 % of the client-reported
estimate and was 7.5 times slower, because the worker run dominates wall clock. A single sample supports
no savings claim; variability needs repeats. Codex overhead decomposition is still open.

## Premium overhead analysis (observations)

Codex on `t4_multi`, one pair, per-request OpenTelemetry usage. Phases are assigned by request order around the
delegation (heuristic: Codex logs give no tool timestamps), so the split is indicative.

| Codex arm and phase | Requests | Uncached input | Cache read | Output (incl. reasoning) |
|---|---|---|---|---|
| direct: startup | 2 | 5,380 | 13,696 | 127 |
| direct: work | 10 | 7,800 | 230,912 | 5,042 |
| delegated: startup and discovery | 4 | 12,670 | 56,192 | 285 |
| delegated: delegation prompt and wait | 4 | 4,001 | 113,408 | 1,145 |
| delegated: result handling and verification | 14 | 5,503 | 456,192 | 4,912 |

- Cache reads dominate. Every request re-reads the whole context, so the number of coordination turns drives
  the cost; 22 instead of 12 requests produced 2.6 times the cache reads.
- After the worker finished, Codex spent 14 small turns re-reading and checking files and produced about as much
  output as the direct arm needed for the whole task. Verification, not delegation, was the main overhead.
- Discovery cost about 7,000 extra uncached tokens, largely the former `list_agents` payload, which is now about
  ten times smaller.
- Claude Code (isolated pair, `t4_multi`): 9 instead of 6 requests and 75 % more cache reads, while output halved.

Mitigations in this release: compact `list_agents`, compact job results by default, and instructions to verify
with deterministic checks instead of re-reading everything. Token counts are API usage, not subscription
consumption.

## Observed benchmark: L fixture (four independent modules, one run per arm)

Claude Code (claude-opus-5-5), isolated profiles, identical snapshot and hidden validator. All three arms passed
the validator on the first pass.

| Arm | Wall clock | Requests | Output | Cache read | Client cost estimate | Workers |
|---|---|---|---|---|---|---|
| direct sequential | 23.0 s | 4 | 2,413 | 72,461 | 0.169 USD | none |
| native parallel offered | 27.7 s | 4 | 3,001 | 72,440 | 0.185 USD | subagents not used |
| FrontierEase | 211.5 s | 6 | 2,351 | 137,277 | 0.226 USD | one DeepSeek job, 24,583 tokens, 184 s |

Negative result: for a task the premium model solves in four requests, delegation did not reduce premium output,
nearly doubled cache reads, cost about a third more and took nine times longer. The caller sent all four modules
as one package to one worker, so no parallel delegation happened; neither the native nor the FrontierEase arm
used parallelism. One sample per arm supports no general claim. Delegation pays only when the delegated work is
large relative to the coordination turns it costs.

## Observed benchmark: M fixture after the delegation-threshold change (two pairs)

Same isolated Claude Code setup and fixture as the first pair, with the revised instruction block (delegate only
packages of roughly 300+ lines) and self-hosted workers advertised first. All four runs passed the hidden
validator.

| Run | Arm | Wall (s) | Requests | Cache read | Cache write | Output | Client cost (USD) |
|---|---|---:|---:|---:|---:|---:|---:|
| r3 | direct | 57.9 | 5 | 110,492 | 18,118 | 7,213 | 0.311 |
| r3 | FrontierEase | 62.4 | 5 | 116,213 | 19,693 | 7,437 | 0.330 |
| r4 | direct | 50.6 | 5 | 114,126 | 17,893 | 6,190 | 0.290 |
| r4 | FrontierEase | 53.2 | 5 | 119,152 | 19,241 | 6,350 | 0.305 |

The caller did not delegate in either FrontierEase run, so the remaining difference (about 5% cost) is the
larger instruction block. The earlier delegated run on this fixture cost about the same as direct work and took
seven times as long. Relief therefore depends on large packages that self-hosted workers complete reliably; this
fixture is below that threshold. Two pairs, one fixture: no general claim.

### L fixture, second run after the threshold change

| Arm | Wall (s) | Requests | Cache read | Cache write | Output | Client cost (USD) | Delegations |
|---|---:|---:|---:|---:|---:|---:|---:|
| direct | 27.2 | 3 | 54,131 | 13,832 | 2,974 | 0.181 | 0 |
| native parallel | 27.2 | 4 | 75,633 | 13,816 | 2,866 | 0.183 | 0 |
| FrontierEase | 20.1 | 4 | 79,037 | 13,989 | 1,901 | 0.166 | 0 |

All arms passed. Under the revised block the caller no longer delegated this fixture (about 300 lines written in
one reply), so the earlier 211.5 s / 0.226 USD delegated run is not repeated. The three arms now differ only by
run-to-run variation. This fixture cannot show relief; that needs a package large enough to span many caller turns.

## Observed benchmark: XL fixture (seven dependent modules, tests and README)

The XL fixture asks for a double-entry bookkeeping package: seven modules that build on each other, at least 30
pytest tests and a README (about 1,400 lines in reference solutions). A hidden validator runs 14 checks, including
the candidate's own test suite. A self-hosted DeepSeek worker alone passed 14/14 (23 min); a self-hosted Qwen worker
alone passed 12/14 (13 min). Caller: Claude Code, same model and isolated profiles for every arm.

| Run | Arm | Wall (s) | Requests | Cache read | Cache write | Output | Client cost (USD) | Checks |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| r1 | direct | 244.1 | 18 | 634,251 | 45,097 | 30,713 | 1.102 | 14/14 |
| r1 | native parallel | 179.2 | 5 | 119,286 | 33,698 | 23,965 | 0.773 | 13/14 |
| r1 | FrontierEase | 222.5 | 10 | 343,423 | 47,654 | 27,998 | 1.010 | 14/14 |
| r2 | direct | 249.2 | 18 | 681,970 | 45,835 | 31,010 | 1.123 | 14/14 |
| r2 | FrontierEase | 605.7 | 12 | 428,915 | 38,365 | 19,239 | 0.778 | 14/14 |
| r3 | FrontierEase (module guidance) | 768.1 | 14 | 524,567 | 48,993 | 20,774 | 0.912 | 14/14 |
| r4 | FrontierEase (module guidance) | 2384.8 | 14 | 591,606 | 53,275 | 24,891 | 1.042 | 14/14 |
| r5 | FrontierEase (rc8) | 204.6 | 12 | 422,639 | 42,538 | 26,415 | 0.953 | 14/14 |
| r6 | FrontierEase (rc8) | 1603.3 | 12 | 437,751 | 45,768 | 21,993 | 0.894 | 14/14 |
| r7 | FrontierEase (rc9) | 568.3 | 11 | 395,610 | 42,760 | 22,536 | 0.872 | 14/14 |
| r8 | FrontierEase (rc9) | 981.1 | 11 | 395,011 | 45,899 | 18,975 | 0.826 | 14/14 |
| r3 | direct (rebuilt DeepSeek day) | 304.9 | 9 | 357,108 | 55,614 | 39,830 | 1.313 | 14/14 |
| r9 | FrontierEase (0.3.0) | 802.0 | 14 | 485,916 | 41,866 | 17,637 | 0.785 | 14/14 |
| r10 | FrontierEase (0.3.0) | 650.3 | 14 | 520,336 | 49,577 | 20,018 | 0.901 | 14/14 |
| r11 | FrontierEase (0.4.0rc1, auto) | 576.3 | 11 | – | – | 14,946 | 0.713 | 14/14 |
| r12 | FrontierEase (0.4.0rc1, auto) | 550.6 | 11 | – | – | 18,547 | 0.796 | 14/14 |

- r1 FrontierEase: the caller planned to delegate tests and README to a self-hosted worker but was refused
  (`external_denied`) and did the work itself. This led to operator approval (`external_approved`) and listed checks.
- r2 FrontierEase: the caller implemented the modules, delegated the test suite to Qwen (724 lines, 79 tests,
  server-side pytest passed) and wrote the README meanwhile. Against the mean of both direct runs: client cost -30%,
  caller output -38%, cache reads -35%; wall time 2.4x. A first submission was refused for a non-allowed pytest flag
  and cost one extra round trip.
- r3/r4 (instructions asking for whole modules per worker): the caller handed modules to DeepSeek and Qwen in
  parallel. Every DeepSeek job ended as `cli_tool_error` because the sandbox refused its shell call, although it had
  written up to 613 lines; the caller redid that work. Qwen delivered 397 and 444 lines (verify passed in r4). Cost
  stayed near direct, wall time grew to 3.1x and 9.7x. Fixed in rc8: a refused shell call is no longer fatal, refused
  edit or write calls still are.
- r5 (rc8): the caller did not delegate; cost -14% against direct, wall time on par.
- r6 (rc8): DeepSeek delivered 504 lines in 7 files in 145 s, Qwen 603 lines in 6 files in 24.7 min, both with
  server-side pytest passed and no repair. Against direct: client cost -20%, caller output -29%; wall time 6.5x,
  dominated by the slow Qwen job.
- r7/r8 (rc9: declared paths, Qwen with low reasoning effort): r7 delegated one package to Qwen (384 lines,
  462 s, verify passed); r8 ran DeepSeek (204 lines, 131 s, verify passed) and Qwen (1,026 lines in 8 files, 861 s)
  concurrently in one workspace with no queue wait. Against direct: client cost -22% and -26%, caller output -27%
  and -39%; wall time 2.3x and 4.0x.
- After the DeepSeek endpoint was rebuilt (0.3.0, same day): self-hosted workers alone on the whole fixture: Qwen
  443 s and 589 s, 13/14 both (fx module); DeepSeek 1124 s 14/14 and one run that stopped at the output limit in a
  single step without writing files. In r9/r10 the caller split the package between DeepSeek (682 and 542 lines,
  715 s and 548 s, verify passed) and Qwen (457 and 534 lines, 191 s and 505 s) running concurrently. Against the
  mean of the three direct runs (266 s, 1.18 USD): client cost -33% and -24%, wall time 3.0x and 2.4x.
- r11/r12 (0.4.0rc1: `agent: "auto"`, Qwen with two slots, DeepSeek strong): the caller submitted four and
  three packages (three marked hard in r11). Qwen ran two packages at once and took the next queued one the moment
  a slot freed; every package passed its check, no fallback was needed. Against the mean of the direct runs:
  client cost -40% and -33%, wall time 2.2x and 2.1x (r9/r10: 3.0x and 2.4x).
- r13 (0.5.0rc1, subscription agents as `reserve`): every package passed on the self-hosted workers, so the
  reserve was not used; 535 s, caller output 15.5k tokens, 0.70 USD. The caller still wrote the three base modules
  and the README itself (about 21k characters) and sent 12.5k characters of package prompts.
- Instruction variants that keep the caller from implementing anything: r14 (caller wrote only a spec file, the
  dependents went to DeepSeek as one large package): 2,300 s, 8.1k output tokens, 0.50 USD. r16 (parallel waves,
  but the spec repeated in every prompt, 14.3k characters): 2,472 s, 10.9k, 0.64 USD; DeepSeek stalled on the README
  until the 30-minute limit and the reserve agent finished it in 29 s. r17 (the 0.5.0 instructions: spec file once,
  short prompts of 5.4k characters in total, three waves of small parallel packages): 1,351 s, 9.9k output tokens,
  0.60 USD, no fallback. Against r13 the caller's output fell by 36% at 2.5x wall time. All runs 14/14.
- Delegation is not deterministic: with the same instructions the caller tried to delegate in 9 of 10 FrontierEase
  runs before 0.5.0 and in every 0.5.0 candidate run. One run per variant on one fixture, not a general claim; with
  unchanged instructions r11 and r12 already differed by 24% in caller output.
