# Release notes

## v0.1.0 — initial public preview

- Six read-only workspace tools list named roots and entries, read UTF-8 files and PNG/JPEG images, and inspect Git status and staged or unstaged patches.
- Four Codex tools discover saved sessions and return bounded pages of turns, public messages and execution summaries. Recognized test reports contribute numeric totals.
- A private Secure MCP Tunnel connects ChatGPT to the local stdio server. macOS users can register the tunnel client at login through Homebrew.
- The release uses a locked Python environment and includes automated checks for filesystem containment, Git isolation, session authorization, protocol failures and resource limits.

The preview targets one trusted user on macOS or Linux. Git inspection requires a standalone SHA-1 working tree. Session history depends on local Codex API support. Stored status can be stale and credential filters are best effort. See the [usage and limits](README.md) and [security policy](SECURITY.md).
