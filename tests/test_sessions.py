import os
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from baton import history as h
from baton.app_server import ItemsUnavailable, ProtocolError
from baton.sessions import Sessions
from baton.workspace import DIR, Denied, Workspace


def batch(rows, cursor=None):
    return {"data": rows, "nextCursor": cursor}


class Records:
    def __init__(self, workspace):
        self.thread = {"id": "chosen", "cwd": workspace.path, "name": "Review",
                       "preview": "private preview", "path": "private storage", "status": {"type": "active"}}
        self.results = {}
        self.calls = []

    @asynccontextmanager
    async def connect(self):
        yield self

    async def request(self, method, params):
        self.calls.append((method, params.copy()))
        if method == "thread/read" and method not in self.results:
            return {"thread": self.thread}
        result = self.results[method].pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class SessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve() / "repo"
        self.path.mkdir()
        fd = os.open(self.path, DIR)
        self.addCleanup(os.close, fd)
        self.workspace = Workspace(str(self.path), fd)
        self.rpc = Records(self.workspace)
        self.reader = Sessions(self.rpc)

    async def history(self, view="messages", **kwargs):
        return await self.reader.history(self.workspace, kwargs.get("session_id", "chosen"), view,
                                         kwargs.get("turn_id"), kwargs.get("limit", 8), kwargs.get("cursor"))

    async def test_subtree_discovery_filters_every_row_and_field(self):
        (self.path / "nested").mkdir()
        (self.path / "alias").symlink_to(self.path.parent)
        rows = [dict(self.rpc.thread, cwd=str(cwd)) for cwd in (
            self.path / "nested", self.path.parent / "repo2", self.path / "alias", self.path / ".git",
        )]
        self.rpc.results["thread/list"] = [batch(rows, "backend cursor"), batch([])]
        result = await self.reader.list(self.workspace, None, False, 4, None)
        self.assertEqual(result["sessions"], [{"session_id": "chosen", "name": "Review", "updated_at": None}])
        self.assertIsNone(result["next_cursor"])
        self.assertTrue(self.rpc.calls[0][1]["useStateDbOnly"])

    async def test_unauthorized_id_never_requests_history(self):
        for change in ({"cwd": str(self.path) + "-neighbor"}, {"id": "other"},
                       {"cwd": str(self.path) + "/../repo"}, {"cwd": "relative"}):
            with self.subTest(change=change):
                self.rpc.results["thread/read"] = [{"thread": dict(self.rpc.thread, **change)}]
                self.rpc.calls.clear()
                with self.assertRaises(Denied):
                    await self.history()
                self.assertEqual([m for m, p in self.rpc.calls], ["thread/read"])
                self.assertFalse(self.rpc.calls[0][1]["includeTurns"])

    async def test_subtree_search_has_a_fixed_scan_budget_and_private_cursor(self):
        outside = dict(self.rpc.thread, cwd="/outside", name="private title")
        self.rpc.results["thread/list"] = [batch([outside], f"private-{i}") for i in range(4)]
        result = await self.reader.list(self.workspace, None, False, 1, None)
        self.assertEqual(len(self.rpc.calls), 4)
        self.assertEqual(result["sessions"], [])
        self.assertNotIn("private", str(result))
        for directory, archived in [(None, True), (".", False)]:
            with self.assertRaisesRegex(Denied, "continuation"):
                await self.reader.list(self.workspace, directory, archived, 1, result["next_cursor"])

    async def test_replaced_root_or_link_cannot_claim_sessions(self):
        self.path.rename(self.path.parent / "moved")
        self.path.mkdir()
        with self.assertRaises(Denied):
            await self.history()
        with self.assertRaises(Denied):
            await self.reader.list(self.workspace, ".", False, 1, None)

    async def test_changed_ownership_discards_results(self):
        self.rpc.results.update({
            "thread/read": [{"thread": self.rpc.thread}, {"thread": dict(self.rpc.thread, cwd="/")}],
            "thread/items/list": [batch([{"turnId": "t", "item": {"type": "agentMessage", "text": "hidden"}}])],
        })
        with self.assertRaisesRegex(Denied, "^Session is unavailable"):
            await self.history()

    async def test_turn_status_errors_and_order(self):
        self.rpc.results["thread/turns/list"] = [batch([{
            "id": "turn1", "status": "inProgress", "error": {
                "message": "private error detail", "codexErrorInfo": "sandboxError",
            }, "items": [{"type": "reasoning", "content": "private"}],
        }])]
        result = await self.history("turns")
        self.assertEqual(result["record_type"], "saved_history")
        self.assertEqual(result["turns"][0]["recorded_status"], "inProgress")
        self.assertEqual(result["turns"][0]["error"], "sandboxError")
        self.assertNotIn("private", str(result))
        self.assertEqual(self.rpc.calls[1][1]["itemsView"], "notLoaded")
        self.assertEqual(self.rpc.calls[1][1]["sortDirection"], "desc")

    async def test_messages_allowlist_redaction_and_byte_limit(self):
        items = [
            {"type": "agentMessage", "text": "visible"},
            {"type": "userMessage", "content": [{"type": "text", "text": "user"},
                                                {"type": "localImage", "path": "hidden"}]},
            {"type": "reasoning", "summary": "hidden", "content": "hidden"},
            {"type": "agentMessage", "moderation": "moderated", "text": "hidden"},
            {"type": "functionCallOutput", "output": "hidden"},
            {"type": "agentMessage", "text": "password: hidden"},
            {"type": "agentMessage", "text": "日" * 2200},
        ]
        self.rpc.results["thread/items/list"] = [batch([{"turnId": "t", "item": it} for it in items])]
        rows = (await self.history())["messages"]
        self.assertEqual([r["text"] for r in rows[:3]], ["visible", "user", "[withheld]"])
        self.assertLessEqual(len(rows[-1]["text"].encode()), h.TEXT_BYTES)
        self.assertNotIn("hidden", str(rows))

    async def test_execution_projection_and_explicit_test_evidence(self):
        command = {"type": "commandExecution", "command": "/bin/zsh -lc 'uv run --locked python -m unittest'",
                   "cwd": str(self.path), "status": "completed", "durationMs": 30, "exitCode": 0,
                   "aggregatedOutput": "private diagnostic\nRan 29 tests in 4.37s\n\nOK\n"}
        items = [command, dict(command, cwd="/"), {"type": "mcpToolCall", "status": "failed",
                 "arguments": {"password": "hidden"}, "error": "hidden"}]
        self.rpc.results["thread/items/list"] = [batch([{"turnId": "t", "item": it} for it in items])]
        rows = (await self.history("executions", turn_id="t"))["executions"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["summary"], "python -m unittest")
        self.assertEqual(rows[0]["test_results"], {"tests_run": 29, "reported_result": "OK"})
        self.assertEqual(rows[1]["error"], "recorded failure")
        self.assertNotIn("hidden", str(rows))
        self.assertNotIn("private", str(rows))
        self.assertEqual(h.test_counts("pytest", "=== 3 passed, 1 skipped in 0.6s ==="), {"passed": 3, "skipped": 1})
        self.assertEqual(h.test_counts("pytest", "completed"), {})
        self.assertEqual(h.command_summary("echo pytest && other"), ("shell command", None))
        self.assertEqual(h.test_counts("npm", "# tests 3\n# pass 2\n# fail 1\n"),
                         {"tests": 3, "pass": 2, "fail": 1})
        self.assertEqual(h.execution({"type": "functionCallOutput", "namespace": "functions",
                                      "name": "exec", "output": "private"}, self.workspace),
                         {"kind": "functionCallOutput", "recorded_status": "outputRecorded",
                          "summary": "code-mode tool result"})

    async def test_opaque_cursors_bound_to_query_and_expire(self):
        self.rpc.results["thread/items/list"] = [batch([], "private-upstream"), batch([])]
        token = (await self.history())["next_cursor"]
        self.assertNotEqual(token, "private-upstream")
        for options in ({"view": "executions"}, {"turn_id": "other"}, {"session_id": "other"}):
            with self.assertRaisesRegex(Denied, "continuation"):
                await self.history(cursor=token, **options)
        await self.history(cursor=token)
        self.assertEqual(self.rpc.calls[-2][1]["cursor"], "private-upstream")
        with patch("baton.sessions.time.monotonic", return_value=float("inf")):
            with self.assertRaisesRegex(Denied, "continuation"):
                await self.history(cursor=token)

    async def test_malformed_oversized_and_wrong_turn_pages(self):
        for result in ({}, {"data": []}, batch("data"), batch([{}, {}]), batch([], []),
                       batch([{"item": {}, "turnId": "wrong"}]), batch([{"item": None, "turnId": "t"}])):
            with self.subTest(result=result):
                self.rpc.results["thread/items/list"] = [result]
                with self.assertRaises(ProtocolError):
                    await self.history(limit=1, turn_id="t")
        for limit in (0, 17, True):
            with self.assertRaises(Denied):
                await self.history(limit=limit)

    async def test_legacy_store_pages_one_full_turn_through_supported_api(self):
        self.rpc.results["thread/items/list"] = [ItemsUnavailable()]
        turn = {"id": "t", "itemsView": "full", "items": [
            {"type": "agentMessage", "text": "first"}, {"type": "agentMessage", "text": "last"}]}
        self.rpc.results["thread/turns/list"] = [batch([turn], "before-t"), batch([turn], "before-t")]
        a = await self.history(limit=1, turn_id="t")
        b = await self.history(limit=1, turn_id="t", cursor=a["next_cursor"])
        self.assertEqual([a["messages"][0]["text"], b["messages"][0]["text"]], ["last", "first"])
        self.assertIsNone(b["next_cursor"])
        self.assertEqual([m for m, p in self.rpc.calls].count("thread/items/list"), 1)

    def test_recognizable_secrets_withheld_before_truncation(self):
        for value in ("Authorization: Bearer abc", "-----BEGIN PRIVATE KEY-----\n",
                      "url https://person:secret@example.invalid/a", "sk-proj-" + "x" * 25,
                      "OPENAI_API_KEY='hidden'", "line\npassword is hidden",
                      '{"credentials":"sample"}', 'passphrase="sample"', "tokens: [sample]",
                      "x " * 1500 + "token=hidden", "read ~/.codex/sessions/private.jsonl"):
            with self.subTest(prefix=value[:4]):
                self.assertEqual(h.excerpt(value), "[withheld]")
