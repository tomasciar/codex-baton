import base64
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from baton.workspace import DIR


# A single grayscale pixel, independent of the connection probe.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGNoAAAAggCBd81ytgAA"
    "AABJRU5ErkJggg=="
)
JPEG = base64.b64decode(
    "/9j/wAALCAABAAEBAREA/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgED"
    "AwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRol"
    "JicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWW"
    "l5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3"
    "+Pn6/9sAQwACAgICAgIDAgIDBQMDAwUGBQUFBQYIBgYGBgYICggICAgICAoKCgoKCgoKDAwMDAwM"
    "Dg4ODg4PDw8PDw8PDw8P/90ABAAB/9oACAEBAAA/ACv/2Q=="
)


class WorkspaceCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "project"
        self.repo.mkdir()
        self.root = os.open(self.repo, DIR)
        self.addCleanup(os.close, self.root)


def local_git(repo, *args):
    env = {"PATH": os.defpath, "HOME": str(repo.parent), "LC_ALL": "C",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", "-c", "user.email=test@example.invalid", "-c",
                           "user.name=Baton Test", *args], cwd=repo, env=env,
                          check=True, capture_output=True).stdout
