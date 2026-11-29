"""The integration harness reads the engine command back whole (#956).

`Session.prepare()` starts the engine from the line `nulavio run --dry-run` prints. It split that line on
whitespace, so under a TMPDIR with a space in it the profile path, and each bind operand of `--confined`, became
several arguments and every integration class failed in setUpClass. The launcher now prints the command quoted for a
POSIX shell (`shlex.join`); these check that the harness reads it with `shlex.split`.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "lib"))

import harness  # noqa: E402


class PrepareTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="nulavio harness prepare ")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.session = object.__new__(harness.Session)  # no engine is started: nulavio() is replaced below
        self.session.home = self.tmp / "home"
        self.session.downloads = self.tmp / "down loads"
        self.session.profile_name = "contrast"
        self.session.setup_args = ()
        self.session.run_args = ("--confined",)
        self.session.profile_dir.mkdir(parents=True)

    def prepare(self, command: list[str]) -> tuple[list[str], list[tuple[str, ...]]]:
        calls = []

        def nulavio(*args, check=True):
            calls.append(args)
            printed = shlex.join(command) + "\n" if "--dry-run" in args else ""
            return subprocess.CompletedProcess(["nulavio", *args], 0, stdout=printed, stderr="")

        with mock.patch.object(self.session, "nulavio", side_effect=nulavio):
            return self.session.prepare(), calls

    def test_a_path_with_a_space_stays_one_argument(self):
        profile = str(self.session.profile_dir)
        command = ["/usr/bin/bwrap", "--bind", profile, profile, "--", "/opt/a b/nulavio", "--profile", profile]
        got, calls = self.prepare(command)
        self.assertEqual(got, command)
        self.assertEqual(calls[1], ("run", "--dry-run", "--profile", "contrast", "--confined"))
        # The overlay still reaches the profile, with the download folder whole.
        self.assertIn(str(self.session.downloads), (self.session.profile_dir / "user.js").read_text())

    def test_engine_command_reads_quotes_as_a_shell_would(self):
        self.assertEqual(harness.engine_command("/e --profile '/t/a b' 'it'\"'\"'s'\n"), ["/e", "--profile", "/t/a b", "it's"])
        self.assertEqual(harness.engine_command("/e --profile /t/plain\n"), ["/e", "--profile", "/t/plain"])


if __name__ == "__main__":
    unittest.main()
