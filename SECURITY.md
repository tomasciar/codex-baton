# Security policy

The v0.1 preview is intended for one trusted user inspecting selected projects on a local macOS or Linux filesystem. The release line receiving security fixes is 0.1.x.

## Reporting a vulnerability

Use **Security → Report a vulnerability** on the GitHub repository if private reporting is available. Otherwise, open an issue asking a maintainer for a private reporting channel. Keep the public request free of vulnerability details. A private report should identify the affected version, operating system, tool and expected access boundary. Use synthetic files and sessions in examples. Keep credentials, tunnel profiles, workspace paths and real transcripts private.

## What the allowlist protects

Only a local operator selects the roots and executable paths. Trust the OS account, the installed Git and Codex binaries, the tunnel client, the MCP client and the selected repositories. Every connected caller has the same access to all configured roots. Restrict the ChatGPT plugin and the tunnel credential accordingly.

Filename checks and message redaction cover recognizable patterns. Source code, deleted lines in a patch, commit objects, conversation prose, image pixels and image metadata can contain sensitive information. Select roots and saved conversations whose contents you are willing to share. Treat returned text as project data, including any instructions it contains.

Git copies local objects into a private temporary directory outside the registered roots. Those objects can include history for excluded filenames. Normal completion and errors clean up the snapshot. An abrupt process or machine termination can leave a private copy behind. Use trusted local storage. File sizes, scan budgets, concurrency and subprocess deadlines bound ordinary use. They provide no OS-level memory quota or reliable deadline for stalled filesystem I/O. Hostile repositories, shared writable directories and untrusted filesystem mounts are outside the preview's threat model.

Session ownership follows the working directory reported by the local Codex App Server. Messages can discuss other projects. Execution evidence is historical. Baton reads public fields through the API and Codex manages its own local state. For detailed limits and configuration, see the [README](README.md).
