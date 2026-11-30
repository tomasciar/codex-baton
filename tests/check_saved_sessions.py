"""Opt-in read-only verification through the production MCP stdio entry point."""

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from mcp import Client, StdioServerParameters

SERVER = Path(__file__).resolve().parents[1] / "server.py"
DISCOVERY_PAGES = 8


async def find_sessions(call, workspace):
    exact = await call("list_codex_sessions", workspace=workspace, directory=".", limit=8)
    if exact["sessions"]:
        return exact["sessions"], "exact root"

    # A workspace may contain several checkout directories. Baton applies the
    # cwd boundary to each page; an empty filtered page can have a continuation.
    incomplete = False
    for archived in (False, True):
        cursor = None
        for _ in range(DISCOVERY_PAGES):
            page = await call("list_codex_sessions", workspace=workspace, archived=archived,
                              limit=16, cursor=cursor)
            if page["sessions"]:
                return page["sessions"], "archived workspace" if archived else "workspace"
            cursor = page["next_cursor"]
            if cursor is None:
                break
        incomplete |= cursor is not None
    return [], "search limit reached" if incomplete else "no indexed match"


async def verify(roots, binary):
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "roots.toml"
        config.write_text("[workspaces]\n" + "".join(
            f"project{i} = {json.dumps(str(root.resolve(strict=True)))}\n" for i, root in enumerate(roots)
        ))
        args = ["-EsB", str(SERVER), "--config", str(config)]
        if binary:
            args += ["--codex-bin", str(binary)]
        env = {k: os.environ[k] for k in ("HOME", "CODEX_HOME") if k in os.environ}
        async with Client(StdioServerParameters(command=sys.executable, args=args, env=env),
                          read_timeout_seconds=20) as client:
            async def call(name, **params):
                result = await client.call_tool(name, params)
                if result.is_error:
                    # Baton errors contain fixed local diagnostics, but keep even
                    # protocol error payloads out of a shareable verification log.
                    diagnostic = str(result.content)
                    known = ("closed the connection", "timed out", "exceeds the size limit",
                             "unavailable", "Invalid Codex App Server response", "could not complete")
                    reason = next((tag for tag in known if tag in diagnostic), "tool error")
                    raise RuntimeError(f"{name} failed ({reason})")
                return result.structured_content

            passed = True
            for i, root in enumerate(roots):
                try:
                    scope = {"workspace": f"project{i}"}
                    found, discovery = await find_sessions(call, scope["workspace"])
                    counts = {"turns": 0, "messages": 0, "executions": 0, "test_summaries": 0}
                    # Prefer a named agent if this page includes one.
                    for row in sorted(found, key=lambda s: "agent" not in s)[:2]:
                        selected = dict(scope, session_id=row["session_id"])
                        counts["turns"] += len((await call("list_codex_turns", **selected))["turns"])
                        for tool, key in [("read_codex_session", "messages"), ("inspect_codex_execution", "executions")]:
                            cursor = None
                            for _ in range(4):
                                batch = await call(tool, **selected, cursor=cursor, limit=16)
                                counts[key] += len(batch[key])
                                counts["test_summaries"] += sum("test_results" in v for v in batch[key])
                                cursor = batch["next_cursor"]
                                if not cursor or batch[key]:
                                    break
                        if all(counts[k] for k in ("turns", "messages", "executions")):
                            break
                    print(root.name, json.dumps({"discovery": discovery, "sessions_on_page": len(found),
                                                 **counts}), flush=True)
                    passed &= all(counts[k] for k in ("turns", "messages", "executions"))
                except RuntimeError as error:
                    print(root.name, str(error), flush=True)
                    passed = False
            return passed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", nargs="+", type=Path)
    parser.add_argument("--codex-bin", type=Path)
    args = parser.parse_args()
    sys.exit(0 if asyncio.run(verify(args.roots, args.codex_bin)) else 1)
