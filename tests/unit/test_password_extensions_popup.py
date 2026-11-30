"""The password-manager smoke test keeps what a popup went through when its tab is discarded and opened again (#815)."""

from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "launcher"))
sys.path.insert(0, str(ROOT / "tests" / "lib"))
import harness  # noqa: E402  (the module below imports this same one)


def load_pwext(name: str = "pwext"):
    """The integration module, loaded for its methods. Its skip decorator asks harness.engine_available(), which runs
    `<engine> --version` when an engine is found: a unit run starts no browser binary (#1015, point 8)."""
    spec = importlib.util.spec_from_file_location(name, ROOT / "tests" / "integration" / "test_password_extensions.py")
    module = importlib.util.module_from_spec(spec)
    with mock.patch.object(harness, "engine_available", lambda: False):
        spec.loader.exec_module(module)
    return module


pwext = load_pwext()


def error(message: str) -> pwext.MarionetteError:
    return pwext.MarionetteError({"error": "javascript error", "message": message})


class FakeMarionette:
    """A popup whose first tab has one element count stopped by Firefox, then is discarded; the second tab draws."""

    def __init__(self):
        self.tabs, self.opened, self.counts = ["main"], 0, 0

    def new_tab(self):
        self.opened += 1
        self.tabs.append(f"tab{self.opened}")
        return self.tabs[-1]

    def switch_to(self, handle):
        self.current = handle

    def navigate(self, url):
        pass

    def execute(self, script):
        if self.opened == 1:
            self.counts += 1
            if self.counts == 1:
                raise error(f"Component returned failure code: 0x8007000e ({pwext.SCRIPT_STOPPED})")
            raise error("BrowsingContext has been discarded")
        return 12 if script == pwext.BODY_COUNT else "popup text"

    def title(self):
        return "Popup"

    def screenshot_png(self):
        return b"png"

    def window_handles(self):
        return list(self.tabs)

    def send(self, command):
        self.tabs.remove(self.current)


def polling_wait(predicate, timeout=0.0, interval=0.0):
    for _ in range(5):
        value = predicate()
        if value:
            return value
    return predicate()


class ReadPopupTest(unittest.TestCase):
    def test_counts_stopped_in_a_discarded_tab_are_kept(self):
        test = pwext.PasswordExtensionSmokeTest("test_proton_pass")
        test.m = FakeMarionette()
        with mock.patch.object(pwext.harness, "wait_until", polling_wait), mock.patch.object(pwext.time, "sleep", lambda s: None):
            stopped = []
            text, _title, elements, _shot = test.read_popup("moz-extension://x/popup.html", stopped)
        self.assertEqual((text, elements, test.m.opened), ("popup text", 12, 2))
        self.assertEqual(len(stopped), 1)

    def test_counts_stopped_are_in_the_evidence_when_the_popup_fails(self):
        # Round 2 of #1012: a popup whose counts keep stopping fails on the read after the wait, with Marionette's
        # error, and the evidence still has the counts that were stopped.
        class Stuck(FakeMarionette):
            def execute(self, script):
                raise error(f"Component returned failure code: 0x8007000e ({pwext.SCRIPT_STOPPED})")

            def install_addon(self, path, temporary=False):
                return "x@example.org"

        test = pwext.PasswordExtensionSmokeTest("test_proton_pass")
        test.m = Stuck()
        test.lock = {"proton-pass": mock.Mock(id="x@example.org")}
        test.session = mock.Mock(home="/nonexistent")
        test.evidence = {}
        info = {"active": True, "signedState": 2, "popup": "moz-extension://x/popup.html", "version": "1.0"}
        with (
            mock.patch.object(pwext.harness, "wait_until", polling_wait),
            mock.patch.object(pwext.time, "sleep", lambda s: None),
            mock.patch.object(pwext.extensions, "fetch", lambda entry: "/nonexistent.xpi"),
            mock.patch.object(test, "popup_info", lambda ext_id: info),
            mock.patch.dict(os.environ),  # check_provider sets and pops NULAVIO_HOME (#1015, point 9)
            self.assertRaises(pwext.MarionetteError),
        ):
            test.check_provider("proton-pass")
        evidence = test.evidence["proton-pass"]
        self.assertEqual(evidence["popup_counts_stopped"], 6)  # the wait's reads, none of them drawn
        self.assertIn(pwext.SCRIPT_STOPPED, evidence["popup_error"])


class UnitHygieneTest(unittest.TestCase):
    """#1015, points 8 and 9: this file starts no process and leaves os.environ as it found it."""

    def test_loading_the_module_starts_no_engine_even_when_one_is_found(self):
        started = []

        def run(cmd, **kwargs):
            started.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="Mozilla Firefox 161.0\n", stderr="")

        # An engine file of the test's own, so the interpreter's path (a Snap's, say) plays no part (round 1 of #1030).
        with tempfile.TemporaryDirectory() as tmp:
            engine = Path(tmp) / "nulavio"
            engine.write_bytes(b"\x7fELF")  # not a script: engine discovery takes it as a binary
            engine.chmod(0o755)
            with mock.patch.dict(os.environ, {"NULAVIO_ENGINE": str(engine)}), mock.patch("subprocess.run", run):
                self.assertTrue(harness.engine_available())  # the engine is found, and asked for its version
                self.assertEqual(started, [[str(engine.resolve()), "--version"]])
                load_pwext("pwext_again")
        self.assertEqual(len(started), 1, started)

    def test_the_popup_tests_leave_the_environment_as_they_found_it(self):
        with mock.patch.dict(os.environ, {"NULAVIO_HOME": "/inherited"}):
            before = dict(os.environ)
            with mock.patch("subprocess.Popen", side_effect=AssertionError("a process was started")):
                result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(
                    unittest.defaultTestLoader.loadTestsFromTestCase(ReadPopupTest)
                )
            self.assertTrue(result.wasSuccessful(), result.failures + result.errors)
            self.assertEqual(dict(os.environ), before)


if __name__ == "__main__":
    unittest.main()
