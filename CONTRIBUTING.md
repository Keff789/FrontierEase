# Contributing to FrontierEase

This is a product-oriented engineering project. Optimize for reproducible behavior, reviewability and a clean public repository.

## Layout

Repository layout

```text
.github/               CI and issue/PR templates
docs/                  Canonical documentation
  adr/                 Architecture decision records
src/frontierease/       Product code
tests/                 Unit, integration and end-to-end tests
examples/              Minimal working configuration examples
benchmarks/            Versioned evaluation tasks and runners
README.md              Product landing page
AGENTS.md              Coding-agent rules
CONTRIBUTING.md        Engineering standards
SECURITY.md            Security policy
CHANGELOG.md           User-visible changes
LICENSE                FrontierEase product license
NOTICE                 Upstream attribution
pyproject.toml         Packaging and tool configuration
uv.lock                Dependency lock
```

Adapt this layout to upstream through an ADR, avoiding gratuitous churn. No empty placeholder directories. Keep machine-specific state outside Git. Use English, lowercase kebab-case document names and snake_case Python modules. Only standard entry-point documents belong at the root.

## Product documentation

README: problem, value, actual capabilities, install, quickstart and documentation. No development diaries, private infrastructure details or aspirational features presented as implemented. Keep one canonical document per topic. Use ADRs for consequential decisions (context, decision, alternatives, consequences). Track tasks in GitHub Issues, milestones in the roadmap.

## Workflow

Use short-lived feat/, fix/, docs/, refactor/, chore/ branches. Open focused PRs with acceptance criteria and test evidence. Prefer squash merges for routine changes; preserve ancestry for upstream imports. No force-push on shared branches. Conventional Commits: feat:, fix:, docs:, test:, refactor:, perf:, build:, ci:, chore:. Keep main releasable once implementation exists.

## Engineering

Typed interfaces, validated configuration, explicit errors, timeouts, safe subprocess invocation, redacted telemetry, independent adapters and transport. Prefer uv, Ruff, pytest and a type checker after inspecting upstream. Pin dependencies and reviewed CI action SHAs. Tests cover permissions, cancellation, failures and successful paths. Aim initially for 80% coverage of new core logic, without treating coverage as proof of correctness. Follow [CI requirements](docs/ci.md).

## Releases

Semantic Versioning, Unreleased changelog, reviewed version tags, clean-environment install tests, compatibility and migration notes. No automated publishing before maintainer approval. No unsupported capability claims.

Use the [PR template](.github/pull_request_template.md) for review.

## Contribution rights

Submit only work you are authorized to contribute under [Apache-2.0](LICENSE). Identify reused material, its source revision and its license in the change description. Obtain authorization from any employer or other rights holder where required. Preserve existing third-party terms and notices. See the [source provenance and licensing record](docs/source-provenance.md).
