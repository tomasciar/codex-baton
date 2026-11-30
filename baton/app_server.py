"""Bounded JSONL client for the local Codex App Server's history API."""

import asyncio
import json
import os
import signal
from contextlib import asynccontextmanager
from pathlib import Path

from .workspace import Denied

METHODS = frozenset({"initialize", "thread/list", "thread/read", "thread/turns/list", "thread/items/list"})
DEADLINE = 15
FRAME_BYTES = 4 * 1024 * 1024
TOTAL_BYTES = 12 * 1024 * 1024
MAX_FRAMES = 96


class ProtocolError(Denied):
    def __init__(self):
        super().__init__("Invalid Codex App Server response.")


class ItemsUnavailable(Denied):
    """This store needs the documented full-turn history view."""


class Connection:
    def __init__(self, process):
        self.process = process
        self.serial = 0
        self.frames = 0
        self.received = 0

    async def initialize(self):
        hello = await self.request("initialize", {
            "clientInfo": {"name": "codex_baton", "version": "0.1.0"}, "capabilities": {},
        })
        if not isinstance(hello.get("userAgent"), str):
            raise ProtocolError()
        await self._send({"method": "initialized"})

    async def _send(self, frame: dict):
        data = json.dumps(frame, allow_nan=False).encode()
        if len(data) > 16_384:
            raise Denied("Codex request exceeds the size limit.")
        self.process.stdin.write(data + b"\n")
        await self.process.stdin.drain()

    async def request(self, method: str, params: dict) -> dict:
        if method not in METHODS:
            raise Denied("Unsupported Codex method.")
        self.serial += 1
        await self._send({"id": self.serial, "method": method, "params": params})
        while self.frames < MAX_FRAMES:
            try:
                line = await self.process.stdout.readuntil(b"\n")
            except asyncio.LimitOverrunError:
                raise Denied("Codex response exceeds the size limit. Try a smaller page.") from None
            except asyncio.IncompleteReadError:
                raise Denied("Codex App Server closed the connection.") from None
            self.frames += 1
            self.received += len(line)
            if len(line) > FRAME_BYTES or self.received > TOTAL_BYTES:
                raise Denied("Codex response exceeds the size limit. Try a smaller page.")
            try:
                frame = json.loads(line.decode("utf-8"))
            except (ValueError, RecursionError):
                raise ProtocolError() from None
            if not isinstance(frame, dict) or frame.get("jsonrpc", "2.0") != "2.0":
                raise ProtocolError()
            if "id" not in frame and isinstance(frame.get("method"), str):
                continue  # Notifications are never forwarded or acted upon.
            if ("method" in frame or type(frame.get("id")) is not int or frame["id"] != self.serial
                    or ("result" in frame) == ("error" in frame)):
                raise ProtocolError()
            if "error" in frame:
                error = frame["error"]
                if not isinstance(error, dict) or type(error.get("code")) is not int:
                    raise ProtocolError()
                if method == "thread/read":
                    raise Denied("Session is unavailable.")
                description = error.get("message")
                if not isinstance(description, str):
                    raise ProtocolError()
                if method == "thread/items/list" and (error["code"] == -32601 or any(
                    marker in description.lower() for marker in ("not supported", "does not support", "unsupported")
                )):
                    raise ItemsUnavailable("This store does not support item pagination.")
                if error["code"] == -32601:
                    raise Denied(f"{method} is unavailable for this Codex version or history store.")
                raise Denied(f"Codex could not complete {method}.")
            if not isinstance(frame["result"], dict):
                raise ProtocolError()
            return frame["result"]
        raise Denied("Codex response frame limit exceeded.")


def default_binary() -> Path | None:
    for path in (Path.home() / ".local/bin/codex", Path("/opt/homebrew/bin/codex"),
                 Path("/usr/local/bin/codex"), Path("/usr/bin/codex")):
        if path.is_file() and os.access(path, os.X_OK):
            return path
    return None


class AppServer:
    def __init__(self, binary: Path | None):
        self.binary = binary
        self.busy = asyncio.Semaphore(2)

    @asynccontextmanager
    async def connect(self):
        if not self.binary or not self.binary.is_absolute():
            raise Denied("Configure an absolute local Codex executable with --codex-bin.")
        if self.busy.locked():
            raise Denied("Codex inspection is busy. Retry shortly.")
        try:
            async with self.busy:
                process = None
                try:
                    async with asyncio.timeout(DEADLINE):
                        env = {k: os.environ[k] for k in ("HOME", "CODEX_HOME", "TMPDIR") if k in os.environ}
                        # npm-distributed Codex can need node beside the trusted
                        # executable. Never inherit a workspace-controlled PATH.
                        env["PATH"] = os.pathsep.join((os.defpath, "/opt/homebrew/bin", "/usr/local/bin",
                                                      str(self.binary.parent)))
                        process = await asyncio.create_subprocess_exec(
                            self.binary, "app-server", "--stdio", cwd="/", env=env,
                            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.DEVNULL, limit=FRAME_BYTES, start_new_session=True,
                        )
                        rpc = Connection(process)
                        await rpc.initialize()
                        yield rpc
                finally:
                    if process is not None:
                        await _close(process)
        except TimeoutError:
            raise Denied("Codex inspection timed out.") from None
        except OSError:
            raise Denied("Local Codex App Server is unavailable.") from None


async def _close(process):
    # Only the short-lived process group started for this read is ours.
    process.stdin.close()

    async def drain():
        # A full asyncio stdout buffer can keep Process.wait() from finishing.
        while await process.stdout.read(65536):
            pass
        await process.wait()

    finished = False
    try:
        async with asyncio.timeout(0.5):
            await drain()
            finished = True
    except TimeoutError:
        pass
    finally:
        if not finished:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            async with asyncio.timeout(1):
                await drain()
