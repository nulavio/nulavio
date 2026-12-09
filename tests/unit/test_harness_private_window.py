"""`harness.open_private_window` returns the private window it opened, once ready (#873, #1364).

A fake Marionette stands in for the engine: each handle is a tab in a window with a browsing context id, and the
helper's scripts are answered from that window's state. Whether the scripts themselves are right is for the
integration modules that use the helper to show on a build.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "lib"))

import harness  # noqa: E402
from marionette import MarionetteError  # noqa: E402


class FakeMarionette:
    """Tabs by handle; per window: its browsing context id, whether it is ready and private, and its tab's address."""

    def __init__(self, opened: str = "7"):
        self.windows = {
            "1": {"ready": True, "private": False, "url": "about:blank"},
            # A window that opened at the same time, private and ready too: the wrong one to take.
            "5": {"ready": True, "private": True, "url": "about:privatebrowsing"},
            opened: {"ready": True, "private": True, "url": "about:privatebrowsing"},
        }
        self.tabs = {"main": "1", "other": "5", "new": opened}
        self.order = ["main", "other", "new"]  # what WebDriver:GetWindowHandles lists
        self.opened = opened
        self.current = "main"
        self.context = "content"
        self.gone: set[str] = set()  # handles listed but closed by the time the helper switches to them
        self.broken: set[str] = set()  # handles that fail with another error

    def send(self, name, params=None):
        assert name == "WebDriver:GetWindowHandle", name
        return {"value": self.current}

    def set_context(self, context):
        self.context = context

    def execute_async(self, script, args):
        assert self.context == "chrome"
        assert "OpenBrowserWindow({private: true})" in script
        return {"ok": self.opened}

    def window_handles(self):
        return list(self.order)

    def switch_to(self, handle):
        if handle in self.gone:
            raise MarionetteError({"error": "no such window", "message": "Browsing context has been discarded"})
        if handle in self.broken:
            raise MarionetteError({"error": "unknown error", "message": "something else"})
        self.current = handle

    def window(self):
        return self.windows[self.tabs[self.current]]

    def chrome(self, script, args=None):
        if "browsingContext.id" in script:
            return self.tabs[self.current] == args[0]
        if "delayedStartupFinished" in script:
            return self.window()["ready"]
        if "isWindowPrivate" in script:
            return self.window()["private"]
        raise AssertionError(f"unexpected script: {script}")

    def current_url(self):
        return self.window()["url"]


class OpenPrivateWindowTest(unittest.TestCase):
    def test_the_handle_is_the_opened_windows_not_another_new_one(self):
        m = FakeMarionette()
        self.assertEqual(harness.open_private_window(m, timeout=0.3), "new")
        self.assertEqual(m.current, "new")
        self.assertEqual(m.context, "content")

    def test_a_tab_that_closed_meanwhile_is_passed_over(self):
        m = FakeMarionette()
        m.gone.add("other")
        self.assertEqual(harness.open_private_window(m, timeout=0.3), "new")

    def test_another_error_is_not_passed_over(self):
        m = FakeMarionette()
        m.broken.add("other")
        with self.assertRaisesRegex(MarionetteError, "something else"):
            harness.open_private_window(m, timeout=0.3)
        self.assertEqual(m.current, "main")  # back where it started

    def test_a_window_that_is_not_ready_private_or_on_its_start_page_fails_the_test(self):
        for change, said in (
            ({"ready": False}, "never started"),
            ({"private": False}, "not private"),
            ({"url": "http://127.0.0.1/"}, "about:privatebrowsing"),
        ):
            with self.subTest(change=change):
                m = FakeMarionette()
                m.windows["7"].update(change)
                with self.assertRaisesRegex(AssertionError, said):
                    harness.open_private_window(m, timeout=0.3)
                self.assertEqual(m.current, "main")

    def test_no_handle_for_the_window_fails_the_test(self):
        m = FakeMarionette()
        m.order.remove("new")
        with self.assertRaisesRegex(AssertionError, "no handle for the private window 7"):
            harness.open_private_window(m, timeout=0.3)
        self.assertEqual(m.current, "main")

    def test_a_failure_in_the_window_s_script_fails_the_test(self):
        m = FakeMarionette()
        m.execute_async = lambda script, args: {"error": "Error: the private window never finished starting"}
        with self.assertRaisesRegex(AssertionError, "never finished starting"):
            harness.open_private_window(m, timeout=0.3)
        self.assertEqual(m.context, "content")


if __name__ == "__main__":
    unittest.main()
