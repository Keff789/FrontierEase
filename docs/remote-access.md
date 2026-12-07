# Remote access

Status (v0.3): local stdio is the supported transport. Remote use works today through SSH-forwarded stdio.
Native authenticated Streamable HTTP is designed below but not implemented. No release exposes an
unauthenticated network endpoint.

## SSH stdio (works with any MCP client that can start a command)

The MCP client starts FrontierEase on the remote host through SSH, so the stdio protocol and every local
guarantee (owner checks, workspace policy, telemetry) stay unchanged. Authentication is SSH's own.

```json
{"mcpServers": {"frontierease": {"type": "stdio", "command": "ssh",
  "args": ["-T", "-o", "BatchMode=yes", "worker-host", "/path/to/frontierease-launcher"]}}}
```

- Use key-based login and a pinned host key; `-T` disables the pseudo-terminal so the byte stream stays clean.
- Workspaces are paths on the remote host and must be in the remote profile's approved `workspaces`. Nothing
  synchronizes files between hosts; the caller works on remote paths explicitly.
- The remote process writes telemetry and evaluation records on the remote host, with the MCP client name as
  `caller`. Caller-side OpenTelemetry stays on the caller's host. Reports correlate the two by task ID, so the
  two stores stay separate and nothing is counted twice.
- Closing the SSH session ends the stdio connection, which cancels the connection's jobs exactly as a local
  disconnect does.

## Streamable HTTP (planned, optional)

- Opt-in command, off by default; binds to loopback unless an explicit address is configured.
- Every request needs a bearer token read from a private file (mode 0600) and compared in constant time; no
  token means no start. TLS comes from the deployment (reverse proxy, a VPN overlay such as Tailscale, or
  native TLS); none of these is required by the product.
- One `Service` per authenticated MCP session, so job ownership, continuation handles and feedback authority
  keep their per-connection semantics. The authenticated principal (not client-supplied text) becomes the
  telemetry `caller`.
- Remote workspaces stay explicit: the server's profile lists them, and requests outside them are rejected as
  locally.
- Centrally executed workers record their own telemetry where they run; remote callers keep their own usage
  ledger. Correlation uses task and workflow IDs only and never copies prompts or results.
