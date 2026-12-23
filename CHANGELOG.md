# Changelog

All notable user-visible changes will be documented here. Releases follow Semantic Versioning.

## [Unreleased]

## [0.10.0] - 2026-12-23

- After a failed acceptance check the worker that did the work now gets one turn to fix it, before `agent: "auto"` or a `fallback_agent` hands the package to somebody else and before it returns to the caller. It keeps its session, so it does not have to read everything again. `verify.repair_attempts` is `1` by default; `0` restores the old behaviour. It needs a worker that can continue its session, and a write package.
- Both turns share the time limit of the worker. Before, a repair on request got the full limit again.
- The delegation instructions for clients no longer ask the caller to send a failed check back to the worker, because that has happened by then. Run `setup_claude.py` or `setup_codex.py` with `--instructions` again to update yours.
- A repair turn that breaks off (time limit, stall, used-up allowance) no longer hides the result of the first turn: the package returns with its failed check, `verification.repair_error` names the reason, and the usage of both turns counts. If the files pass by then, the work is delivered like that of any stopped worker.
- `repair_attempts: 1` is no longer refused (`invalid_verification`) for a worker that cannot continue its session. With `agent: "auto"`, one such worker in the pool was enough to refuse the package.
- The repair turn is told that its own tests may be the problem: a test that is wrong or cannot pass in the sandbox should be rewritten, not weakened. Before, it was only told not to touch the check.
- Pytest checks say what became of the tests: `verification.tests` holds the numbers (`passed`, `failed`, `skipped`, `xfailed`), whatever the verbosity of the command, and `skip_reasons` up to five reasons with their file. Before, a check that skipped most of its tests just said `passed`.
- Skipped tests no longer prove anything: if no test passed, or all tests a package names in `tests` were skipped, the status is `inconclusive` instead of `passed`. The same goes for files that skip themselves as a whole (exit code 5), which failed the check before. `all_skipped` names tests that never ran, also a single file among others. The caller's `accept` tests have to run as well; if they pass and failed before the start, they settle it.
- `verification.tests_lost_in_repair` says how many fewer tests ran after the repair turn than before it.
- Pytest checks run with `PYTEST_ADDOPTS=--color=no -rsfE`. It changes only what pytest prints; options of the command win.
- The `review` template asks for the words of the spec that each defect violates, and for the number of defects beyond the 15 it names. `peer_review.defects_left_out` counts those the worker did not hear of. Answers of read-only packages (`explore`, `review`) are returned up to 6000 characters instead of 3000; a longer one ends with a whole line and says how much is missing.
- Fixed: a check could pass thanks to changes that were not delivered, because the worker had made them outside `paths` or had deleted a file that `paths` does not name. It is now repeated without them. If it needs them, the package returns at once as `failed`, nothing is applied, and `verification.passes_only_with` names them. To accept them, repeat the call with its `session_handle` and these files added. A new test file named in `tests` belongs to the package, even if `files` does not list it.
- Fixed: in a project where tests fail for other reasons, no package continued with a `session_handle` could pass its check, because only the first call excused those failures. The session now keeps them. What fails since its first turn still counts.
- Fixed: tests of the worker could rewrite the caller's `accept` tests while the check ran, just before those ran themselves. Wrong work could pass that way.
- Fixed: `accept_restored` named only tests that the last turn had changed, so a repair turn could hide what the first one did. It covers all turns now, and the repair turn is told that its changes to the caller's tests were undone.
- Work of a worker whose reply was cut at the output limit (`output_limit`) is checked and delivered under the same conditions as that of other stopped workers.
- Fixed: the automatic continuation of a cut reply got the full time limit again, and if it failed as well, the usage of the first part was missing from the metrics. The worker is now told that its unfinished thoughts are lost and that it should think in shorter steps.
- Fixed: work from a private copy was applied although its check had run into the time limit, for example because the code hangs, or could not run at all. It now stays in the kept copy. After a time limit the worker gets its repair turn, and `agent: "auto"` hands the package over, as after a failed check.
- Fixed: what a check had printed before it ran into its time limit was lost. `verification.output_tail` now shows how far it came, to the caller and to the worker that has to find the place. A check stopped for too much output (2 MiB, for example an endless loop that prints) counts as failed, no longer as a check that could not run.
- Fixed: with `peer_review`, a fix turn that broke off lost a package that had already passed its check. The check now decides again.
- Fixed: a stopped worker could count as finished without proof: because of tests that the check did not run (if the caller named others in `verify.args`), because it had deleted the failing test, because of a test file without tests, or because the check takes longer than the two minutes that the comparison with the old code gets.

## [0.9.0] - 2026-12-22

- New optional template variable `accept` (`feature`, `module`, `change`, `fix`): tests the caller wrote in advance. The worker sees them but cannot bend them: FrontierEase puts the originals back before every check and runs them on their own. `verification.accept` holds the result, `accept_restored` names files the worker had changed, and work that does not pass them is not applied.
- Tests that need no work are recognised: after a passing check, the tests a package names in `tests` also run on the old code. If all of them pass there as well, the status is `inconclusive` instead of `passed`; `pass_without_changes` names them. The work is still applied, but no longer counts as proven. Needs pytest and a private copy.
- Pytest checks run once before the worker starts, limited to the tests that exist and are not the package's own (at most 120 s; nothing extra when the check covers only its own tests). The worker is told what already fails. The result names such failures as `known_failures`, apart from `new_failures`. If the package names the tests it has to make pass (template variable `tests`) and works in a private copy, known failures in other tests no longer fail the check.
- Work of a worker that was stopped (`task_timeout`, `inactivity_timeout`, `worker_stalled`) is checked as well. If the acceptance check passes, would not pass without the work, and every declared file exists, the package succeeds and is applied; `verification.worker_stopped` names the reason. Before, finished work was thrown away when the deadline hit. A check that passes either way says nothing about a worker that never reported: the error stays with the status `inconclusive`.
- Stall detection compares like with like: a shell test run counts as standstill only if the same tests failed before, with no more passing tests, since the last clean run. Before, failure counts of different test selections were compared, so a worker that ran the whole suite after its own tests had passed could be stopped by mistake. Known failures do not count.
- Work that failed its check is no longer out of reach for whoever goes on with it: a call with the `session_handle` of that run, or the fallback worker, finds the files from before at the same path, on top of the workspace as it is by then. Before, both started without them, although the prompt spoke of them. Files that someone else changed in the meantime keep their version; the worker is told which ones.
- Signs of life: while a call runs, clients that ask for progress hear from the server every 20 seconds, so a long wait is not mistaken for a dead server (Claude Code gives up after 30 silent minutes).
- New profile option `job_wait_limit_seconds`: the longest one call waits, whatever the caller asks for. Below the client's own limit for a tool call, a long wait ends with `wait_timed_out` instead of an error. The tool schema names the configured default instead of always 600.
- The delegation tools list the workers by `routing` (`standard`, `strong`, `off`, `reserve`) instead of alphabetically. Only a few hints fit into the description, and the workers meant for normal packages could be missing.
- The shell of a pi worker uses the workspace's own `.venv` first, so `python -m pytest` finds the project's packages. Before, the worker had to search for that environment.
- An ACP agent that does not start says why: `error.detail.message` holds its own words, masked and at most 400 characters. `fallback_chain` names the reason of every failed attempt.
- Agents that never started (not signed in, connection failed, profile in use) no longer use up one of the two fallbacks, as already with an exhausted allowance.
- Fixed: the reason of a failed worker (`error.detail`, promised since 0.5.1) and the session of a reply cut at the output limit were lost, so the caller saw only a code and the automatic continuation never ran.
- Fixed: `invalid_paths` and other errors of one `batch` item now name the item, not only `invalid_template`.
- Fixed: job results list `deletions_not_applied`; before, the caller saw the file as deleted although it was still there.

## [0.8.1] - 2026-12-15

- The `feature` template ends with a check that every created or changed code module has a test file; missing test files are written and run before the worker finishes. In the XL benchmark (one `feature` package to a pi worker with a shell) two of four runs had missed test files before; three runs with the check all passed the acceptance check.

## [0.8.0] - 2026-12-15

- New templates `explore` (read-only codebase question answered with `path:line` references; the answer is the deliverable, returned whole up to 3000 chars, no report contract) and `spec` (a worker drafts a specification file from a short `brief` so the caller does not write it itself).
- `batch` argument on `delegate_async` and `delegate_blocking`: 1–10 vars objects for one template in a single call; every other argument applies to each package, top-level `vars` are overridden per item. All-or-nothing: every package is expanded and prechecked before any is submitted.
- Pi stall detection: `pi_stall_test_runs` (2–50, requires `pi_shell`) stops the worker after that many consecutive shell test runs that did not lower the best failure count; `pi_stall_seconds` (30–3600) stops it when the event stream stays silent that long. Both raise `worker_stalled` so the fallback chain takes over early instead of waiting for the full timeout.
- Experimental, off by default: `peer_review` argument (per call) and `AgentConfig.peer_review` (per agent, default off): after the acceptance check, a fresh read-only session of the same agent reviews the changed files against the spec once; real defects go back to the worker once. Result field `peer_review` reports `clean`, `fixed`, `fix_failed`, `skipped` or `review_failed`.
- Experimental, off by default: `pi_mask_tool_results` (4–200): a pi extension replaces the content of old tool results over 800 chars with a one-line note, in blocks of `keep` results so the prompt prefix changes rarely and the self-hosted server keeps its cache.
- Safety: agents with `pi_shell` always write in a private copy (neither the profile default nor `isolate: false` may share the real workspace); deletions from a copy are applied only for exactly declared file paths (a declared directory is not enough), others are reported as `deletions_not_applied`; pi diagnostics list the last 20 tool calls (file path for file tools, first word of the command for `bash`).

## [0.7.0] - 2026-12-15

- Prompt templates: delegations accept `template` and `vars` instead of a written prompt. Seven built-in package kinds (`module`, `feature`, `tests`, `change`, `fix`, `docs`, `review`) carry the fixed instructions; a template sets `write`, `paths` and the arguments of the `verify` command from its variables. Operators add or replace templates with `prompt_templates`.
- New worker backend `pi` (pi coding agent, pinned to 1.10.0): small system prompt, file tools only, same sandbox and endpoint relay as OpenCode. Opt-in per agent: a shell inside the sandbox (`pi_shell`, `pi_tool_paths`), session continuation (`pi_session_continuation`) and workspace context files (`pi_context_files`). The endpoint credential stays outside the sandbox.
- New template `feature` and instructions for workers that run tests themselves: the caller delegates a whole job as one package instead of splitting it into modules. In the XL benchmark (seven modules, tests, README) one `feature` package to a pi worker with a shell cut the caller's output tokens from 9.9k to about 4k and the wall time from 1351 s to 396-550 s; module templates alone cut them to 7.4k.
- File lists in template variables may be separated by commas, spaces or newlines.

## [0.6.0] - 2026-12-11

- Isolated write delegations: with `workspace_isolation: "copy"` (profile) or `isolate: true` (per delegation), a write package runs in a private copy under `.frontierease-jobs/` (`node_modules` and `.venv` linked and visible read-only to checks, `.git` left out). The worker and its `verify` check see only that copy, so concurrent packages cannot break each other's checks. After a successful run the changes are applied to files unchanged since the job started; files edited meanwhile are reported as `conflicts`, changes outside `paths` as `skipped`. Failed, unchecked-failed or conflicting work stays in the copy (`kept`), copies older than a day are removed. Default stays `shared`.

## [0.5.1] - 2026-12-11

- `workspace_group_writable` (profile option): files and directories a write delegation adds or modifies get group write, so a second user sharing the workspace through group or ACL permissions can edit worker results.
- A failed write delegation with a `verify` request still runs the check, so the caller and a fallback worker see whether the files left behind already pass.
- `cli_failed` carries a structured `detail` (failed tool names, tool error categories, exit code), never provider text.
- A result produced after a fallback names its worker in `routed_agent`, also when the first agent was chosen explicitly.
- Change listings ignore build and test outputs (`dist`, `build`, `coverage`, `.next`, `.turbo`, `playwright-report`, `test-results`) and name at most 10 changes outside a package's paths, with `outside_paths_total`.

## [0.5.0] - 2026-12-09

- Reserve tier: agents with `routing: "reserve"` (for example quota-limited subscription agents) never take a package first; a package that failed on a standard and then a strong worker escalates to a reserve agent (at most two fallbacks). A worker that reports `acp_usage_limited` hands on to the next reserve agent without counting as an attempt. Results list every failed attempt in `fallback_chain`.
- Instructions: never implement modules or write docs in the caller; write shared interfaces once to a spec file that short package prompts reference, delegate base modules first and dependents as several small parallel packages, and collect each wave with one `wait_jobs` call. In the XL benchmark this cut the caller's output tokens by about a third.

## [0.4.1] - 2026-12-09

- An ACP turn error keeps the agent's own message from the JSON-RPC error data (bounded) instead of a bare "Internal error"; an exhausted Codex subscription (`usageLimitExceeded`) is reported as `acp_usage_limited` instead of `acp_failed`.

## [0.4.0] - 2026-12-08

- Automatic routing: `agent: "auto"` queues a package to the first free worker of the operator's pool (`AgentConfig.routing`: `standard` or `strong`), so many small packages balance across workers; `difficulty: "hard"` uses only strong workers.
- Fallback: a package that fails or fails its check on a standard worker is retried once on a strong worker (or on an explicit `fallback_agent`) with the previous outcome in the prompt; refusals before a worker ran are not retried.
- A reply cut at the output limit is reported as `output_limit` (previously `opencode_invalid_session` for native sessions) and continued once in the same session.
- Worker discovery shows measured lines per minute.
- The shared scheduler adopts a changed resource capacity once no ticket uses that resource.

## [0.3.0] - 2026-12-07

- Write packages may declare `paths` (workspace-relative files or directories). Packages with disjoint paths run concurrently in one workspace; results list only in-scope changes and name others in `outside_paths`.
- A shell call refused by the OpenCode permission policy no longer fails a cleanly finished run; refused edits and writes stay fatal.
- Reject an invalid `verify` request at submission with the allowed arguments per check (`verify_rules`).
- Instructions: split large work into whole modules with their tests and hand them to self-hosted workers in parallel.
- Add `external_approved` for external agents the operator approved for workspace data; callers need no `allow_external`, `confidential` still blocks.
- Offer `verify` only when checks are configured and list their IDs as an enum; add `read_only_paths` to mount checker tools such as a pytest virtualenv.
- Instruction block and MCP instructions: plan packages before writing code, start them with `delegate_async` and work in parallel.
- OpenCode workers may use read-only search tools (grep, glob, list) and a todo list inside the workspace; shell, network and external paths stay denied.
- Failed read-only tool calls no longer fail a cleanly finished OpenCode run; failed edits, writes, patches and shell calls stay fatal unless the same tool later succeeds on the same file.
- The worker report contract asks for targeted edits and multi-part writes so single replies stay within output limits.
- The delegation instruction block prefers self-hosted workers whose hint fits, with narrowly scoped packages.
- Show the last 32 native CLI tool events in per-task diagnostics, including timeouts and cancellations, and add an opt-in private JSONL tool trace via `FRONTIEREASE_DEBUG_TRACE_DIR`.
- Add server-side acceptance checks (`AppConfig.verification_commands`, `verify` argument on `delegate`/`delegate_async`/`delegate_blocking`) with bounded `output_tail`, optional single session-continuation repair attempt (`repair_attempts: 1`), `TaskMetrics` fields (`verification_status`, `verification_command`, `verification_ms`, `repair_attempts`), and `acceptance_tests`/`worker_self_correction` records in `usage/autoeval.py`.
- Advertise enabled agents in the delegation tool schemas and show optional operator hints and recent production observations in worker discovery.
- Measure changed files and line diffs server-side for `write=true` delegations (`workspace_changes.py`), expose `changed_files`, `changed_files_truncated`, and `changed_lines` in job projections, record `files_changed`/`lines_added`/`lines_removed` in `TaskMetrics`, and emit `change_size` `QualityObservation` records in `usage/autoeval.py`.
- Add the worker report contract (`AppConfig.worker_report_contract`, `AgentConfig.worker_report_contract`): append the structured `CHANGED:`/`CHECKS:`/`OPEN:` footer to delegation prompts (subject to `MAX_PROMPT_BYTES`) and extract that self-report block into `jobs._project` `summary` (up to 480 chars) while keeping `changed_files` server-measured.
- Record every real delegation automatically in the local evaluation store (workflow, worker configuration, queue/startup/execution/inference spans, technical outcome, retries, cancellation, session continuations, caller blocking waits); `usage sync` backfills existing telemetry; opt out with `FRONTIEREASE_AUTO_EVALUATION=0`.
- Add everyday evaluation reports: `report workflow`, `--origin production|benchmark`, `--period today|week`, coverage counts and distinguishable worker profiles; production observations never claim savings.
- Compact `list_agents`: unknown capabilities and uninstalled ACP registry agents are counted instead of listed, cutting the caller-context cost of discovery (about 10x on the reference profile).
- Benchmark runner: native parallel arm for Claude Code and isolation tests for every arm kind.
- Document remote access (SSH stdio today; authenticated Streamable HTTP planned) in `docs/remote-access.md`.
- Add structured quality feedback dimensions (`requirement_completeness`, `independent_tests`, `corrective_actor`, `final_quality`) in `feedback.py` and telemetry schema v6, the atomic `review_task` MCP tool and `Service.review_task`, and review guidance in `scripts/instructions_block.py`.
- Add the evaluation foundation: separate quality, timing, intervention and requirement-fidelity records with provenance, worker performance profiles, `report quality|workers|timing`, `usage record|contract`, isolated-profile benchmark arms with arm kinds, and a complexity-classified benchmark suite with a four-module L fixture (see `docs/usage-reporting.md`).
- Add optional `first_token_timeout_seconds` on `EndpointConfig`/`ResolvedEndpoint`, incremental SSE first-token detection and `first_token` timeout diagnostics in the OpenCode relay, millisecond `options.timeout` in generated OpenCode configs, and documentation for slow self-hosted endpoint timeout profiles.
- Replace the narrow user-instruction block with a shared, provider-independent delegation-first block in `scripts/instructions_block.py`, add `scripts/setup_codex.py` for `$CODEX_HOME/AGENTS.md`, and update `scripts/setup_claude.py` and setup documentation for idempotent updates and byte-exact removal.
- Forward a model's `reasoning_effort` to OpenCode as the native model option `reasoningEffort` (the previous `--variant` route only covered low, medium and high and silently did nothing without a reasoning flag).
- Report a run whose last model step ended at the output limit as the new `output_limit` error instead of an unclear protocol or tool failure. Rejected tool attempts remain technical failures even when a final answer follows.
- Tell callers through the MCP initialize instructions that workers may have no shell.
- Record ACP token usage from the prompt response (input, output, total, reasoning, cache read) in task metrics when the agent reports it, and report an exhausted subscription allowance as the non-retryable `acp_usage_limited` error.
- Document the official Codex ACP adapter as an external subscription-backed delegated worker with an isolated ChatGPT login (`docs/rutherford.md`); disabled example added to `examples/frontierease.yaml`.
- Add the local usage ledger, price catalog, Claude Code and Codex OTLP/JSON ingestion, loopback collector, `frontierease report` CLI, paired-benchmark runner and savings comparison (see `docs/usage-reporting.md`).

## [0.2.0] - 2026-12-04

- Add opt-in native OpenCode continuation using scoped single-use handles and private per-session data. Preserve cancellation during native execution and direct model requests.
- Scan release archives, requirements, checksums and source markers for credential and machine-specific information before publication.
- Keep spare shared-resource capacity available when a different lease is quarantined. Preserve cancellation when a queued request is granted concurrently and detect failed owners on hosts that restrict process-exit notifications.
- Add opt-in shared scheduling and write-conflict protection across local MCP server processes. Keep queue deadlines separate from execution and quarantine unconfirmed worker teardown.
- Add official user-scoped Claude Code registration and persistent delegation guidance.
- Bind caller-reported feedback and issues to tasks created by the same MCP service instance while preserving operator history reads.
- Prepare a disabled self-hosted DeepSeek profile using the shared OpenAI-compatible transport. Add explicit endpoint health and discovery, direct SSE consultation, and round-trip output throughput telemetry.

## [0.1.1] - 2026-12-04

- Disconnect active inference relay and ACP egress peers before waiting for listener shutdown. This lets cancellation clean up a stalled connection without waiting for the backend.

## [0.1.0] - 2026-12-04

- Adopt the FrontierEase name and `frontierease` package, CLI, and MCP identity. Keep the InferSplice CLI, Python imports, and existing configuration and state compatible.
- License cleared FrontierEase product contributions under Apache-2.0 and preserve the vendored Rutherford MIT license.

- Establish product vision, contribution standards, security policy and evaluation design.
- Establish continuous integration requirements.
- Extend the product design with dogfooding, provider-scoped TLS policy, structured observability, agent feedback and evaluation-driven improvement. These are design requirements, not released runtime features.

- Clarify the foundation-first plan for MCP-to-ACP delegation, client-managed subscription authentication, guided discovery/setup, open-weight agent runtimes and deferred cost-aware routing; evaluate reusable ACP bridges before committing to a migration. Design only.

- Select Rutherford as the primary upstream for the future ACP foundation; retain PAL/OpenClink as conceptual references and require a clean, license-reviewed migration. Design only.

- Integrate vendored Rutherford for read-only ACP delegation and local registry discovery through the native FrontierEase MCP server.
- Port direct inference, Codex and OpenCode adapters, per-endpoint TLS policy, telemetry and feedback, monitoring, and independent verification fixtures into the candidate.
- Add locked native installation, installed-wheel MCP smoke and deterministic product and Rutherford regression gates.

- Add Rutherford-backed job submission, compact blocking waits, bounded queues, and explicit job cancellation.
- Add an opt-in development timeout profile and return upstream connection failures without waiting for native CLI retries.
- Recognize official ACP sign-in requirements and preserve agent authentication details inside the configured runtime.

- Support explicitly approved authenticated ACP profiles with dedicated cache isolation, HTTPS destination enforcement, and confirmed native session options.
- Add scoped continuation handles for ACP sessions on synchronous and asynchronous delegation.
