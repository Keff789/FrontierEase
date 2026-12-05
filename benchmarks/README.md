# InferSplice benchmark suite

Ten versioned tasks provide a small evaluation harness. The infrastructure suite
uses the actual MCP stdio server, a controlled loopback HTTP backend and a
trusted CLI fixture. It calls no real model. Coding tasks require an explicitly
configured, authorized real agent and independent verification.

```bash
uv run --locked python benchmarks/run.py --list
uv run --locked python -m unittest discover -s benchmarks/tests -v
uv run --locked python benchmarks/run.py --suite infra --repeat 3 --seed 41 \
  --output /tmp/infersplice-infra.jsonl
uv run --locked python benchmarks/analyze.py /tmp/infersplice-infra.jsonl
```

| Task | Category | Execution |
| --- | --- | --- |
| `bugfix-spans` | Merge intervals, boundaries and preserved input | Real coding agent, opt-in |
| `unit-shipping` | Unit tests detecting four independent mutants | Real coding agent, opt-in |
| `feature-chunks` | Iterator implementation | Real coding agent, opt-in |
| `refactor-billing` | Extract shared calculation while preserving behavior | Real coding agent, opt-in |
| `api-pagination` | Injected paginated API transport | Real coding agent, opt-in |
| `analysis-flow` | Repository analysis and structured report | Real coding agent, opt-in |
| `parallel-modules` | Two independently implementable modules | Real coding agent, opt-in |
| `parallel-suite` | Four independent modules (complexity L) | Real coding agent, opt-in |
| `infra-backend-failure` | Backend error/recovery, delegation and paired latency | Local deterministic fixtures |
| `infra-timeout` | API/CLI deadlines and descendant termination | Local deterministic fixtures |
| `infra-workspace` | Workspace and write permission denial | Local deterministic fixture |

The backend-failure task includes five warm direct API-adapter versus MCP pairs
per repeat. `--latency-pairs` changes this count. Timings are measured; their
signed difference is an estimate of added orchestration latency, including
service policy, telemetry and scheduling. Startup is separate. A fixture CLI
checks control flow and process cleanup, not real-product sandbox guarantees.
The parallel task permits delegation but does not require or prove it.

Each coding attempt receives a fresh temporary Git fixture with a deterministic
seed commit. Only prompt and starting files enter the agent workspace. Verifier
snapshots remain outside and run in a read-only Linux Bubblewrap sandbox without
network or credentials. Unsupported isolation fails closed. The agent itself
also needs an effective sandbox; the verifier is not a hardened adversarial judge.

Real coding runs require `--suite coding --real --config --agent --workspace-root`;
external agents additionally require `--allow-external`. Backends are never
installed or selected automatically. `--timeout` bounds each MCP request, not the
whole benchmark task; configured backend and independent-verifier deadlines also
apply. Full instructions and a safe opt-in example are in the canonical
[evaluation methodology](../docs/evaluation.md).

Results default to the user's state directory outside the repository. `--output`
selects JSONL output; `--state-directory` selects private per-run MCP state.
Each record identifies mock versus real execution, scope, hashes, versions,
repeat/seed and nullable metrics with measured/estimated/missing provenance.
Multi-call infrastructure usage remains missing unless fully observed. The
analyzer retains legacy values as unclassified, includes failed-attempt resource
usage, and refuses incomplete resource totals. Raw results are excluded from Git.

`--tasks` selects distinct IDs within one suite; `--repeat` starts independent
attempts; `--seed` reproduces their order. Failed attempts return exit code 1;
invalid arguments return 2. A failed or unsupported verifier never passes.
Prompts, candidate source and agent responses are excluded from result rows.
Infrastructure success and a single real coding proof do not establish a
comparative quality, token, cost or performance advantage.

## Complexity classes

`suite.PROPERTIES` records observable properties per task (files, independent packages, cross-file
dependencies, separately checked requirements); `suite.complexity_of(task_id)` derives XS-XL from them,
never from generated line counts. Current fixtures cover S, M and L; XL (six or more files with four or
more cross-file dependencies) is defined but has no fixture yet.
