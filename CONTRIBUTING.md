# Contributing

Use macOS or Linux, a system Git, uv and Python 3.12 or later. Run the following checks from the checkout.

```sh
uv sync --locked --python 3.12
uv pip check --python .venv/bin/python
.venv/bin/python -B -m unittest discover -s tests -v
uv audit --locked
```

The suite creates temporary workspaces, repositories and a synthetic Codex App Server. The dependency audit needs network access. The optional saved-session check in the README uses your local Codex installation.

Keep changes focused and add a regression test for a change to an access boundary. Preserve the ten MCP tool names, their arguments, read-only behavior and output bounds. Use generated fixtures for files, images and histories. Leave real transcripts, screenshots, credentials, tunnel profiles and machine-specific configuration outside the repository.

In a pull request, describe the behavior change, the affected tools and the checks you ran. Follow the [security policy](SECURITY.md) for vulnerability reports.
