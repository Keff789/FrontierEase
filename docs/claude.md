# Claude Code as an MCP caller

Claude Code can call the same FrontierEase tools used by Codex. Install and sign in to the official client using its supported workflow, then select an already verified FrontierEase executable or private launcher. Keep provider credentials in the selected server profile. The setup command below registers a user-scoped stdio server with a 900-second tool timeout.

~~~sh
python3 scripts/setup_claude.py --command /absolute/path/to/frontierease \
  --arg=--config --arg /absolute/path/to/private/config.yaml --instructions
~~~

For a private launcher that already selects its configuration, omit both arguments. Use --claude to select an absolute official client executable, or --name to choose another server name. The script calls the official claude mcp add-json --scope user interface, reuses an identical registration and rejects a conflicting entry. The optional --instructions flag maintains a shared, provider-independent FrontierEase delegation block in user CLAUDE.md (delimited by `<!-- frontierease-delegation-start -->` and `<!-- frontierease-delegation-end -->`), replacing any prior marked block in place while preserving unrelated text byte-for-byte. CLAUDE_CONFIG_DIR, when set, selects the client profile for this operation. For Codex user instructions (`$CODEX_HOME/AGENTS.md` or `~/.codex/AGENTS.md`), use `scripts/setup_codex.py --instructions` (without MCP registration). Prompt instructions guide model behavior toward delegation-first coordination but do not deterministically enforce delegation; normal editing tools remain available. No model request or login occurs during setup.

Verify the registered executable with claude mcp get frontierease, then start Claude and ask it to call frontierease.health_check once. The health check uses local server configuration. Requests to Claude use its selected model and official authentication. User-scoped MCP registration is documented in the [Claude Code MCP guide](https://code.claude.com/docs/en/mcp).

For blocking delegation in an interactive Claude session, start the client with this environment setting.

~~~sh
CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS=0 claude
~~~

The per-server tool timeout covers the call. MCP_TIMEOUT controls startup separately. If setting the caller-wide tool and idle limits, use MCP_TOOL_TIMEOUT=900000 and CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT=900000 in the launching environment or merge the values into the caller's settings.json.env map. MCP server environment fields configure the child process. Avoid replacing a user settings file to add these values.

With automatic backgrounding disabled, a foreground MCP call waits until completion or its caller deadline. A 600-second worker task can also wait in a resource queue, so choose a longer caller wait when needed or submit once with delegate_async and collect with wait_jobs. A caller-wait timeout leaves a healthy asynchronous job running. FrontierEase reports progress every 20 seconds, so the idle limit does not end a long wait, but the per-server timeout does: with the 900 seconds of the setup command, set `job_wait_limit_seconds: 840` in the server profile. A longer wait then returns `wait_timed_out` instead of an error. The [official environment reference](https://code.claude.com/docs/en/env-vars) describes current timeout and backgrounding behavior.

Use delegate_blocking for one coherent package. Submit non-overlapping scopes independently with delegate_async, then use one blocking wait_jobs call. Return compact results, keep larger artifacts in the approved workspace and run independent verification. Configure model reasoning in the server profile. Restrict any unencrypted inference route to synthetic or explicitly non-sensitive inputs. Caller and worker usage may have different measurement scopes, and unknown subscription consumption stays unknown.

To remove the registration and its marked instructions, run the same setup script against the selected client profile (or `python3 scripts/setup_codex.py --remove` for Codex user instructions). Removal deletes only the marked block and restores surrounding text byte-for-byte.

~~~sh
python3 scripts/setup_claude.py --remove
~~~

This was checked with Claude Code 2.1.334 using a temporary profile, a synthetic provider and the actual installed MCP server. In a deterministic 600-second experiment, the official client made one MCP tool call and two synthetic model requests, one before and one after the wait. No model request or tool polling occurred during the wait. Live validation used separate synthetic workspaces and the official cached authentication. The Antigravity result completed and passed an independent file check. The OpenCode/Qwen result passed the file check but reported a task timeout after the final streaming response did not complete. Official documentation supports user instructions at ~/.claude/CLAUDE.md. [Claude Code memory guide](https://code.claude.com/docs/en/memory)

## Delegation features since 0.7

### Template: explore

A read-only template that answers a question about the workspace with `path:line` references. The answer is returned whole, without a report contract. Beyond 6000 characters it is cut after a line, and the last line says how much is missing; `job_result` with `verbose: true` returns all of it. The same goes for `review`.

~~~json
{
  "agent": "auto",
  "workspace": "/srv/project",
  "template": "explore",
  "vars": {"question": "Where is the retry logic for the scheduler?"}
}
~~~

### Template: spec

A write template where the worker drafts a specification file from a short brief, so the caller does not write it.

~~~json
{
  "agent": "auto",
  "workspace": "/srv/project",
  "template": "spec",
  "vars": {"brief": "Rate limiter with sliding window", "file": "docs/rate-limit-spec.md"}
}
~~~

### Batch argument

`delegate_async` and `delegate_blocking` accept a `batch` array of 1–10 vars objects for one template, starting one package per item in a single call. Each package inherits top-level `vars`, overridden by its own item.

~~~json
{
  "agent": "auto",
  "workspace": "/srv/project",
  "template": "module",
  "vars": {"spec": "docs/spec.md"},
  "batch": [
    {"module": "src/auth.py", "tests": "tests/test_auth.py"},
    {"module": "src/cache.py", "tests": "tests/test_cache.py"}
  ]
}
~~~

### Pi stall detection

`AgentConfig` fields `pi_stall_test_runs` (2–50, requires `pi_shell`) and `pi_stall_seconds` (30–3600) stop a stalled worker early with error code `worker_stalled`, letting the fallback chain take over instead of waiting for the full timeout. A shell test run counts towards `pi_stall_test_runs` only if it shows nothing new: the same tests failed before, with no more passing tests, since the last clean run. Work that passes the acceptance check is delivered even though the worker was stopped.

~~~yaml
agents:
  pi-main:
    backend: pi
    executable: /usr/bin/node
    pi_package: /opt/pi
    pi_shell: true
    pi_stall_test_runs: 4
    pi_stall_seconds: 120
~~~

### Peer review (experimental)

Off by default. In the XL benchmark it found and fixed defects but doubled the wall time and did not catch missing test files, because it reviews only changed files.

The `peer_review` argument on a delegation (or `AgentConfig.peer_review: true` for all write packages) adds a read-only review session after the acceptance check. The result contains a `peer_review` field: `clean`, `fixed`, `fix_failed`, `skipped`, or `review_failed`. `defects` counts the findings the worker was asked to fix, `defects_left_out` those beyond the 15 it can be sent. `fix_failed` means that the fix turn broke off or that the check does not pass after it; `verification` holds the last result.

~~~json
{
  "agent": "auto",
  "workspace": "/srv/project",
  "template": "module",
  "vars": {"module": "src/handlers.py", "tests": "tests/test_handlers.py", "spec": "docs/spec.md"},
  "peer_review": true
}
~~~

### Pi mask tool results (experimental)

Off by default. A single XL run showed no measurable token saving yet.

`AgentConfig.pi_mask_tool_results` (4–200) enables a pi extension that replaces old tool output over 800 characters with a one-line note, block-wise, to keep the cached prompt prefix stable.

~~~yaml
agents:
  pi-main:
    backend: pi
    executable: /usr/bin/node
    pi_package: /opt/pi
    pi_mask_tool_results: 8
~~~

### Safety: private copy with pi_shell

Agents with `pi_shell: true` always write in a private copy regardless of `isolate` or `workspace_isolation`. Deletions from the copy are applied only for exactly declared file paths; undeclared deletions are reported as `deletions_not_applied`. The acceptance check has to pass without the changes that are not applied; if it needs them, `verification.passes_only_with` names them, and repeating the call with its `session_handle` and these files added accepts them. Pi diagnostics (on failure) list the last 20 tool calls as file paths or first bash words.
