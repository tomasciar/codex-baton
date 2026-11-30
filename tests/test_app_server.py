import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp import Client, StdioServerParameters

from baton import app_server as api
from baton.workspace import Denied

SERVER = Path(__file__).resolve().parents[1] / "server.py"

# Run the fixture as a separate process to exercise real pipes, timeouts and cleanup
PEER = '''
import json, os, sys, time
from pathlib import Path
base = Path(__file__).parent
assert sys.argv[1:] == ["app-server", "--stdio"] and os.getcwd() == "/"
(base / "pid").write_text(str(os.getpid()))
for line in sys.stdin:
    frame = json.loads(line)
    method = frame["method"]
    with (base / "methods").open("a") as log:
        print(method, file=log)
    if method == "initialized":
        continue
    key = frame["id"]
    thread = {"cwd": str(base / "repo"), "id": "session1"}
    mode = (base / "mode").read_text()
    if method == "initialize":
        result = {"userAgent": "fixture"}
    elif mode == "eof":
        sys.exit()
    elif mode == "partial":
        print('{"id":', end="", flush=True)
        sys.exit()
    elif mode == "timeout":
        time.sleep(30)
    elif mode == "oversize":
        print("x" * 64000, flush=True)
        continue
    elif mode == "flood":
        for _ in range(200):
            print('{"method":"ignored"}', flush=True)
        continue
    elif mode == "malformed":
        print("[}", flush=True)
        continue
    elif mode == "mixed-notification":
        print(json.dumps({"method": "ignored", "result": {}}), flush=True)
        result = {}
    elif mode == "approval":
        print(json.dumps({"id": key, "method": "approval/request", "params": {}}), flush=True)
        continue
    elif mode == "wrong-id":
        key = key + 1
        result = {}
    elif mode == "mixed":
        print(json.dumps({"id": key, "result": {}, "error": {}}), flush=True)
        continue
    elif mode == "error":
        print(json.dumps({"id": key, "error": {"code": -32603, "message": "private-error-value"}}), flush=True)
        continue
    elif method == "thread/list":
        result = {"data": [thread], "nextCursor": None}
    elif method == "thread/read":
        result = {"thread": thread}
    elif method == "thread/turns/list":
        result = {"data": [{"id":"turn1","status":"completed"}], "nextCursor":None}
    elif method == "thread/items/list":
        result = {"data":[{"turnId":"turn1","item":{"type":"agentMessage","text":"done"}},
                          {"turnId":"turn1","item":{"type":"commandExecution","cwd":thread["cwd"],
                           "command":"pytest","status":"completed","exitCode":0,
                           "aggregatedOutput":"1 passed in 0.1s"}}], "nextCursor":None}
    else:
        raise AssertionError("unapproved method")
    print(json.dumps({"method":"safeToIgnore"}), flush=True)
    print(json.dumps({"id":key,"result":result}), flush=True)
'''


class AppServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.bin = self.base / "codex"
        self.bin.write_text(f"#!{sys.executable}\n" + PEER)
        self.bin.chmod(0o700)
        self.mode = self.base / "mode"
        self.mode.write_text("normal")
        self.app = api.AppServer(self.bin)

    async def query(self):
        async with self.app.connect() as rpc:
            return await rpc.request("thread/list", {"limit": 1})

    async def test_transport_errors_are_safe_and_peer_is_reaped(self):
        for mode in ("eof", "partial", "malformed", "approval", "wrong-id", "mixed", "mixed-notification",
                     "error", "flood"):
            self.mode.write_text(mode)
            with self.subTest(mode=mode), self.assertRaises(Denied) as error:
                await self.query()
            self.assertNotIn("private-error-value", str(error.exception))
            self.assertNotIn(str(self.base), str(error.exception))
            with self.assertRaises(ProcessLookupError):
                os.kill(int((self.base / "pid").read_text()), 0)
        self.assertNotIn("approval/request", (self.base / "methods").read_text())

    async def test_timeout_including_partial_process_cleanup(self):
        self.mode.write_text("timeout")
        with patch.object(api, "DEADLINE", 0.3), self.assertRaisesRegex(Denied, "timed out"):
            await asyncio.wait_for(self.query(), timeout=3)
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.base / "pid").read_text()), 0)

    async def test_frame_and_total_byte_limits(self):
        self.mode.write_text("oversize")
        with patch.object(api, "FRAME_BYTES", 1024), self.assertRaisesRegex(Denied, "size limit"):
            await self.query()
        self.mode.write_text("normal")
        with patch.object(api, "TOTAL_BYTES", 100), self.assertRaisesRegex(Denied, "size limit"):
            await self.query()

    async def test_control_methods_never_reach_peer(self):
        async with self.app.connect() as rpc:
            for method in ("thread/resume", "turn/start", "turn/steer", "command/exec", "thread/archive"):
                with self.assertRaisesRegex(Denied, "Unsupported"):
                    await rpc.request(method, {})
        self.assertEqual((self.base / "methods").read_text().splitlines(), ["initialize", "initialized"])

    async def test_missing_cli_and_busy_server(self):
        with self.assertRaisesRegex(Denied, "executable"):
            async with api.AppServer(None).connect():
                self.fail("missing binary accepted")
        async with self.app.connect(), self.app.connect():
            with self.assertRaisesRegex(Denied, "busy"):
                await self.query()

    async def test_all_history_tools_over_mcp_stdio(self):
        repo = self.base / "repo"
        repo.mkdir()
        config = self.base / "config.toml"
        config.write_text(f"[workspaces]\napp = {json.dumps(str(repo))}\n")
        args = ["-EsB", str(SERVER), "--config", str(config), "--codex-bin", str(self.bin)]
        async with Client(StdioServerParameters(command=sys.executable, args=args), read_timeout_seconds=8) as c:
            for name, args, field in [
                ("list_codex_sessions", {"directory":"."}, "sessions"),
                ("list_codex_turns", {"session_id":"session1"}, "turns"),
                ("read_codex_session", {"session_id":"session1"}, "messages"),
                ("inspect_codex_execution", {"session_id":"session1"}, "executions"),
            ]:
                result = await c.call_tool(name, {"workspace":"app", **args})
                self.assertFalse(result.is_error, result.content)
                self.assertEqual(len(result.structured_content[field]), 1)
            self.assertEqual(result.structured_content["executions"][0]["test_results"], {"passed": 1})
            rejected = await c.call_tool("list_codex_sessions", {"workspace":"unknown"})
            self.assertTrue(rejected.is_error)
        methods = set((self.base / "methods").read_text().splitlines())
        self.assertEqual(methods, api.METHODS | {"initialized"})

    async def test_installed_cli_empty_runtime_when_available(self):
        binary = api.default_binary()
        if not binary:
            self.skipTest("Codex CLI unavailable")
        empty = self.base / "empty"
        empty.mkdir()
        with patch.dict(os.environ, {"CODEX_HOME": str(empty)}):
            async with api.AppServer(binary).connect() as rpc:
                result = await rpc.request("thread/list", {"limit": 1, "cwd": str(self.base)})
                self.assertEqual(result["data"], [])
