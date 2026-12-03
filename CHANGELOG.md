# Changelog

All notable user-visible changes will be documented here. Releases follow Semantic Versioning.

## [Unreleased]

- Establish product vision, contribution standards, security policy and evaluation design.
- Establish continuous integration requirements.
- Extend the product design with dogfooding, provider-scoped TLS policy, structured observability, agent feedback and evaluation-driven improvement. These are design requirements, not released runtime features.

- Clarify the foundation-first plan for MCP-to-ACP delegation, client-managed subscription authentication, guided discovery/setup, open-weight agent runtimes and deferred cost-aware routing; evaluate reusable ACP bridges before committing to a migration. Design only.

- Select Rutherford as the primary upstream for the future ACP foundation; retain PAL/OpenClink as conceptual references and require a clean, license-reviewed migration. Design only.

- Integrate vendored Rutherford for read-only ACP delegation and local registry discovery through the native InferSplice MCP server.
- Port direct inference, Codex and OpenCode adapters, per-endpoint TLS policy, telemetry and feedback, monitoring, and independent verification fixtures into the candidate.
- Add locked native installation, installed-wheel MCP smoke and deterministic product and Rutherford regression gates.

- Add Rutherford-backed job submission, compact blocking waits, bounded queues, and explicit job cancellation.
- Add an opt-in development timeout profile and return upstream connection failures without waiting for native CLI retries.
- Recognize official ACP sign-in requirements and preserve agent authentication details inside the configured runtime.

- Support explicitly approved authenticated ACP profiles with dedicated cache isolation, HTTPS destination enforcement, and confirmed native session options.
- Add scoped continuation handles for ACP sessions on synchronous and asynchronous delegation.

No release has been published.
