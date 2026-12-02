# Continuous integration and release gates

CI is required from the first working implementation. The bootstrap workflow initially checks repository documentation and hygiene only; green bootstrap CI does not imply runtime correctness.

## Pull requests and main

After upstream selection, establish required jobs on each PR and push to main:

- Lint and formatting (Ruff or justified upstream equivalent).
- Static typing (Pyright or mypy).
- Deterministic unit and integration tests, including actual MCP stdio handshake, tool discovery and invocation against mock backends.
- Fault tests: cancellation, timeout, subprocess cleanup, workspace isolation, path traversal, secrets and data-routing policies.
- Observability contract tests: task correlation, missing usage, recovered failures, feedback validation, metric denominators, redaction, retention and provider-scoped TLS defaults/exceptions. Verify no raw prompts or secrets leak into logs, reports or CI artifacts.
- Test coverage report and agreed threshold for new core logic.
- Reproducible package build and clean-environment installation/smoke test.
- Dependency audit and static security checks; documented triage of findings.
- Documentation links, changelog and examples.

Select supported Python versions based on upstream constraints; test minimum and current supported versions on Linux first. Add macOS/Windows only after support is explicitly verified. Use locked dependencies, least-privilege workflow permissions, immutable reviewed action SHAs, timeouts and concurrency cancellation. Do not use pull_request_target to execute untrusted PR code. Do not pass secrets to fork PRs.

## Manual and scheduled jobs

Real provider/CLI integrations and expensive coding benchmarks are separate opt-in workflows with explicit budget, permissions and data-locality constraints. Do not connect a persistent personal server as a runner for arbitrary public PRs. If local inference testing is needed, use trusted maintainer-triggered jobs in isolated runners; no secrets or private endpoints in public logs. Schedule deterministic regression and dependency checks once implemented.

## Branch policy and releases

Once checks are working, maintainer should configure a main branch ruleset requiring PRs and stable required check names. Do not require nonexistent checks or bypass CI. Use reviewed tags, build artifacts and release notes; package publishing is a separate approved job. No publishing token or deployment configured during bootstrap.

Local check commands must match CI and be documented after upstream tooling is chosen.
