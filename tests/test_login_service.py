"""Exercise the macOS setup command without registering a service or using the network."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/start-at-login.rb"


@unittest.skipUnless(sys.platform == "darwin" and os.getuid() != 0, "macOS per-user login service")
class LoginServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        (self.base / "etc").mkdir()
        (self.base / "tunnel-client").mkdir()
        self.source = self.base / "tunnel-client/codex-baton.yaml"
        self.service = self.base / "etc/tunnel-client.yaml"
        self.key = self.base / "codex-baton/tunnel-runtime.key"
        profile = {"control_plane": {"api_key": "env:CONTROL_PLANE_API_KEY"},
                   "health": {"listen_addr": "127.0.0.1:0"}, "mcp": {"commands": []}}
        self.source.write_text(json.dumps(profile))
        self.env = {"PATH": str(self.bin) + os.pathsep + os.defpath, "XDG_CONFIG_HOME": str(self.base),
                    "CONTROL_PLANE_API_KEY": "local-fixture-value", "HOME": str(self.base)}
        self.stub("brew", """
case "$1 $2" in
  "--prefix ") echo "$XDG_CONFIG_HOME" ;;
  "services start") touch "$XDG_CONFIG_HOME/codex-baton/tunnel-health.url" ;;
  "services info")
    if test -f "$XDG_CONFIG_HOME/codex-baton/tunnel-health.url"; then
      echo '[{"pid":123,"running":true,"registered":true}]'
    else
      echo '[]'
    fi ;;
  *) exit 1 ;;
esac
""")
        self.stub("tunnel-client", """
test -z "$CONTROL_PLANE_API_KEY" || exit 1
case "$1" in
  doctor) test "$2" = "--profile-file" && test -s "$3" && test ! -f "$XDG_CONFIG_HOME/codex-baton/tunnel-health.url" ;;
  health) test "$2" = "--url-file" && test -f "$3" && test "$4 $5 $6" = "--pid 123 --require-control-plane-poll" ;;
  *) exit 1 ;;
esac
""")

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o700)

    def setup_service(self):
        return subprocess.run(["/usr/bin/ruby", str(SCRIPT)], env=self.env, capture_output=True,
                              stdin=subprocess.DEVNULL, text=True, timeout=8)

    def test_setup_preserves_profile_and_uses_private_file_reference(self):
        source = self.source.read_bytes()
        for _ in range(2):
            run = self.setup_service()
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("tunnel is ready", run.stdout)
            self.assertNotIn(self.env["CONTROL_PLANE_API_KEY"], run.stdout + run.stderr + self.service.read_text())
        self.assertEqual(self.source.read_bytes(), source)
        self.assertEqual(self.key.read_text().strip(), self.env["CONTROL_PLANE_API_KEY"])
        self.assertIn("file:" + str(self.key), self.service.read_text())
        for path in (self.key, self.service):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_other_service_profile_is_preserved(self):
        self.service.write_text("unrelated: true\n")
        run = self.setup_service()
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("different service profile", run.stderr)
        self.assertEqual(self.service.read_text(), "unrelated: true\n")
        self.assertFalse(self.key.exists())

    def test_permissive_key_fails_before_service_installation(self):
        self.key.parent.mkdir()
        self.key.touch()
        self.key.chmod(0o644)
        run = self.setup_service()
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("private regular file", run.stderr)
        self.assertFalse(self.service.exists())
