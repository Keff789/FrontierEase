# Security policy

InferSplice is pre-alpha and not recommended for production. No stable releases are currently supported.

Report suspected vulnerabilities privately through GitHub private vulnerability reporting if enabled, or contact the maintainer privately through GitHub. Do not post secrets, exploit details or confidential logs in public issues.

## Design requirements

Default to read-only workspaces, explicit write permission and an allowlist of canonical paths. Reject path traversal and symlink escapes. Execute as an unprivileged user; never use shell interpolation for untrusted input or bypass agent sandboxes. Limit execution time, process trees, concurrent tasks and delegation depth. Git worktrees isolate changes, not security boundaries.

Use official CLI authentication and secret references; never extract tokens or propagate the entire host environment. Local-only tasks must not fall back to external providers. Cloud data transfer requires explicit policy. No prompt or source logging by default. Keep results and private benchmark output outside the public repository.

MVP is local stdio only. Remote access requires authentication, authorization, workspace policies and explicit approval. Do not expose private inference servers or credentials to public CI.

## Provider transport and data handling

Self-hosted describes operation, not network locality or trust. Distinguish loopback, private-network and hosted endpoints; apply explicit routing and workspace data policies to all. Verify TLS by default. Support a provider-scoped custom CA/PEM trust configuration and consider certificate pinning when enforceable by the actual HTTP client and agent runtime. An explicit development-only verification bypass may be offered per provider with a visible warning; never silently downgrade verification, apply a global bypass or transmit sensitive payloads over an unverified connection. First-use certificate fingerprints are not independent identity verification. If a delegated runtime cannot enforce the requested policy, fail closed and report that limitation.

Keep real endpoints, credentials, private paths and raw diagnostic artifacts outside public Git, including history, issues and CI artifacts. Telemetry and free-text feedback are potentially sensitive and untrusted: validate, bound, redact and restrict access; use local storage and configurable retention/deletion. Disable raw prompt, response, reasoning and source capture by default. No automatic external reporting or code changes from feedback.

## Future billing and routing permissions

An inference credential is not authorization for administrative billing access or autonomous model calls. Use distinct least-privilege read-only billing references where supported; never expose keys to a routing model. Routing advisers are disabled by default and may receive only authorized, minimized task information. Validate proposals outside the model against hard permissions, destination constraints and budgets. Bound recursion, concurrent reservations and adviser calls; treat unknown/stale costs or quotas conservatively. Never silently switch to a paid or external backend, or claim hard spending guarantees for opaque third-party CLIs.
