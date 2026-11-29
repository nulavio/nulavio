"""The password-manager smoke test keeps what a popup went through when its tab is discarded and opened again (#815)."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "launcher"))
SPEC = importlib.util.spec_from_file_location("pwext", ROOT / "tests" / "integration" / "test_password_extensions.py")
pwext = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pwext)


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
            self.assertRaises(pwext.MarionetteError),
        ):
            test.check_provider("proton-pass")
        evidence = test.evidence["proton-pass"]
        self.assertEqual(evidence["popup_counts_stopped"], 6)  # the wait's reads, none of them drawn
        self.assertIn(pwext.SCRIPT_STOPPED, evidence["popup_error"])


if __name__ == "__main__":
    unittest.main()
