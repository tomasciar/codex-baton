"""Run fixed Git queries in a disposable view containing only inert repository data."""

import os
import re
import selectors
import shutil
import stat
import subprocess
import tempfile
import time
import unicodedata
from bisect import bisect_left
from collections.abc import Iterable
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import BoundedSemaphore
from typing import TypedDict

from .workspace import (
    MAX_DEPTH, TEXT_BYTES, Denied, component_ok, directory_fd, parts, read_entry, read_path,
)

SNAPSHOT_BYTES = 128 * 1024 * 1024
TRACKED_BYTES = 8 * 1024 * 1024
MAX_ENTRIES = 30_000
COMMAND_BYTES = 1024 * 1024
STATUS_LIMIT = 200
SECONDS = 10
_SLOT = BoundedSemaphore(1)
OID = re.compile(rb"[0-9a-f]{40}")
PACK = re.compile(r"pack-[0-9a-f]{40}\.(?:idx|pack)")
REGULAR_MODES = {b"000000", b"100644", b"100755"}


class StatusEntry(TypedDict):
    path: str
    status: str


class StatusPage(TypedDict):
    entries: list[StatusEntry]
    truncated: bool


def scratch_parent(roots: Iterable[int]) -> Path | None:
    """Choose a system temp directory outside every registered workspace."""
    identities = {(s.st_dev, s.st_ino) for s in map(os.fstat, roots)}
    for path in (Path("/tmp"), Path("/var/tmp")):
        if not path.is_dir():
            continue
        path = path.resolve()
        parents = (p.stat() for p in (path, *path.parents))
        if all((s.st_dev, s.st_ino) not in identities for s in parents):
            return path
    return None


@contextmanager
def private_view(root: int, scratch: Path | None):
    if scratch is None:
        raise Denied("Git needs a system temporary directory outside the workspaces.")
    if not _SLOT.acquire(blocking=False):
        raise Denied("Another Git inspection is in progress.")
    try:
        with tempfile.TemporaryDirectory(dir=scratch, prefix=".codex-baton-") as folder:
            view = View(Path(folder))
            view.load_repository(root)
            yield view
    finally:
        _SLOT.release()


class View:
    def __init__(self, temp: Path):
        self.work = temp / "work"
        self.meta = temp / "metadata"
        self.work.mkdir()
        self.meta.mkdir()
        self.remaining = SNAPSHOT_BYTES
        self.entries = MAX_ENTRIES
        self.deadline = time.monotonic() + SECONDS
        self.tracked: set[str] = set()

    def check(self):
        if time.monotonic() >= self.deadline:
            raise Denied("Git inspection timed out.")

    def scan(self, parent):
        with os.scandir(parent) as scan:
            for entry in scan:
                self.check()
                self.entries -= 1
                if self.entries < 0:
                    raise Denied("Git inspection entry limit exceeded.")
                yield entry

    def copy(self, parent, name, destination, limit):
        self.check()
        data, mode = read_entry(parent, name, min(self.remaining, limit))
        self.remaining -= len(data)
        destination.write_bytes(data)
        if mode & stat.S_IXUSR:
            destination.chmod(0o700)

    def git(self, *args: str, limit=COMMAND_BYTES) -> bytes:
        return self._run(args, limit, (0,))[1]

    def _run(self, args, limit, accepted_codes) -> tuple[int, bytes]:
        self.check()
        executable = shutil.which("git", path=os.defpath)
        if not executable:
            raise Denied("System Git is unavailable.")
        command = [
            executable, "--no-pager", "--no-optional-locks",
            f"--git-dir={self.meta}", f"--work-tree={self.work}",
            "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
            "-c", "core.untrackedCache=false", "-c", "core.precomposeUnicode=true", *args,
        ]
        env = {
            "PATH": os.defpath, "HOME": str(self.work.parent), "LC_ALL": "C",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ATTR_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1",
        }
        with subprocess.Popen(command, cwd=self.work, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                result = bytearray()
                with selectors.DefaultSelector() as poll:
                    poll.register(proc.stdout, selectors.EVENT_READ)
                    while True:
                        self.check()
                        if not poll.select(max(0, self.deadline - time.monotonic())):
                            raise Denied("Git inspection timed out.")
                        chunk = os.read(proc.stdout.fileno(), 65536)
                        if not chunk:
                            break
                        result.extend(chunk)
                        if len(result) > limit:
                            raise Denied("Git output limit exceeded.")
                code = proc.wait(timeout=max(0, self.deadline - time.monotonic()))
                if code not in accepted_codes:
                    raise Denied("Git could not inspect this repository.")
                return code, bytes(result)
            except subprocess.TimeoutExpired:
                raise Denied("Git inspection timed out.") from None
            finally:
                if proc.poll() is None:
                    proc.kill()

    def load_repository(self, root: int):
        # No repo discovery, gitfiles, config, hooks, alternate object stores or remotes.
        # Materialize only HEAD, index and ordinary SHA-1 object files.
        with directory_fd(root, [".git"]) as admin:
            head = read_entry(admin, "HEAD", 4096)[0].strip()
            (self.meta / "refs").mkdir()
            if head.startswith(b"ref: refs/heads/"):
                ref = head.removeprefix(b"ref: ")
                names = tuple(ref.decode("utf-8").split("/"))
                if len(names) > MAX_DEPTH or any(n in {"", ".", ".."} for n in names):
                    raise Denied("Invalid branch reference.")
                try:
                    head = read_path(admin, names, 128).strip()
                except FileNotFoundError:
                    head = b"ref: refs/heads/unborn"
                    try:
                        packed = read_entry(admin, "packed-refs", COMMAND_BYTES)[0]
                    except FileNotFoundError:
                        packed = b""
                    for line in packed.splitlines():
                        value, _, name = line.partition(b" ")
                        if name == ref:
                            head = value
                            break
            if not OID.fullmatch(head) and head != b"ref: refs/heads/unborn":
                raise Denied("Unsupported Git HEAD.")
            (self.meta / "HEAD").write_bytes(head + b"\n")
            try:
                self.copy(admin, "index", self.meta / "index", TRACKED_BYTES)
            except FileNotFoundError:
                pass
            try:
                exclude = read_path(admin, ("info", "exclude"), TEXT_BYTES)
            except FileNotFoundError:
                pass
            else:
                (self.meta / "info").mkdir()
                (self.meta / "info" / "exclude").write_bytes(exclude)
            objects = self.meta / "objects"
            objects.mkdir()
            with directory_fd(admin, ["objects"]) as source:
                for entry in self.scan(source):
                    if entry.name == "pack":
                        matches = PACK.fullmatch
                    elif re.fullmatch("[0-9a-f]{2}", entry.name):
                        matches = re.compile("[0-9a-f]{38}").fullmatch
                    else:
                        continue
                    target = objects / entry.name
                    target.mkdir()
                    with directory_fd(source, [entry.name]) as bucket:
                        for obj in self.scan(bucket):
                            if matches(obj.name):
                                self.copy(bucket, obj.name, target / obj.name, SNAPSHOT_BYTES)

        # Check repository-supplied names before any command compares index
        # entries to files. Hidden paths such as .env can legitimately be indexed.
        indexed = self.git("ls-files", "--cached", "-z")
        for raw in indexed.split(b"\0"):
            if not raw:
                continue
            path = unicodedata.normalize("NFC", os.fsdecode(raw))
            if any(n.casefold() in {"", ".", "..", ".git"} for n in path.split("/")):
                raise Denied("Invalid path in Git index.")
            self.tracked.add(path)

    def worktree(self, root: int) -> set[str]:
        omitted = set()
        ordered = sorted(self.tracked)

        def ignored_directory(path):
            prefix = unicodedata.normalize("NFC", path) + "/"
            i = bisect_left(ordered, prefix)
            if i < len(ordered) and ordered[i].startswith(prefix):
                return False
            code, _ = self._run(("check-ignore", "--quiet", "--", "./" + path + "/"), 0, (0, 1))
            return code == 0

        def visit(parent, dest, prefix, depth):
            if depth > MAX_DEPTH:
                raise Denied("Git inspection depth limit exceeded.")
            # Install this directory's ignore rules before querying its children.
            for entry in sorted(self.scan(parent), key=lambda item: item.name != ".gitignore"):
                name = entry.name
                if not component_ok(name):
                    continue
                path = prefix + name
                target = dest / name
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    with directory_fd(parent, [name]) as child:
                        if _exists(child, ".git"):
                            omitted.add(path)
                            continue
                        target.mkdir()
                        if not ignored_directory(path):
                            visit(child, target, path + "/", depth + 1)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    if unicodedata.normalize("NFC", path) in self.tracked or name in {".gitignore", ".gitattributes"}:
                        self.copy(parent, name, target, TRACKED_BYTES)
                    else:
                        # Git only needs the names of untracked files.
                        target.touch()
                else:
                    omitted.add(path)

        visit(root, self.work, "", 0)
        return omitted

    def select_file(self, root, names, staged):
        parent, destination = root, self.work
        with ExitStack() as opened:
            for i, name in enumerate(names):
                try:
                    self.copy(parent, ".gitattributes", destination / ".gitattributes", TEXT_BYTES)
                except FileNotFoundError:
                    pass
                target = destination / name
                if i == len(names) - 1:
                    if staged:
                        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                            raise Denied("File is unavailable.")
                    else:
                        self.copy(parent, name, target, TEXT_BYTES)
                    return
                parent = opened.enter_context(directory_fd(parent, [name]))
                target.mkdir()
                destination = target


def _exists(parent, name):
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def git_status(root: int, scratch: Path | None) -> StatusPage:
    with private_view(root, scratch) as view:
        omitted = view.worktree(root)
        output = view.git("status", "--porcelain=v1", "-z", "--no-renames",
                          "--untracked-files=all", "--ignore-submodules=all")
        entries = []
        path_bytes = 0
        for line in output.split(b"\0"):
            if not line:
                continue
            path = os.fsdecode(line[3:])
            try:
                names = parts(path)
            except Denied:
                continue
            if any("/".join(names[:i]) in omitted for i in range(1, len(names) + 1)):
                continue
            path_bytes += len(line)
            if len(entries) >= STATUS_LIMIT or path_bytes > TEXT_BYTES:
                return {"entries": entries, "truncated": True}
            entries.append({"status": line[:2].decode("ascii"), "path": path})
        return {"entries": entries, "truncated": False}


def git_diff(root: int, path: str, staged: bool, scratch: Path | None) -> str:
    names = parts(path)
    with private_view(root, scratch) as view:
        try:
            view.select_file(root, names, staged)
        except FileNotFoundError:
            pass  # A tracked deletion still has a patch.
        flags = ["--no-ext-diff", "--no-textconv", "--no-renames", "--ignore-submodules=all"]
        if staged:
            flags.append("--cached")
        # Even a literal Git pathspec can select descendants when a file became
        # a directory. Check the actual records before requesting any patch text.
        raw = view.git("--literal-pathspecs", "diff", "--raw", "--no-abbrev", "-z", *flags, "--", path)
        if not raw:
            return ""
        record = raw.split(b"\0")
        if len(record) != 3 or record[1] != os.fsencode(path):
            raise Denied("Select one changed regular file.")
        old, new, before, after, change = record[0].removeprefix(b":").split()
        if old not in REGULAR_MODES or new not in REGULAR_MODES or change not in {b"M", b"A", b"D"}:
            raise Denied("Select one changed regular file.")
        for oid in {before, after} - {b"0" * 40}:
            if not OID.fullmatch(oid):
                raise Denied("Invalid Git object.")
            size = view.git("cat-file", "-s", oid.decode("ascii"), limit=32)
            if int(size) > TEXT_BYTES:
                raise Denied("Git blob exceeds the size limit.")
        patch = view.git("--literal-pathspecs", "diff", "--patch", "--no-color", *flags, "--", path,
                         limit=TEXT_BYTES)
        try:
            return patch.decode("utf-8")
        except UnicodeDecodeError:
            raise Denied("Patch contains non-UTF-8 text.") from None
