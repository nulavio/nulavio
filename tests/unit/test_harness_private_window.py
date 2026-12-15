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
        self.closed: list[str] = []  # browsing context ids of the windows a script closed
        self.no_current = False  # the tab Marionette was in has closed: WebDriver:GetWindowHandle fails
        self.close_fails = False  # the script that closes a window fails

    def send(self, name, params=None):
        assert name == "WebDriver:GetWindowHandle", name
        if self.no_current:
            raise MarionetteError({"error": "no such window", "message": "Browsing context has been discarded"})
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
        if ".close()" in script:  # before the next one: it names the window by its browsing context id too
            assert "getEnumerator('navigator:browser')" in script and "browsingContext.id" in script, script
            if self.close_fails:
                raise MarionetteError({"error": "javascript error", "message": "the close failed"})
            self.closed.append(args[0])
            return None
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
        self.assertEqual(m.closed, [])  # the window it returns stays open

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
        self.assertEqual(m.closed, ["7"])  # and the window it opened is closed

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
                self.assertEqual(m.closed, ["7"])

    def test_no_handle_for_the_window_fails_the_test(self):
        m = FakeMarionette()
        m.order.remove("new")
        with self.assertRaisesRegex(AssertionError, "no handle for the private window 7"):
            harness.open_private_window(m, timeout=0.3)
        self.assertEqual(m.current, "main")
        self.assertEqual(m.closed, ["7"])

    def test_a_failure_in_the_window_s_script_fails_the_test(self):
        m = FakeMarionette()
        m.execute_async = lambda script, args: {"error": "Error: the private window never finished starting"}
        with self.assertRaisesRegex(AssertionError, "never finished starting"):
            harness.open_private_window(m, timeout=0.3)
        self.assertEqual(m.context, "content")
        self.assertEqual(m.closed, [])  # no id came back: the script closes its window itself (below)

    def test_the_opening_script_closes_its_window_when_it_fails(self):
        """The fake cannot run it: this checks the script's text, and a build runs it."""
        script = harness.OPEN_PRIVATE_WINDOW
        self.assertRegex(script, r"\} catch \((\w+)\) \{ win\.close\(\); throw \1; \} finally \{")

    def test_a_failure_in_the_cleanup_does_not_hide_the_failure(self):
        m = FakeMarionette()
        m.windows["7"]["private"] = False
        m.close_fails = True
        with self.assertRaisesRegex(AssertionError, "not private"):
            harness.open_private_window(m, timeout=0.3)
        self.assertEqual(m.current, "main")

    def test_a_lost_connection_in_the_cleanup_does_not_hide_the_failure(self):
        m = FakeMarionette()
        m.windows["7"]["private"] = False

        def lost(*_args):
            raise ConnectionError("Marionette closed the connection")

        # The helper's own steps run; once they fail, the cleanup meets a lost connection.
        original = harness._ready_private_window

        def ready_then_lose(*args):
            try:
                return original(*args)
            finally:
                m.switch_to = m.chrome = lost

        harness._ready_private_window = ready_then_lose
        try:
            with self.assertRaisesRegex(AssertionError, "not private"):
                harness.open_private_window(m, timeout=0.3)
        finally:
            harness._ready_private_window = original

    def test_a_failure_to_switch_back_still_closes_the_window(self):
        m = FakeMarionette()
        m.windows["7"]["private"] = False
        real = m.switch_to

        def switch_to(handle):
            if handle == "main":
                raise MarionetteError({"error": "no such window", "message": "Browsing context has been discarded"})
            real(handle)

        m.switch_to = switch_to
        with self.assertRaisesRegex(AssertionError, "not private"):
            harness.open_private_window(m, timeout=0.3)
        self.assertEqual(m.current, "other")  # its start tab gone: a tab of another window, not the one it closes
        self.assertEqual(m.closed, ["7"])

    def test_from_a_tab_that_has_closed(self):
        """#1364 test_search 18 may open one from a tab it closed: GetWindowHandle fails, the chrome window remains."""
        m = FakeMarionette()
        m.no_current = True
        self.assertEqual(harness.open_private_window(m, timeout=0.3), "new")
        self.assertEqual(m.closed, [])
        m = FakeMarionette()
        m.no_current = True
        m.windows["7"]["url"] = "http://127.0.0.1/"
        with self.assertRaisesRegex(AssertionError, "about:privatebrowsing"):
            harness.open_private_window(m, timeout=0.3)
        self.assertEqual(m.current, "main")  # not its start tab, which is gone, but a tab outside the closed window
        self.assertEqual(m.closed, ["7"])


if __name__ == "__main__":
    unittest.main()
