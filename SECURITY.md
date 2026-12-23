# Security model

Use NCU with agents, local clients and applications you trust to run as your
Linux user. **An NCU desktop is not a security sandbox.** A separate user or
virtual machine can provide a stronger boundary for untrusted workloads.

## What NCU separates

Each managed desktop starts its own headless labwc compositor, Wayland socket
and private session buses. Ordinary clients on the desktop's application
socket cannot bind NCU's privileged capture and input interfaces. The native
viewer and agent need the current input lease. Taking control revokes the
agent's lease and clears held input. The agent needs a fresh observation to
reuse coordinates after control changes.

## What stays shared

- **Host permissions.** The MCP server can launch arbitrary programs as you.
  Applications can read or modify your files, use the network, and access
  other resources available to your account. Same-user processes can reach
  local services outside the desktop. Launch profiles are conveniences, not
  an allowlist. Give browsers separate [profile directories](docs/guide.md#application-launch-profiles)
  to avoid reconnecting to an existing instance.
- **Screen contents.** Takeover changes input ownership. Treat everything
  visible in the session as potentially observable by the agent, including
  other windows and notifications. Review your MCP client's data policy
  before displaying sensitive material. Clipboard transfers are explicit,
  but an application can retain text it receives.
- **Running work.** Switching control cannot undo an edit, cancel a command
  already running in a terminal, or recall an accessibility action already
  delivered. Closing a viewer or disconnecting MCP leaves sessions running.
  Save work before ending a session.
- **Web access.** Anyone who can reach the loopback listener and has the
  private viewer URL can watch all managed desktops. Keep the URL out of
  screenshots, logs and issue reports. Restart the web server to revoke it.
  Use an [SSH tunnel](docs/guide.md#read-only-web-manager) for remote viewing.

## Reporting a vulnerability

Use **Security → Report a vulnerability** on GitHub if available. If private
reporting is unavailable, ask the maintainer for a private channel without
posting sensitive details publicly. Include the affected commit, platform,
steps to reproduce in a disposable session, and the expected and observed
behavior. Remove credentials, private URLs, manifests, personal paths and
unrelated screen contents from any evidence.
