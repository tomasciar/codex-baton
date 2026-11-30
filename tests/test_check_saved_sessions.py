import unittest
from unittest.mock import AsyncMock, call, patch

from tests import check_saved_sessions as checker


def page(sessions, cursor=None):
    return {"sessions": sessions, "next_cursor": cursor}


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_hit_stops_early(self):
        rpc = AsyncMock(return_value=page([{"session_id": "s"}]))
        self.assertEqual(await checker.find_sessions(rpc, "project"), ([{"session_id": "s"}], "exact root"))
        rpc.assert_awaited_once_with("list_codex_sessions", workspace="project", directory=".", limit=8)

    async def test_nested_hit_after_empty_page(self):
        rows = [{"session_id": "nested"}]
        rpc = AsyncMock(side_effect=[page([]), page([], "next"), page(rows)])
        self.assertEqual(await checker.find_sessions(rpc, "project"), (rows, "workspace"))
        self.assertEqual(rpc.await_args_list[1:], [
            call("list_codex_sessions", workspace="project", archived=False, limit=16, cursor=None),
            call("list_codex_sessions", workspace="project", archived=False, limit=16, cursor="next"),
        ])

    async def test_archive_restarts_with_its_own_cursor(self):
        rows = [{"session_id": "archived"}]
        rpc = AsyncMock(side_effect=[page([]), page([]), page(rows)])
        self.assertEqual(await checker.find_sessions(rpc, "project"), (rows, "archived workspace"))
        self.assertEqual(rpc.await_args_list[-1],
                         call("list_codex_sessions", workspace="project", archived=True, limit=16, cursor=None))

    async def test_exhaustion_and_budget_are_distinguishable(self):
        for next_cursor, expected in ((None, "no indexed match"), ("more", "search limit reached")):
            with self.subTest(next_cursor=next_cursor), patch.object(checker, "DISCOVERY_PAGES", 1):
                rpc = AsyncMock(side_effect=[page([]), page([], next_cursor), page([])])
                self.assertEqual(await checker.find_sessions(rpc, "project"), ([], expected))
                self.assertEqual(rpc.await_count, 3)
