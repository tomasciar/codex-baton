"""Codex Baton stdio entry point. The local launcher owns the workspace allowlist."""

import argparse
from contextlib import ExitStack, contextmanager
from pathlib import Path

from mcp.server import MCPServer
from mcp.server.mcpserver import Image
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from baton import git
from baton import workspace as fs

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                            idempotent_hint=True, open_world_hint=False)


def create_server(roots: dict[str, int]) -> MCPServer:
    server = MCPServer("Codex Baton")
    scratch = git.scratch_parent(roots.values())

    @contextmanager
    def access(name: str):
        if name not in roots:
            raise ToolError("Unknown workspace.")
        try:
            yield roots[name]
        except fs.Denied as exc:
            raise ToolError(str(exc)) from None
        except (OSError, UnicodeError):
            raise ToolError("Path or repository is unavailable.") from None

    @server.tool(annotations=READ_ONLY)
    def list_workspaces() -> list[str]:
        """Return the configured workspace names."""
        return sorted(roots)

    @server.tool(annotations=READ_ONLY)
    def list_directory(workspace: str, path: str = ".", after: str = "") -> fs.DirectoryPage:
        """List one directory. Pass next_after as after to read the next page."""
        with access(workspace) as root:
            return fs.list_directory(root, path, after)

    @server.tool(annotations=READ_ONLY, structured_output=False)
    def read_text(workspace: str, path: str) -> str:
        """Read one workspace-relative UTF-8 source file (up to 128 KiB)."""
        with access(workspace) as root:
            return fs.read_text(root, path)

    @server.tool(annotations=READ_ONLY)
    def read_image(workspace: str, path: str) -> Image:
        """Return a local PNG or JPEG (up to 2 MiB) as native MCP image content."""
        with access(workspace) as root:
            data, kind = fs.read_image(root, path)
            return Image(data=data, format=kind)

    @server.tool(annotations=READ_ONLY)
    def git_status(workspace: str) -> git.StatusPage:
        """List visible changed paths with two-column Git porcelain status codes."""
        with access(workspace) as root:
            return git.git_status(root, scratch)

    @server.tool(annotations=READ_ONLY, structured_output=False)
    def git_diff(workspace: str, path: str, staged: bool = False) -> str:
        """Inspect one file's unstaged patch, or its staged patch with staged=true."""
        with access(workspace) as root:
            return git.git_diff(root, path, staged, scratch)

    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path, help="Local TOML workspace allowlist")
    args = parser.parse_args()
    with ExitStack() as opened:
        try:
            roots = opened.enter_context(fs.open_roots(args.config))
        except fs.Denied as exc:
            parser.exit(2, f"Invalid configuration: {exc}\n")
        except (OSError, ValueError):
            parser.exit(2, "Cannot load configuration or open its workspace roots.\n")
        create_server(roots).run(transport="stdio")


if __name__ == "__main__":
    main()
