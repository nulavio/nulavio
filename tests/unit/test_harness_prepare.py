"""The integration harness reads the engine command back whole (#956, #1006).

`Session.prepare()` starts the engine from the line `nulavio run --dry-run` prints. It split that line on
whitespace, so under a TMPDIR with a space in it the profile path, and each bind operand of `--confined`, became
several arguments and every integration class failed in setUpClass. The launcher now prints the command quoted for a
POSIX shell (`shlex.join`); these check that the harness reads it with `shlex.split`.

It also read that output with `text=True`, whose universal newlines turn a carriage return into a line feed, so under
a TMPDIR with a CR in it the profile path came back as another path; and `Session._js` wrote a line feed raw into the
overlay's JS string, which split the `user_pref` line (#1006). These run the dry run as a real process, so the
capture is the one the harness makes.

The private D-Bus session bus failed the same way: its socket path went into a D-Bus address unescaped, and a space
is not allowed there, so `dbus-daemon` never listened and the `GeckoProfileSession` classes failed in setUpClass.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "lib"))
sys.path.insert(0, str(ROOT / "launcher"))

import harness  # noqa: E402
from nulavio_launcher import prefs  # noqa: E402

# Stands in for bin/nulavio: `run --dry-run` prints the command it is given, quoted as the launcher quotes it
# (`shlex.join`, then a line feed), and every other call prints nothing.
FAKE_LAUNCHER = """
import json, os, shlex, sys
if "--dry-run" in sys.argv:
    sys.stdout.buffer.write(os.fsencode(shlex.join(json.loads(os.environ["NULAVIO_FAKE_DRY_RUN"])) + "\\n"))
"""


def pref_string(literal: str) -> str:
    """A double-quoted string of a prefs file, read with the escapes the engine's prefs parser takes
    (modules/libpref/parser: \\\\, \\", \\', \\n, \\r, \\xNN, \\uNNNN)."""
    if not (literal.startswith('"') and literal.endswith('"')):
        raise ValueError(f"not a double-quoted string: {literal!r}")
    named = {"\\": "\\", '"': '"', "'": "'", "n": "\n", "r": "\r"}

    def one(match: re.Match) -> str:
        code = match.group(1)
        return named[code] if code in named else chr(int(code[1:], 16))

    return re.sub(r"\\(u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)", one, literal[1:-1])


class PrepareTest(unittest.TestCase):
    def session_in(self, prefix: str, downloads: Path | None = None) -> harness.Session:
        tmp = tempfile.TemporaryDirectory(prefix=prefix)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        session = object.__new__(harness.Session)  # no engine is started, and bin/nulavio is replaced below
        session.home = self.tmp / "home"
        session.env = {**os.environ, "NULAVIO_HOME": str(session.home)}
        session.downloads = downloads or self.tmp / "downloads"
        session.profile_name = "contrast"
        session.setup_args = ()
        session.run_args = ("--confined",)
        session.profile_dir.mkdir(parents=True)
        return session

    def prepare(self, session: harness.Session, command: list[str]) -> tuple[list[str], list[list[str]]]:
        """`session.prepare()`, with bin/nulavio replaced by FAKE_LAUNCHER in a real process: the harness captures its
        output as it captures the launcher's."""
        session.env["NULAVIO_FAKE_DRY_RUN"] = json.dumps(command)
        launcher, real_run, calls = str(harness.ROOT / "bin" / "nulavio"), subprocess.run, []

        def run(argv, *args, **kwargs):
            if argv[0] == launcher:
                calls.append(list(argv[1:]))
                argv = [sys.executable, "-I", "-c", FAKE_LAUNCHER, *argv[1:]]
            return real_run(argv, *args, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=run):
            return session.prepare(), calls

    def download_dir_in_overlay(self, session: harness.Session) -> str:
        """The download folder, as the engine reads it from the overlay's one `browser.download.dir` line. Read as
        bytes: read_text() would turn a raw carriage return into a line feed. The launcher's reader (`str.splitlines`,
        which also breaks at U+0085, U+2028 and U+2029) must read the same value, or the Guard would miss it."""
        overlay = (session.profile_dir / "user.js").read_bytes().decode()
        self.assertNotIn("\r", overlay, "a raw carriage return in the overlay")
        [line] = [line for line in overlay.split("\n") if line.startswith('user_pref("browser.download.dir", ')]
        self.assertTrue(line.endswith(");"), f"the line does not end where it should: {line!r}")
        value = pref_string(line[len('user_pref("browser.download.dir", ') : -len(");")])
        self.assertEqual(prefs.parse_user_prefs(overlay).get("browser.download.dir"), value)
        return value

    def assert_comes_back_whole(self, char: str, in_dry_run: bool = True) -> None:
        """`char` in the download folder, and with `in_dry_run` in the profile path and the engine path too (real
        paths, so `char` must be one the filesystem encoding can write). Build the download path from UTF-8 bytes so
        its file system representation can also be tested under ASCII."""
        tag = char if in_dry_run else ""
        downloads = f"/nonexistent/down{char}loads"
        session = self.session_in(f"nulavio harness{tag}prepare ", Path(os.fsdecode(downloads.encode("utf-8"))))
        profile = str(session.profile_dir)
        self.assertIn(tag, profile)
        command = ["/usr/bin/bwrap", "--bind", profile, profile, "--", f"/opt/a{tag}b/nulavio", "--profile", profile]
        got, _ = self.prepare(session, command)
        self.assertEqual(got, command)
        self.assertEqual(self.download_dir_in_overlay(session), downloads)

    def test_a_path_with_a_space_stays_one_argument(self):
        # The download folder holds what the JS string must escape (a quote, a backslash) and a space; prepare() never
        # creates it.
        session = self.session_in("nulavio harness prepare ", Path('/nonexistent/down "loads"\\x'))
        profile = str(session.profile_dir)
        command = ["/usr/bin/bwrap", "--bind", profile, profile, "--", "/opt/a b/nulavio", "--profile", profile]
        got, calls = self.prepare(session, command)
        self.assertEqual(got, command)
        self.assertEqual(calls[1], ["run", "--dry-run", "--profile", "contrast", "--confined"])
        # The overlay still reaches the profile, with the download folder whole and escaped for its JS string.
        overlay = (session.profile_dir / "user.js").read_text(encoding="utf-8")
        self.assertIn('user_pref("browser.download.dir", "/nonexistent/down \\"loads\\"\\\\x");\n', overlay)
        self.assertEqual(self.download_dir_in_overlay(session), '/nonexistent/down "loads"\\x')

    def test_a_carriage_return_in_a_path_comes_back_whole(self):
        # text=True read the dry run with universal newlines: the CR came back as a line feed (#1006).
        self.assert_comes_back_whole("\r")

    def test_a_line_feed_in_a_path_comes_back_whole(self):
        # _js wrote the line feed raw into the JS string, which split the overlay's line (#1006).
        self.assert_comes_back_whole("\n")

    def test_a_next_line_in_a_path_comes_back_whole(self):
        # U+0085 (NEL) is a C1 control: written raw, it split the line for the launcher's reader (OpenCodeReview on
        # #1009). Only in the download folder, which prepare() never creates: an ASCII filesystem encoding (LC_ALL=C
        # without UTF-8 mode) cannot write it in a real path (OpenCodeReview round 2 on #1009).
        self.assert_comes_back_whole("\x85", in_dry_run=False)

    def check_ascii_tmpdir(self):
        self.assertEqual(sys.getfilesystemencoding(), "ascii")
        session = harness.Session()
        self.addCleanup(session.cleanup)
        self.assertEqual(session.tmp.parent, Path(os.environ["TMPDIR"]))
        session.profile_dir.mkdir(parents=True)
        command = ["/opt/nulavio", "--profile", str(session.profile_dir)]
        got, _ = self.prepare(session, command)
        self.assertEqual(got, command)
        value = self.download_dir_in_overlay(session)
        self.assertEqual(value.encode("utf-8"), os.fsencode(session.downloads))
        self.assertTrue(Path(os.fsdecode(value.encode("utf-8"))).samefile(session.downloads))

    def test_utf8_download_path_under_an_ascii_filesystem_encoding(self):
        # Set the filesystem encoding at interpreter startup, independently of the unit suite's locale.
        with tempfile.TemporaryDirectory() as scratch:
            tmpdir = os.fsencode(scratch) + b'/t-\xc3\xa9 \xf0\x9f\x8c\x90"\\\r\n\xc2\x85\xe2\x80\xa8\xe2\x80\xa9'
            os.mkdir(tmpdir)
            done = subprocess.run(
                [sys.executable, "-I", "-X", "utf8=0", __file__, "PrepareTest.check_ascii_tmpdir"],
                env={**os.environ, "LC_ALL": "C", "TMPDIR": os.fsdecode(tmpdir)},
                capture_output=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(done.returncode, 0, done.stderr.decode("utf-8", errors="backslashreplace"))

    def test_download_path_with_invalid_utf8_bytes_is_rejected(self):
        session = self.session_in("nulavio harness ", Path(os.fsdecode(b"/nonexistent/down\xffloads")))
        user_js = session.profile_dir / "user.js"
        existing = b"// existing prefs\n"
        user_js.write_bytes(existing)
        with self.assertRaisesRegex(ValueError, r"browser\.download\.dir.*not valid UTF-8"):
            self.prepare(session, ["/opt/nulavio"])
        self.assertEqual(user_js.read_bytes(), existing)

    def test_js_escapes_every_control_character(self):
        js = harness.Session._js
        self.assertEqual(js("a\tb\x01c\x1f\x7fd\u2028e\u2029"), '"a\\u0009b\\u0001c\\u001f\\u007fd\\u2028e\\u2029"')
        self.assertEqual(js("a\x80b\x85c\x9fd\xa0"), '"a\\u0080b\\u0085c\\u009fd\xa0"')  # C1 too; NBSP is not one
        self.assertEqual(harness.Session._js("é ü"), '"é ü"')  # other text is written as it is, in UTF-8
        every = "".join(chr(c) for c in range(1, 0xA1)) + "\u2028\u2029é"
        written = harness.Session._js(every)
        self.assertFalse([c for c in written if ord(c) < 0x20 or 0x7F <= ord(c) < 0xA0 or ord(c) in (0x2028, 0x2029)], written)
        self.assertEqual(len(written.splitlines()), 1, written)
        self.assertEqual(pref_string(written), every)
        self.assertEqual((harness.Session._js(True), harness.Session._js(False), harness.Session._js(7)), ("true", "false", "7"))
        with self.assertRaises(ValueError):  # the prefs parser has no escape for NUL
            harness.Session._js("a\0b")

    def test_run_captured_keeps_carriage_returns_both_ways(self):
        echo = "import sys; data = sys.stdin.buffer.read(); sys.stdout.buffer.write(data); sys.stderr.buffer.write(data)"
        done = harness.run_captured([sys.executable, "-I", "-c", echo], env=dict(os.environ), timeout=30, input="a\rb\r\nc")
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "a\rb\r\nc", "a\rb\r\nc"))
        fail = "import sys; sys.stderr.write('no\\r'); sys.exit(3)"
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            harness.run_captured([sys.executable, "-I", "-c", fail], env=dict(os.environ), timeout=30, check=True)
        self.assertEqual((raised.exception.returncode, raised.exception.stderr), (3, "no\r"))

    def test_engine_command_reads_quotes_as_a_shell_would(self):
        self.assertEqual(harness.engine_command("/e --profile '/t/a b' 'it'\"'\"'s'\n"), ["/e", "--profile", "/t/a b", "it's"])
        self.assertEqual(harness.engine_command("/e --profile /t/plain\n"), ["/e", "--profile", "/t/plain"])
        self.assertEqual(harness.engine_command("/e --profile '/t/a\rb'\n"), ["/e", "--profile", "/t/a\rb"])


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
