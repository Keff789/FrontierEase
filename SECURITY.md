# Security policy

InferSplice is pre-alpha and not recommended for production. No stable releases are currently supported.

Report suspected vulnerabilities privately through GitHub private vulnerability reporting if enabled, or contact the maintainer privately through GitHub. Do not post secrets, exploit details or confidential logs in public issues.

## Design requirements

Default to read-only workspaces, explicit write permission and an allowlist of canonical paths. Reject path traversal and symlink escapes. Execute as an unprivileged user; never use shell interpolation for untrusted input or bypass agent sandboxes. Limit execution time, process trees, concurrent tasks and delegation depth. Git worktrees isolate changes, not security boundaries.

Use official CLI authentication and secret references; never extract tokens or propagate the entire host environment. Local-only tasks must not fall back to external providers. Cloud data transfer requires explicit policy. No prompt or source logging by default. Keep results and private benchmark output outside the public repository.

MVP is local stdio only. Remote access requires authentication, authorization, workspace policies and explicit approval. Do not expose private inference servers or credentials to public CI.
