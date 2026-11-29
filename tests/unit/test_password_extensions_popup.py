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
            text, _title, elements, _shot, stopped = test.read_popup("moz-extension://x/popup.html")
        self.assertEqual((text, elements, test.m.opened), ("popup text", 12, 2))
        self.assertEqual(stopped, 1)


if __name__ == "__main__":
    unittest.main()
