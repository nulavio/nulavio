"""The integration harness reads the engine command back whole (#956).

`Session.prepare()` starts the engine from the line `nulavio run --dry-run` prints. It split that line on
whitespace, so under a TMPDIR with a space in it the profile path, and each bind operand of `--confined`, became
several arguments and every integration class failed in setUpClass. The launcher now prints the command quoted for a
POSIX shell (`shlex.join`); these check that the harness reads it with `shlex.split`.

The private D-Bus session bus failed the same way: its socket path went into a D-Bus address unescaped, and a space
is not allowed there, so `dbus-daemon` never listened and the `GeckoProfileSession` classes failed in setUpClass.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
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
        # The overlay still reaches the profile, with the download folder whole (read back from its JS string,
        # which escapes a quote or a backslash that TMPDIR may hold, and keeps a tab as it is: strict=False).
        overlay = (self.session.profile_dir / "user.js").read_text(encoding="utf-8")
        written = re.search(r'^user_pref\("browser\.download\.dir", (".*")\);$', overlay, re.MULTILINE)
        self.assertIsNotNone(written, overlay)
        self.assertEqual(json.loads(written.group(1), strict=False), str(self.session.downloads))

    def test_engine_command_reads_quotes_as_a_shell_would(self):
        self.assertEqual(harness.engine_command("/e --profile '/t/a b' 'it'\"'\"'s'\n"), ["/e", "--profile", "/t/a b", "it's"])
        self.assertEqual(harness.engine_command("/e --profile /t/plain\n"), ["/e", "--profile", "/t/plain"])


class PrivateBusAddressTest(unittest.TestCase):
    def test_a_path_is_escaped_as_a_dbus_address_value(self):
        # D-Bus addresses allow only [-0-9A-Za-z_/.\*] unescaped; any other byte is %XX (the specification's
        # "Server Addresses"), so the address survives in the XML config and in DBUS_SESSION_BUS_ADDRESS.
        self.assertEqual(harness.dbus_address(Path("/t/a-b_c.d/bus")), "unix:path=/t/a-b_c.d/bus")
        # From bytes, so the expected escapes hold whatever the filesystem encoding is.
        odd = Path(os.fsdecode(b"/t/a b/~x,y;z=\xc3\xa9&<"))
        self.assertEqual(harness.dbus_address(odd), "unix:path=/t/a%20b/%7ex%2cy%3bz%3d%c3%a9%26%3c")
        self.assertIn("<listen>unix:path=/t/a%20b/bus</listen>", harness.private_bus_config(Path("/t/a b/bus")))

    @unittest.skipUnless(shutil.which("dbus-daemon") and shutil.which("dbus-send"), "needs dbus-daemon and dbus-send")
    def test_a_bus_under_a_folder_with_a_space_starts_and_answers(self):
        # A Unix socket path holds at most 107 bytes on Linux: under TMPDIR if it leaves room and can be written,
        # else under /tmp.
        tail = len("/nulavio bus ") + 8 + len("/run dir/bus")
        tmp = None
        for base in (b for b in (tempfile.gettempdir(), "/tmp") if len(os.fsencode(b)) + tail <= 107):
            try:
                tmp = tempfile.TemporaryDirectory(prefix="nulavio bus ", dir=base)
                break
            except OSError:
                continue
        if tmp is None:
            self.skipTest("no writable temporary folder short enough for a Unix socket path")
        self.addCleanup(tmp.cleanup)
        run = Path(tmp.name) / "run dir"
        run.mkdir(mode=0o700)
        socket = run / "bus"
        (run / "dbus.conf").write_text(harness.private_bus_config(socket))
        daemon = subprocess.Popen(
            ["dbus-daemon", f"--config-file={run / 'dbus.conf'}", "--nofork", "--nopidfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(daemon.wait, 10)
        self.addCleanup(daemon.terminate)
        self.assertTrue(harness.wait_until(socket.exists, timeout=10), "the private bus did not listen")
        asked = []

        def answers() -> bool:
            # The socket file exists from bind(); a connection is refused until listen(), so ask until it answers.
            # Each ask is short, so a bus that hangs is a failed ask within the wait, not an error after it.
            try:
                asked.append(subprocess.run(
                    ["dbus-send", f"--bus={harness.dbus_address(socket)}", "--print-reply", "--reply-timeout=2000",
                     "--dest=org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus.GetId"],
                    capture_output=True, text=True, timeout=3, check=False,
                ))  # fmt: skip
            except subprocess.TimeoutExpired as hung:
                asked.append(subprocess.CompletedProcess(hung.cmd, -1, "", f"dbus-send hung for {hung.timeout} s"))
            return asked[-1].returncode == 0

        self.assertTrue(harness.wait_until(answers, timeout=10), asked[-1].stderr)


if __name__ == "__main__":
    unittest.main()
