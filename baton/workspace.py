"""Workspace authorization and descriptor-relative POSIX file access."""

import os
import re
import stat
import struct
import time
import tomllib
import unicodedata
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict

TEXT_BYTES = 128 * 1024
IMAGE_BYTES = 2 * 1024 * 1024
IMAGE_PIXELS = 16_000_000
PAGE_SIZE = 100
SCAN_LIMIT = 10_000
MAX_DEPTH = 64
DIR = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
PUBLIC_DOT_NAMES = {".gitignore", ".gitattributes", ".editorconfig", ".github"}
PRIVATE_NAMES = {
    "auth.json", "application_default_credentials.json", "kubeconfig",
    "dockerconfigjson", "netrc", "_netrc", "keyring", "keyrings", "shadow",
    "passwd", "gcloud", "secring.gpg", "local.settings.json", "master.key",
    "authorized_keys", "known_hosts", "serviceaccountkey.json", "baton.local.toml",
}
PRIVATE_WORDS = re.compile(
    r"(?:^|[._ -])(?:credentials?|secrets?|passwords?|tokens?|service[._ -]?account|"
    r"api[._ -]?keys?|private[._ -]?keys?|id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?)"
    r"(?:$|[._ -])"
)
PRIVATE_EXT = re.compile(
    r"\.(?:env|pem|key|p8|p12|pfx|ppk|keytab|pkcs12|jks|keystore|keychain(?:-db)?|kdbx?|tfstate)(?:$|[.~])"
)
BACKUP_SUFFIX = re.compile(r"(?:~|\.(?:bak|backup|old|orig|save|swp))+$")


@dataclass(frozen=True)
class Workspace:
    path: str
    fd: int

    def owns_directory(self, cwd: str) -> bool:
        """Match the recorded absolute path against the still-pinned physical root."""
        if cwd != self.path and not cwd.startswith(self.path + "/"):
            return False
        try:
            relative = () if cwd == self.path else parts(cwd[len(self.path) + 1:])
            with ExitStack() as stack:
                base = os.open("/", DIR)
                stack.callback(os.close, base)
                current = stack.enter_context(directory_fd(base, parts(self.path[1:])))
                if not os.path.samestat(os.fstat(current), os.fstat(self.fd)):
                    return False
                stack.enter_context(directory_fd(self.fd, relative))
                return True
        except (OSError, Denied):
            return False


class DirectoryEntry(TypedDict):
    name: str
    type: Literal["file", "directory"]


class DirectoryPage(TypedDict):
    entries: list[DirectoryEntry]
    next_after: str | None


class Denied(ValueError):
    """A short, client-safe error."""


def component_ok(name: str) -> bool:
    if not name or len(name) > 255 or any(unicodedata.category(c).startswith("C") for c in name):
        return False
    key = unicodedata.normalize("NFKC", name).casefold()
    return not (
        key in {".", ".."} or any(c in key for c in "/\\:")
        or (key.startswith(".") and key not in PUBLIC_DOT_NAMES)
        or BACKUP_SUFFIX.sub("", key) in PRIVATE_NAMES or PRIVATE_WORDS.search(key) or PRIVATE_EXT.search(key)
    )


def parts(path: str, *, directory: bool = False) -> tuple[str, ...]:
    if directory and path == ".":
        return ()
    if len(path) > 4096:
        raise Denied("Path is unavailable.")
    names = tuple(path.split("/"))
    if len(names) > MAX_DEPTH or not all(map(component_ok, names)):
        raise Denied("Path is unavailable.")
    return names


@contextmanager
def directory_fd(base: int, names):
    # Independent directory offsets keep simultaneous scans from skipping entries
    fd = os.open(".", DIR, dir_fd=base)
    try:
        for name in names:
            child = os.open(name, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def read_entry(parent: int, name: str, limit: int) -> tuple[bytes, int]:
    # Reject special files before opening and recheck the inode in case the name was replaced
    before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise Denied("File is unavailable.")
    fd = os.open(name, FILE, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not os.path.samestat(before, info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Denied("File changed or is unavailable.")
        if info.st_size > limit:
            raise Denied("File exceeds the size limit.")
        data = stream.read(info.st_size + 1)
        after = os.fstat(fd)
        if len(data) != info.st_size or after.st_mtime_ns != info.st_mtime_ns or after.st_nlink != 1:
            raise Denied("File changed during inspection.")
        return data, info.st_mode


def read_path(root: int, names: tuple[str, ...], limit: int) -> bytes:
    with directory_fd(root, names[:-1]) as parent:
        return read_entry(parent, names[-1], limit)[0]


def read_text(root: int, path: str) -> str:
    data = read_path(root, parts(path), TEXT_BYTES)
    try:
        if not re.search(rb"[\x00-\x08\x0e-\x1f\x7f]", data):
            return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    raise Denied("Expected UTF-8 text.")


def jpeg_size(data: bytes) -> tuple[int, int]:
    pos = 2
    while pos + 4 <= len(data) and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker == 0xFF:  # JPEG fill byte
            pos += 1
            continue
        size = int.from_bytes(data[pos + 2:pos + 4], "big")
        if size < 2 or pos + 2 + size > len(data) or marker in {0xDA, 0xD9}:
            break
        if 0xC0 <= marker <= 0xCF and marker not in {0xC4, 0xC8, 0xCC} and size >= 8:
            height, width = struct.unpack_from(">HH", data, pos + 5)
            return width, height
        pos += 2 + size
    return 0, 0


def read_image(root: int, path: str) -> tuple[bytes, str]:
    data = read_path(root, parts(path), IMAGE_BYTES)
    suffix = Path(path).suffix.lower()
    if (suffix == ".png" and len(data) >= 45
            and data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            and data.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82")):
        width, height = struct.unpack_from(">II", data, 16)
        kind = "png"
    elif suffix in {".jpg", ".jpeg"} and data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        width, height = jpeg_size(data)
        kind = "jpeg"
    else:
        raise Denied("Expected a PNG or JPEG file with a matching extension.")
    if not 0 < width * height <= IMAGE_PIXELS:
        raise Denied("Invalid or excessive image dimensions.")
    return data, kind


def list_directory(root: int, path: str, after: str = "") -> DirectoryPage:
    names = parts(path, directory=True)
    if after and not component_ok(after):
        raise Denied("Invalid directory cursor.")
    entries = []
    deadline = time.monotonic() + 3
    with directory_fd(root, names) as parent, os.scandir(parent) as scan:
        for count, entry in enumerate(scan, 1):
            if count > SCAN_LIMIT or time.monotonic() > deadline:
                raise Denied("Directory scan limit exceeded.")
            if entry.name <= after or not component_ok(entry.name):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                kind = "directory"
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                kind = "file"
            else:
                continue
            entries.append((entry.name, kind))
    entries.sort()
    page = entries[:PAGE_SIZE]
    return {"entries": [{"name": name, "type": kind} for name, kind in page],
            "next_after": page[-1][0] if len(entries) > PAGE_SIZE else None}


@contextmanager
def open_roots(config: Path):
    fd = os.open(config, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Denied("Configuration must be a regular file.")
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise Denied("Configuration is too large.")
    doc = tomllib.loads(raw.decode())
    roots = doc.get("workspaces")
    if set(doc) != {"workspaces"} or not isinstance(roots, dict) or not 1 <= len(roots) <= 64:
        raise Denied("Configure between 1 and 64 named workspaces.")
    with ExitStack() as stack:
        base = os.open("/", DIR)
        stack.callback(os.close, base)
        result = {}
        for name, value in roots.items():
            if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}", name) or not isinstance(value, str):
                raise Denied("Invalid workspace configuration.")
            if not value.startswith("/") or value == "/":
                raise Denied("Workspace roots must be absolute project directories.")
            names = parts(value[1:], directory=True)
            if not names:
                raise Denied("Workspace root is too broad.")
            result[name] = Workspace(value, stack.enter_context(directory_fd(base, names)))
        yield result
