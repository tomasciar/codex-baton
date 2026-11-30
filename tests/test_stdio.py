import asyncio
import base64
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

from mcp import Client, StdioServerParameters

from baton import __version__
from tests.support import JPEG, PNG, WorkspaceCase, local_git

SERVER = Path(__file__).resolve().parents[1] / "server.py"


class StdioTests(WorkspaceCase):
    def test_discovery_and_all_tools(self):
        config = self.base / "config.toml"
        other = self.base / "second"
        other.mkdir()
        config.write_text(f"[workspaces]\napp = {json.dumps(str(self.repo))}\n"
                          f"docs = {json.dumps(str(other))}\n")
        (self.repo / "main.py").write_text("first\n")
        (other / "main.py").write_text("another root")
        (self.repo / "dot.png").write_bytes(PNG)
        (self.repo / "dot.jpeg").write_bytes(JPEG)
        (self.repo / ".env").write_text("PRIVATE_TEST_MARKER")
        (self.repo / "link").symlink_to(other / "main.py")
        local_git(self.repo, "init", "-q")
        local_git(self.repo, "add", "main.py")
        (self.repo / "main.py").write_text("second\n")

        async def exercise(mode):
            process = StdioServerParameters(command=sys.executable, cwd=self.base,
                                            args=["-EsB", str(SERVER), "--config", str(config)])
            async with Client(process, mode=mode, read_timeout_seconds=15) as client:
                if mode == "legacy":
                    self.assertEqual(client.server_info.version, __version__)
                tools = (await client.list_tools()).tools
                self.assertEqual({tool.name for tool in tools},
                                 {"list_workspaces", "list_directory", "read_text",
                                  "read_image", "git_status", "git_diff", "list_codex_sessions",
                                  "list_codex_turns", "read_codex_session", "inspect_codex_execution"})
                for tool in tools:
                    self.assertTrue(tool.annotations.read_only_hint)
                    self.assertFalse(tool.annotations.open_world_hint)

                async def call(name, **params):
                    result = await client.call_tool(name, params)
                    self.assertFalse(result.is_error, result.content)
                    return result

                workspaces = await call("list_workspaces")
                self.assertEqual(workspaces.structured_content["result"], ["app", "docs"])
                listing = await call("list_directory", workspace="app")
                self.assertEqual([entry["name"] for entry in listing.structured_content["entries"]],
                                 ["dot.jpeg", "dot.png", "main.py"])
                for root, expected in [("app", "second\n"), ("docs", "another root")]:
                    result = await call("read_text", workspace=root, path="main.py")
                    self.assertEqual(result.content[0].text, expected)
                for name, mime, data in [("dot.jpeg", "image/jpeg", JPEG), ("dot.png", "image/png", PNG)]:
                    result = await call("read_image", workspace="app", path=name)
                    self.assertEqual(len(result.content), 1)
                    block = result.content[0]
                    self.assertEqual((block.type, block.mime_type), ("image", mime))
                    self.assertEqual(base64.b64decode(block.data, validate=True), data)
                status = await call("git_status", workspace="app")
                self.assertIn({"status": "AM", "path": "main.py"}, status.structured_content["entries"])
                for staged, expected in [(False, "-first\n+second"), (True, "+first")]:
                    diff = await call("git_diff", workspace="app", path="main.py", staged=staged)
                    self.assertIn(expected, diff.content[0].text)

                for name, params in [
                    ("read_text", {"workspace": str(self.repo), "path": "main.py"}),
                    ("list_directory", {"workspace": "unknown"}),
                    ("read_text", {"workspace": "app", "path": ".env"}),
                    ("read_image", {"workspace": "app", "path": "link"}),
                    ("read_text", {"workspace": "app", "path": "../second/main.py"}),
                    ("git_diff", {"workspace": "app", "path": ".env"}),
                    ("git_status", {"workspace": "docs"}),
                ]:
                    with self.subTest(tool=name, params=params):
                        denied = await client.call_tool(name, params)
                        self.assertTrue(denied.is_error)
                        self.assertNotIn("PRIVATE_TEST_MARKER", str(denied.content))
                        self.assertNotIn(str(self.base), str(denied.content))

        for mode in ("auto", "legacy"):
            with self.subTest(mode=mode):
                asyncio.run(exercise(mode))

    def test_release_version_matches_project_and_lockfile(self):
        project = tomllib.loads((SERVER.parent / "pyproject.toml").read_text())["project"]
        packages = tomllib.loads((SERVER.parent / "uv.lock").read_text())["package"]
        locked = next(p for p in packages if p["name"] == project["name"])
        self.assertEqual((__version__, locked["version"]), (project["version"], project["version"]))

    def test_fifo_config_fails_promptly_before_stdio(self):
        config = self.base / "pipe"
        os.mkfifo(config)
        result = subprocess.run([sys.executable, "-B", str(SERVER), "--config", str(config)],
                                input=b"", capture_output=True, timeout=8)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"regular file", result.stderr)

    def test_invalid_config_fails_before_stdio(self):
        config = self.base / "bad.toml"
        config.write_text("[workspaces]\nall = '/'\n")
        result = subprocess.run([sys.executable, "-B", str(SERVER), "--config", str(config)],
                                input=b"", capture_output=True, timeout=8)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"configuration", result.stderr)
