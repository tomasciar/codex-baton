"""Authorize and paginate historical Codex records for one named workspace."""

import secrets
import time
from collections import OrderedDict

from . import history as h
from .app_server import AppServer, ItemsUnavailable, ProtocolError
from .workspace import Denied, Workspace, parts

SOURCES = ["cli", "vscode", "exec", "appServer", "subAgent", "subAgentReview",
           "subAgentCompact", "subAgentThreadSpawn", "subAgentOther", "unknown"]
MAX_PAGE = 16


class Cursors:
    """Keep upstream cursors private and bind continuations to their original query."""

    def __init__(self):
        self.saved = OrderedDict()

    def resolve(self, token, scope):
        if token is None:
            return None
        if not isinstance(token, str) or len(token) > 64:
            raise Denied("Invalid or expired continuation.")
        entry = self.saved.get(token)
        if entry is None or entry[0] != scope or entry[1] <= time.monotonic():
            raise Denied("Invalid or expired continuation.")
        return entry[2]

    def issue(self, cursor, scope):
        if cursor is None:
            return None
        token = secrets.token_urlsafe(24)
        if len(self.saved) >= 512:
            self.saved.popitem(last=False)
        self.saved[token] = scope, time.monotonic() + 600, cursor
        return token


def page(result, limit):
    rows = result.get("data")
    if not isinstance(rows, list) or len(rows) > limit or "nextCursor" not in result:
        raise ProtocolError()
    following = result["nextCursor"]
    if following is not None and (not isinstance(following, str) or not 0 < len(following) <= 4096):
        raise ProtocolError()
    return [h.object_value(row) for row in rows], following


def check_limit(limit):
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE:
        raise Denied(f"Choose a page size between 1 and {MAX_PAGE}.")


def session_info(thread):
    info = {"session_id": h.identifier(thread.get("id")),
            "updated_at": h.number(thread.get("updatedAt"))}
    if thread.get("name"):
        info["name"] = h.excerpt(thread["name"])
    if thread.get("agentNickname"):
        info["agent"] = h.excerpt(thread["agentNickname"])
    return info


async def owner(rpc, workspace, session_id):
    result = await rpc.request("thread/read", {"threadId": session_id, "includeTurns": False})
    thread = h.object_value(result.get("thread"))
    cwd = h.string(thread.get("cwd"))
    if h.identifier(thread.get("id")) != session_id or not workspace.owns_directory(cwd):
        raise Denied("Session is unavailable.")
    return cwd


async def legacy_items(rpc, session_id, turn_id, limit, position):
    # Older stores still support full turns through the public API. Read at
    # most one turn per request and paginate its items backwards by index.
    cursor, expected, end = position
    result = await rpc.request("thread/turns/list", {
        "threadId": session_id, "itemsView": "full", "sortDirection": "desc", "cursor": cursor, "limit": 1,
    })
    turns, older = page(result, 1)
    if older is not None and older == cursor:
        raise ProtocolError()
    if not turns:
        if expected or older is not None:
            raise ProtocolError()
        return [], None
    turn = turns[0]
    current = h.identifier(turn.get("id"))
    items = turn.get("items")
    if not isinstance(items, list) or turn.get("itemsView") != "full":
        raise ProtocolError()
    if expected is not None and (current != expected or end > len(items)):
        raise Denied("Saved history changed. Restart pagination.")
    following = (older, None, None) if older is not None else None
    if turn_id is not None and current != turn_id:
        return [], following
    end = len(items) if end is None else end
    start = max(0, end - limit)
    if start:
        following = (cursor, current, start)
    elif turn_id is not None:
        following = None
    return [{"turnId": current, "item": item} for item in reversed(items[start:end])], following


class Sessions:
    def __init__(self, app: AppServer):
        self.app = app
        self.cursors = Cursors()

    async def list(self, workspace: Workspace, directory, archived, limit, cursor):
        check_limit(limit)
        cwd = None
        if directory is not None:
            names = parts(directory, directory=True)
            cwd = "/".join((workspace.path, *names))
            if not workspace.owns_directory(cwd):
                raise Denied("Directory is unavailable.")
        scope = ("sessions", workspace.path, cwd, archived)
        upstream = self.cursors.resolve(cursor, scope)
        rows = []
        async with self.app.connect() as rpc:
            # An exact cwd is indexed. Subtree searches scan at most four metadata
            # pages per call and can produce a sparse page with a continuation.
            for _ in range(4):
                size = limit - len(rows)
                params = {"limit": size, "cursor": upstream, "archived": archived,
                          "sourceKinds": SOURCES, "modelProviders": [], "useStateDbOnly": True,
                          "sortKey": "updated_at", "sortDirection": "desc"}
                if cwd is not None:
                    params["cwd"] = cwd
                data, following = page(await rpc.request("thread/list", params), size)
                if following is not None and following == upstream:
                    raise ProtocolError()
                for thread in data:
                    recorded = h.string(thread.get("cwd"))
                    if (cwd is None or recorded == cwd) and workspace.owns_directory(recorded):
                        rows.append(session_info(thread))
                upstream = following
                if cwd is not None or upstream is None or len(rows) == limit:
                    break
        return {"sessions": rows, "next_cursor": self.cursors.issue(upstream, scope)}

    async def history(self, workspace, session_id, view, turn_id, limit, cursor):
        check_limit(limit)
        h.identifier(session_id)
        if turn_id is not None:
            h.identifier(turn_id)
        scope = (view, workspace.path, session_id, turn_id)
        upstream = self.cursors.resolve(cursor, scope)
        params = {"threadId": session_id, "limit": limit, "sortDirection": "desc", "cursor": upstream}
        entries = []
        async with self.app.connect() as rpc:
            cwd = await owner(rpc, workspace, session_id)
            if view == "turns":
                params["itemsView"] = "notLoaded"
                data, following = page(await rpc.request("thread/turns/list", params), limit)
                entries = [h.turn_summary(turn) for turn in data]
            elif view in {"messages", "executions"}:
                if turn_id is not None:
                    params["turnId"] = turn_id
                if isinstance(upstream, tuple):
                    data, following = await legacy_items(rpc, session_id, turn_id, limit, upstream)
                else:
                    try:
                        data, following = page(await rpc.request("thread/items/list", params), limit)
                    except ItemsUnavailable:
                        if upstream is not None:
                            raise Denied("History store changed. Restart pagination.") from None
                        data, following = await legacy_items(rpc, session_id, turn_id, limit, (None, None, None))
                for record in data:
                    turn = h.identifier(record.get("turnId"))
                    if turn_id is not None and turn != turn_id:
                        raise ProtocolError()
                    item = h.object_value(record.get("item"))
                    entry = h.message(item) if view == "messages" else h.execution(item, workspace)
                    if entry is not None:
                        entries.append({"turn_id": turn, **entry})
            else:
                raise ProtocolError()
            if following is not None and following == upstream:
                raise ProtocolError()
            if await owner(rpc, workspace, session_id) != cwd:
                raise Denied("Session is unavailable.")
        return {"session_id": session_id, "record_type": "saved_history", view: entries,
                "next_cursor": self.cursors.issue(following, scope)}
