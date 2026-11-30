import os
import unittest
from unittest.mock import patch

from baton import git
from baton.workspace import Denied
from tests.support import WorkspaceCase, local_git


class GitTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        local_git(self.repo, "init", "-q", "-b", "main")
        self.source = self.repo / "script.py"
        self.scratch = self.base / "temp"
        self.scratch.mkdir()

    def diff(self, path, staged):
        return git.git_diff(self.root, path, staged, self.scratch)

    def commit(self):
        local_git(self.repo, "add", "-A")
        local_git(self.repo, "commit", "-qm", "baseline")

    def statuses(self):
        result = git.git_status(self.root, self.scratch)
        self.assertFalse(result["truncated"])
        return {item["path"]: item["status"] for item in result["entries"]}

    def test_staged_unstaged_untracked_and_ignored(self):
        self.source.write_text("base\n")
        (self.repo / ".gitignore").write_text("ignored/\n")
        self.commit()
        self.source.write_text("index\n")
        local_git(self.repo, "add", "script.py")
        self.source.write_text("working\n")
        (self.repo / "untracked").touch()
        (self.repo / "ignored").mkdir()
        (self.repo / "ignored/ignored.txt").touch()
        index = self.repo / ".git/index"
        before = index.read_bytes(), index.stat().st_mtime_ns
        self.assertEqual(self.statuses(), {"script.py": "MM", "untracked": "??"})
        staged = self.diff("script.py", staged=True)
        unstaged = self.diff("script.py", staged=False)
        self.assertIn("-base\n+index\n", staged)
        self.assertIn("-index\n+working\n", unstaged)
        self.assertEqual(self.diff("untracked", False), "")
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before)
        self.assertFalse((self.repo / ".git/index.lock").exists())

    def test_unborn_detached_and_packed_repository(self):
        self.source.write_text("first\n")
        local_git(self.repo, "add", "script.py")
        self.assertIn("+first", self.diff("script.py", True))
        self.commit()
        local_git(self.repo, "gc", "--quiet")
        self.assertFalse((self.repo / ".git/refs/heads/main").exists())
        self.assertEqual(self.statuses(), {})
        local_git(self.repo, "checkout", "--detach", "-q")
        self.source.unlink()
        self.assertEqual(self.statuses(), {"script.py": " D"})
        self.assertIn("-first", self.diff("script.py", False))
        local_git(self.repo, "add", "-u")
        self.assertIn("-first", self.diff("script.py", True))

    def test_ignored_directories_pruned_but_tracked_descendants_inspected(self):
        deps = self.repo / "deps"
        deps.mkdir()
        (deps / "tracked").write_text("original")
        self.commit()
        (self.repo / ".gitignore").write_text("deps/\nbuild/\n")
        (deps / "tracked").write_text("edited")
        (self.repo / "build").mkdir()
        for i in range(100):
            (self.repo / "build" / str(i)).touch()
        with patch.object(git, "MAX_ENTRIES", 50):
            self.assertEqual(self.statuses(), {".gitignore": "??", "deps/tracked": " M"})

    def test_working_tree_attributes_and_large_unstaged_replacement(self):
        self.source.write_text("base\n")
        self.commit()
        self.source.write_text("index\n")
        local_git(self.repo, "add", "script.py")
        self.source.write_bytes(b"x" * (git.TEXT_BYTES + 1))
        self.assertIn("+index", self.diff("script.py", True))
        self.source.write_text("working\n")
        (self.repo / ".gitattributes").write_text("*.py -diff\n")
        self.assertIn("Binary files", self.diff("script.py", False))

    def test_private_snapshot_is_bounded_and_cleaned_up(self):
        self.source.touch()
        self.commit()
        with patch.object(git, "SNAPSHOT_BYTES", 1), self.assertRaises(Denied):
            self.statuses()
        self.assertEqual(list(self.scratch.iterdir()), [])
        with git.private_view(self.root, self.scratch):
            with self.assertRaisesRegex(Denied, "in progress"):
                self.statuses()
        self.assertEqual(list(self.scratch.iterdir()), [])
        with self.assertRaisesRegex(Denied, "temporary directory"):
            git.git_status(self.root, None)

    def test_credentials_omitted_including_deleted_directory_pathspec(self):
        folder = self.repo / "old"
        folder.mkdir()
        (folder / ".env").write_text("local test marker")
        (self.repo / "service-account.json").write_text("local test marker")
        self.commit()
        (folder / ".env").unlink()
        folder.rmdir()
        local_git(self.repo, "add", "-A")
        (self.repo / "service-account.json").write_text("new value")
        (self.repo / ".env.dev").touch()
        (self.repo / "auth.json.bak").write_text("local test marker")
        self.assertEqual(self.statuses(), {})
        for path in ("old", "old/.env", "service-account.json", "auth.json.bak", "../project", ":(glob)**"):
            with self.subTest(path=path), self.assertRaises(Denied):
                self.diff(path, True)

    def test_paths_with_git_metacharacters_are_literal(self):
        names = ["--stat", "a[1].txt", "a1.txt", "sp ace"]
        for name in names:
            (self.repo / name).write_text(f"{name} base\n")
        self.commit()
        for name in names:
            (self.repo / name).write_text(f"{name} changed\n")
        for name in names:
            with self.subTest(name=name):
                patch_text = self.diff(name, False)
                self.assertIn(f"+{name} changed", patch_text)
                for other in set(names) - {name}:
                    self.assertNotIn(f"+{other} changed", patch_text)

    def test_symlinks_and_special_files_never_supply_patch_bytes(self):
        self.source.write_text("initial\n")
        self.commit()
        self.source.unlink()
        outside = self.base / "outside"
        outside.write_text("outside marker")
        self.source.symlink_to(outside)
        (self.repo / "alias").symlink_to(self.base)
        os.mkfifo(self.repo / "pipe")
        self.assertEqual(self.statuses(), {})
        for path in ("script.py", "alias/outside", "pipe"):
            with self.subTest(path=path), self.assertRaises((OSError, Denied)):
                self.diff(path, False)
        local_git(self.repo, "add", "script.py")
        self.source.unlink()
        with self.assertRaises(Denied):
            self.diff("script.py", True)

    def test_parent_git_discovery_and_external_gitdirs_rejected(self):
        child = self.repo / "nested"
        child.mkdir()
        with git.directory_fd(self.root, ["nested"]) as fd:
            with self.assertRaises(OSError):
                git.git_status(fd, self.scratch)
            (child / ".git").write_text(f"gitdir: {self.repo / '.git'}\n")
            with self.assertRaises(OSError):
                git.git_status(fd, self.scratch)
            (child / ".git").unlink()
            (child / ".git").symlink_to(self.repo / ".git")
            with self.assertRaises(OSError):
                git.git_status(fd, self.scratch)

    def test_metadata_symlinks_rejected(self):
        self.source.touch()
        self.commit()
        index = self.repo / ".git/index"
        index.rename(self.base / "index")
        index.symlink_to(self.base / "index")
        with self.assertRaises((OSError, Denied)):
            git.git_status(self.root, self.scratch)

    def test_index_paths_checked_before_worktree_comparison(self):
        with patch.object(git.View, "git", return_value=b"../outside\0"):
            with self.assertRaisesRegex(Denied, "Invalid path in Git index"):
                self.diff("script.py", False)

    def test_temp_directory_excludes_all_registered_roots(self):
        first = git.scratch_parent([self.root])
        self.assertIsNotNone(first)
        another_root = os.open(first, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, another_root)
        alternative = git.scratch_parent([self.root, another_root])
        self.assertTrue(alternative is None or not alternative.is_relative_to(first))

    def test_config_helpers_and_environment_have_no_effect(self):
        self.source.write_text("base\n")
        (self.repo / ".gitattributes").write_text("*.py filter=example diff=example\n")
        self.commit()
        self.source.write_text("changed\n")
        for key in ("core.fsmonitor", "filter.example.clean", "diff.example.command",
                    "diff.example.textconv", "diff.external"):
            local_git(self.repo, "config", key, "/path/to/nonexistent/test-helper")
        local_git(self.repo, "config", "filter.example.required", "true")
        with patch.dict(os.environ, {"GIT_DIR": "/missing", "GIT_EXTERNAL_DIFF": "/missing",
                                     "GIT_INDEX_FILE": "/missing", "PATH": "/missing"}):
            self.assertEqual(self.statuses(), {"script.py": " M"})
            self.assertIn("+changed", self.diff("script.py", False))

    def test_oversized_blobs_rejected_even_in_deleted_staged_diff(self):
        self.source.write_bytes(b"x" * (git.TEXT_BYTES + 1))
        self.commit()
        self.source.unlink()
        local_git(self.repo, "add", "-u")
        with self.assertRaisesRegex(Denied, "blob exceeds"):
            self.diff("script.py", True)

    def test_status_truncation_and_work_budgets(self):
        for name in ("one", "two"):
            (self.repo / name).touch()
        with patch.object(git, "STATUS_LIMIT", 1):
            result = git.git_status(self.root, self.scratch)
            self.assertEqual(len(result["entries"]), 1)
            self.assertTrue(result["truncated"])
        with patch.object(git, "MAX_ENTRIES", 1), self.assertRaisesRegex(Denied, "entry limit"):
            git.git_status(self.root, self.scratch)
        with patch.object(git, "SECONDS", 0), self.assertRaisesRegex(Denied, "timed out"):
            git.git_status(self.root, self.scratch)

    def test_command_stream_limit_and_timeout(self):
        scratch = self.base / "scratch"
        scratch.mkdir()
        view = git.View(scratch)
        view.load_repository(self.root)
        (view.work / "new").touch()
        with self.assertRaisesRegex(Denied, "output limit"):
            view.git("status", "--porcelain", limit=1)
        with patch.object(git, "SNAPSHOT_BYTES", 1), self.assertRaisesRegex(Denied, "Git could not inspect"):
            view.git("status", "--porcelain")
        with patch.object(git.selectors.DefaultSelector, "select", return_value=[]):
            with self.assertRaisesRegex(Denied, "timed out"):
                view.git("status", "--porcelain")


if __name__ == "__main__":
    unittest.main()
