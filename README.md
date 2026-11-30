# Codex Baton

Codex Baton gives a private ChatGPT plugin read-only access to selected local development workspaces. OpenAI’s Secure MCP Tunnel launches the Python server over stdio. The server exposes six MCP tools and binds no network port.

## Local setup

Use macOS or Linux with a local filesystem, Python 3.12 or later, uv, and Git on the system executable path. The lockfile pins MCP SDK 2.3.0, the version used by the connection probe. From the Baton checkout, install the dependencies and run the tests.

```sh
uv sync --locked --python 3.12
uv run --locked python -m unittest discover -s tests -v
```

Create a TOML file outside the workspaces you plan to expose, for example at `~/.config/codex-baton/workspaces.toml`. Replace these sample paths with existing project directories.

```toml
[workspaces]
app = "/absolute/path/to/app"
docs = "/absolute/path/to/documentation"
```

Choose 1–64 names starting with an ASCII letter, followed by letters, digits, underscores, or hyphens. Use each directory’s physical absolute path (`pwd -P`), including on macOS where `/tmp` is a symlink. Roots pass the same component checks as file paths. Baton opens every root at startup and exits if any entry is invalid. Restart the server after editing the allowlist.

The local launch command is shown below. When launched interactively, the server waits for an MCP client on standard input. The test suite includes a client that launches this entry point and exercises all six tools.

```sh
.venv/bin/python -EsB server.py --config "$HOME/.config/codex-baton/workspaces.toml"
```

## Connect the tunnel

Use the existing tunnel client's runtime credentials and tunnel ID. Initialize a Baton profile with the local stdio sample. Substitute the absolute interpreter, script, and config paths in the command string. Keep the runtime API key in the tunnel client's configured secret reference.

```sh
tunnel-client init --sample sample_mcp_stdio_local --profile codex-baton \
  --tunnel-id "$CONTROL_PLANE_TUNNEL_ID" \
  --mcp-command '/absolute/path/to/codex-baton/.venv/bin/python -EsB /absolute/path/to/codex-baton/server.py --config /absolute/path/to/workspaces.toml'
tunnel-client doctor --profile codex-baton --explain
tunnel-client run --profile codex-baton
```

Run one client for the chosen tunnel and keep it running while using the associated private ChatGPT plugin. If you use a new tunnel, select it when configuring the plugin. [Secure MCP Tunnel guide](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)

## Tools

| Tool | Example arguments | Result |
| --- | --- | --- |
| `list_workspaces` | `{}` | Configured names, sorted alphabetically |
| `list_directory` | `{"workspace":"app","path":"src"}` | Child names and types. Omit `path` for the root. Pass `next_after` back as `after` for another page. |
| `read_text` | `{"workspace":"app","path":"src/main.py"}` | UTF-8 text |
| `read_image` | `{"workspace":"app","path":"screenshots/menu.png"}` | A native MCP image block containing the original PNG or JPEG bytes |
| `git_status` | `{"workspace":"app"}` | Changes with two-column Git status codes and a `truncated` flag |
| `git_diff` | `{"workspace":"app","path":"src/main.py","staged":true}` | A unified patch for one tracked path. The default compares the index with the working file. Set `staged` to compare HEAD with the index. |

For example, ask ChatGPT “Use Baton to inspect the status of `app`. Show the staged and unstaged patches for `src/main.py`, then open `screenshots/menu.png` and describe what you see.”

In status output, `" M"` identifies an unstaged modification, `"M "` a staged modification, and `"??"` an untracked file. Use `read_text` or `read_image` for untracked content. An empty patch means the selected comparison has no changes for that path. [Git status](https://git-scm.com/docs/git-status) · [Git diff](https://git-scm.com/docs/git-diff)

## Access boundaries

The local config grants access. MCP clients can choose a configured name and a relative path. Directory descriptors pin the roots, and each subsequent lookup opens components relative to those descriptors with symlink following disabled. Only regular, single-link files are readable. The same filename policy applies to directory results, file reads, and Git results, including staged and deleted paths.

Baton excludes hidden components except `.gitignore`, `.gitattributes`, `.editorconfig`, and `.github`. It also blocks common credential names, credential directories, key stores, and backup variants, including `credentials.json`, `id_ed25519`, `production.env`, and `*.pem`. Matching uses normalized, case-folded names. Credentials embedded in ordinary source or images can still be returned. Choose roots whose visible contents you intend to share.

Git inspection supports standalone SHA-1 working trees with a real `.git` directory at the configured root. Each request builds a private temporary snapshot from the index, HEAD, local objects, and the working files needed for the query. Git runs against that snapshot with a clean environment. It receives fixed operations and literal diff paths. Repository config, hooks, external filters, text converters, linked worktrees, and external object stores are excluded. Projects that depend on custom Git conversions can report different changes from the local CLI. Concurrent edits can also change the result between inspections.

Only one Git inspection runs at a time. Its temporary directory lives outside all configured roots and is removed when the request finishes, including on an error. Large histories can exceed the snapshot budget even when the requested diff is small.

| Resource | Limit |
| --- | --- |
| Directory listing | 100 returned entries per page, 10,000 scanned entries, 3-second scan budget |
| Text or patch | 128 KiB. Oversized content produces a tool error. |
| Image | 2 MiB encoded file size and 16 million pixels. Baton checks the file signature and dimensions before returning the bytes. |
| Git inspection | 10-second budget, 30,000 scanned entries, 128 MiB of copied object, index and working-file data, 8 MiB per tracked working file for status |
| Git output | 1 MiB per internal command, 200 visible status entries and 128 KiB of status path records |

`server.py` holds the MCP interface. `baton/workspace.py` owns root configuration, path policy, and descriptor-based reads. `baton/git.py` owns Git isolation and queries.
