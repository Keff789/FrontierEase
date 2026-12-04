# Continuous integration and release gates

The workflow checks documentation and repository hygiene, then runs the product and installed-wheel checks on Linux and Python 3.11 and 3.12. The vendored Rutherford suite and dependency audit run on Python 3.12.

```sh
uv sync --locked
uv run --locked ruff check src/frontierease src/infersplice tests benchmarks scripts
uv run --locked mypy
uv run --locked python -m pytest -q -m 'not integration' --cov --cov-report=term
uv run --locked python -m pytest -q benchmarks/tests
uv run --locked python scripts/test_rutherford.py
uv run --locked pip-audit --local
```

Install Bubblewrap and enable unprivileged user namespaces for the process-isolation tests. The Rutherford runner stages the pinned fixtures in their original layout and imports the current vendored source. The upstream standalone distribution version assertion is replaced by the installed FrontierEase MCP version check.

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

## Release artifact privacy

Run the release artifact check on the wheel, source archive, exported requirements, source commit and checksum file before creating a release. Export requirements with `--no-header` so the result omits the local build command and any expanded output path. `SOURCE-COMMIT` should contain the exact revision used for the build.

```sh
python scripts/check_release_artifacts.py "$release_dir/"*.whl "$release_dir/"*.tar.gz \
  "$release_dir/requirements.lock.txt" "$release_dir/SOURCE-COMMIT" "$release_dir/SHA256SUMS"
(cd "$release_dir" && sha256sum --check SHA256SUMS)
```

A maintainer can add `--canary-file` with a private newline-separated list of environment-specific values during local review. Keep that file outside Git and the build output. The scanner reports finding categories and artifact positions without printing matched values. Download the staged release assets and repeat checksum verification before publication.
