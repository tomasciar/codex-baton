import json
import os
import unittest
from unittest.mock import patch

from baton import workspace as fs
from tests.support import JPEG, PNG, WorkspaceCase


class FileTests(WorkspaceCase):
    def test_read_and_paginate(self):
        (self.repo / "src").mkdir()
        (self.repo / "src/café.py").write_text("print('☀')\n")
        (self.repo / "README").touch()
        self.assertEqual(fs.read_text(self.root, "src/café.py"), "print('☀')\n")
        with patch.object(fs, "PAGE_SIZE", 1):
            first = fs.list_directory(self.root, ".")
            self.assertEqual(first, {"entries": [{"name": "README", "type": "file"}],
                                     "next_after": "README"})
            last = fs.list_directory(self.root, ".", first["next_after"])
            self.assertEqual(last, {"entries": [{"name": "src", "type": "directory"}],
                                    "next_after": None})

    def test_unsafe_names_rejected_by_every_reader(self):
        for name in ("../neighbor", "/etc/passwd", "src/../ok.py", "a//b", "./ok.py",
                     "C:\\outside", "sub\\file", "a\0b", ".env.local", ".GiT/config",
                     ".ssh/config", "sub/.aws/config", "sub/id_ed25519", "cReDeNtIaLs.JsOn",
                     "cert.pem", "private.key.bak", "secrets/token.txt", ".npmrc",
                     "bad\nname", "sub/.env", "production.env", "kubeconfig", "kubeconfig.OLD",
                     "auth.json.bak~", "machine.keytab", "identity.ppk", "archive.pkcs12"):
            for reader in (fs.read_text, fs.read_image, fs.list_directory):
                with self.subTest(name=name, reader=reader.__name__), self.assertRaises(fs.Denied):
                    reader(self.root, name)

    def test_links_special_files_and_secrets_hidden(self):
        neighbor = self.base / "neighbor"
        neighbor.write_text("private marker")
        os.link(neighbor, self.repo / "hardlink")
        (self.repo / "leaf").symlink_to(neighbor)
        (self.repo / "dir").symlink_to(self.base, target_is_directory=True)
        os.mkfifo(self.repo / "pipe")
        (self.repo / ".env").touch()
        for path in ("leaf", "hardlink", "dir/neighbor", "pipe"):
            with self.subTest(path=path), self.assertRaises((OSError, fs.Denied)):
                fs.read_text(self.root, path)
        with self.assertRaises(OSError):
            fs.list_directory(self.root, "dir")
        self.assertEqual(fs.list_directory(self.root, ".")["entries"], [])

    def test_file_replaced_between_stat_and_open(self):
        source = self.repo / "current"
        outside = self.base / "private"
        outside.write_text("outside")
        source.touch()
        original = os.open

        def swap(name, flags, **options):
            if name == "current":
                source.unlink()
                source.symlink_to(outside)
            return original(name, flags, **options)

        with patch.object(os, "open", swap), self.assertRaises(OSError):
            fs.read_text(self.root, "current")

    def test_directory_descriptor_survives_path_replacement(self):
        sub = self.repo / "sub"
        sub.mkdir()
        (sub / "same").write_text("inside")
        (self.base / "same").write_text("outside")
        with fs.directory_fd(self.root, ["sub"]) as pinned:
            sub.rename(self.repo / "moved")
            sub.symlink_to(self.base)
            self.assertEqual(fs.read_entry(pinned, "same", 32)[0], b"inside")

    def test_read_limits_and_encoding(self):
        path = self.repo / "source"
        path.write_bytes(b"a" * fs.TEXT_BYTES)
        self.assertEqual(len(fs.read_text(self.root, "source")), fs.TEXT_BYTES)
        for data in (b"a" * (fs.TEXT_BYTES + 1), b"binary\x00", b"\xff"):
            path.write_bytes(data)
            with self.assertRaises(fs.Denied):
                fs.read_text(self.root, "source")

    def test_image_format_and_size(self):
        image = self.repo / "sample.png"
        image.write_bytes(PNG)
        self.assertEqual(fs.read_image(self.root, image.name), (PNG, "png"))
        image.rename(self.repo / "wrong.jpg")
        with self.assertRaises(fs.Denied):
            fs.read_image(self.root, "wrong.jpg")
        for data in (b"plain text", PNG[:-1], bytes(fs.IMAGE_BYTES + 1)):
            image.write_bytes(data)
            with self.assertRaises(fs.Denied):
                fs.read_image(self.root, image.name)

    def test_image_dimension_limits(self):
        oversized = PNG[:16] + bytes.fromhex("7fffffff") + PNG[20:]
        for name, data in [("large.png", oversized), ("fake.jpg", b"\xff\xd8\xff\xd9")]:
            (self.repo / name).write_bytes(data)
            with self.assertRaisesRegex(fs.Denied, "dimensions"):
                fs.read_image(self.root, name)
        (self.repo / "photo.JPG").write_bytes(JPEG)
        self.assertEqual(fs.read_image(self.root, "photo.JPG"), (JPEG, "jpeg"))

    def test_scan_budget_counts_hidden_entries(self):
        (self.repo / ".hidden").touch()
        with patch.object(fs, "SCAN_LIMIT", 0), self.assertRaises(fs.Denied):
            fs.list_directory(self.root, ".")


class ConfigTests(WorkspaceCase):
    def test_named_root_is_pinned(self):
        config = self.base / "roots.toml"
        config.write_text(f"[workspaces]\nproject = {json.dumps(str(self.repo))}\n")
        (self.repo / "source").write_text("original")
        with fs.open_roots(config) as roots:
            self.repo.rename(self.base / "old")
            self.repo.mkdir()
            (self.repo / "source").write_text("replacement")
            self.assertEqual(fs.read_text(roots["project"].fd, "source"), "original")
        with self.assertRaises(OSError):
            os.fstat(roots["project"].fd)

    def test_invalid_roots_fail_closed(self):
        config = self.base / "roots.toml"
        link = self.base / "link"
        link.symlink_to(self.repo)
        for content in ("", "[workspaces]", "[workspaces]\na='/'", "[workspaces]\na='/.'",
                        "[workspaces]\na='relative'", "[workspaces]\na=77", "workspaces=[]",
                        f"[workspaces]\na='{link}'", f"[workspaces]\na='{link}/sub'",
                        f"[workspaces]\na='{self.repo}/../project'", "[workspaces]\n'bad name'='/foo'"):
            config.write_text(content)
            with self.subTest(content=content), self.assertRaises((fs.Denied, OSError)):
                with fs.open_roots(config):
                    self.fail("invalid configuration was accepted")


if __name__ == "__main__":
    unittest.main()
