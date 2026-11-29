"""The KeePassXC native-messaging step presses Connect again when the association dialog does not come (#498), and
waits for the extension to store its key before it opens the popup again (#815)."""

from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("kpx_spike", ROOT / "scripts" / "research" / "keepassxc_native_messaging_spike.py")
spike = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(spike)

NOT_CONFIGURED = {"text": "Not configured", "buttons": [{"id": "c", "text": "Connect"}]}


def instant_wait(predicate, timeout=0.0, interval=0.0):
    return predicate()


def polling_wait(predicate, timeout=0.0, interval=0.0):
    """harness.wait_until without the clock: up to ten reads."""
    for _ in range(10):
        value = predicate()
        if value:
            return value
    return predicate()


class ConnectUntilDialogTest(unittest.TestCase):
    def run_flow(self, dialog_after_press: int | None, popups=None, attempts: int = 4, answered_before: int = 0):
        """Dialog opens on the Nth press of Connect (None: never); `answered_before` dialogs were answered earlier."""
        presses = []
        popups = list(popups or [])

        def open_popup():
            return popups.pop(0) if popups else NOT_CONFIGURED

        def press(state):
            if not any("connect" in b["text"].lower() for b in state["buttons"]):
                return False
            presses.append(1)
            return True

        def seen():
            opened = dialog_after_press is not None and len(presses) >= dialog_after_press
            return answered_before + (1 if opened else 0)

        with mock.patch.object(spike.harness, "wait_until", instant_wait):
            return spike.connect_until_dialog(open_popup, press, seen, attempts=attempts, wait=0), len(presses)

    def test_first_press_is_enough(self):
        result, presses = self.run_flow(1)
        self.assertEqual((result["answered"], result["attempts"], presses), (True, 1, 1))

    def test_lost_press_is_repeated(self):
        result, presses = self.run_flow(3)
        self.assertEqual((result["answered"], result["attempts"], presses), (True, 3, 3))
        self.assertIn("no dialog", result["log"][0])

    def test_popup_without_connect_button_is_reopened(self):
        bare = {"text": "Checking", "buttons": []}
        result, presses = self.run_flow(1, popups=[bare, bare])
        self.assertEqual((result["answered"], result["attempts"], presses), (True, 3, 1))
        self.assertIn("no Connect button", result["log"][0])

    def test_dialog_answered_earlier_does_not_satisfy_a_later_press(self):
        result, presses = self.run_flow(None, attempts=3, answered_before=1)
        self.assertEqual((result["answered"], result["attempts"], presses), (False, 3, 3))

    def test_gives_up_and_says_so(self):
        result, presses = self.run_flow(None, attempts=3)
        self.assertEqual((result["answered"], result["attempts"], presses), (False, 3, 3))


class SettlePopupTest(unittest.TestCase):
    def settle(self, states, max_reloads=4):
        states = list(states)
        log = []
        with mock.patch.object(spike.time, "sleep", lambda s: None):
            result = spike.settle_popup(
                lambda: states.pop(0), lambda i: log.append(("reload", i)), lambda: log.append("close"), max_reloads=max_reloads
            )
        return result, log

    def test_reload_is_pressed_until_connect_shows(self):
        cannot = {"text": "Cannot connect to KeePassXC", "buttons": [{"id": "reload-status-button", "text": "Reload"}]}
        result, log = self.settle([cannot, cannot, NOT_CONFIGURED])
        self.assertEqual(result["reloads"], 2)
        self.assertEqual(result["buttons"], NOT_CONFIGURED["buttons"])
        self.assertEqual(log, [("reload", "reload-status-button"), "close"] * 2)

    def test_stops_at_the_limit(self):
        cannot = {"text": "Cannot connect", "buttons": [{"id": "reload-status-button", "text": "Reload"}]}
        result, _ = self.settle([cannot] * 3, max_reloads=2)
        self.assertEqual(result["reloads"], 2)

    def test_connected_popup_is_left_alone(self):
        result, log = self.settle([{"text": "Nulavio is connected", "buttons": []}])
        self.assertEqual((result["reloads"], log), (0, []))


class WatcherTest(unittest.TestCase):
    def test_dialog_renamed_after_opening_is_still_answered(self):
        watcher = spike.DialogWatcher({})
        calls = []
        rounds = iter([{"7": "KeePassXC"}, {"7": "KeePassXC - Association"}, {"7": "KeePassXC - Association"}])

        def windows():
            try:
                return next(rounds)
            except StopIteration:
                watcher.stop.set()
                return {}

        watcher.query = windows
        with (
            mock.patch.object(spike, "run", lambda cmd, **kw: calls.append(cmd)),
            mock.patch.object(spike.time, "sleep", lambda s: None),
        ):
            watcher.run()
        self.assertEqual(len(watcher.actions), 1)
        self.assertEqual(watcher.titles, {"KeePassXC", "KeePassXC - Association"})

    def test_answered_window_renamed_again_is_not_answered_twice(self):
        watcher = spike.DialogWatcher({})
        rounds = iter([{"7": "KeePassXC - Association"}, {"7": "KeePassXC - Associate key"}, {"7": "KeePassXC - Associate key"}])

        def windows():
            try:
                return next(rounds)
            except StopIteration:
                watcher.stop.set()
                return {}

        watcher.query = windows
        with (
            mock.patch.object(spike, "run", lambda cmd, **kw: None),
            mock.patch.object(spike.time, "sleep", lambda s: None),
        ):
            watcher.run()
        self.assertEqual(len(watcher.actions), 1)

    def test_dialog_that_stays_open_is_reported(self):
        watcher = spike.DialogWatcher({})
        reads = []

        def windows():
            reads.append(1)
            if len(reads) > 3:
                watcher.stop.set()
            return {"7": "KeePassXC - Association"}

        watcher.query = windows
        with (
            mock.patch.object(spike, "run", lambda cmd, **kw: None),
            mock.patch.object(spike.time, "sleep", lambda s: None),
            mock.patch.object(spike.harness, "wait_until", instant_wait),
        ):
            watcher.run()
        self.assertEqual(watcher.actions, ["association dialog 'KeePassXC - Association': named key and confirmed, stayed open"])
        self.assertTrue(any("still open" in line for line in watcher.timeline), watcher.timeline)

    def test_dialog_is_pictured_after_the_name_and_before_it_is_confirmed(self):
        watcher = spike.DialogWatcher({})
        order = []
        rounds = iter([{"7": "KeePassXC - New key association request"}, {}])

        def windows():
            try:
                return next(rounds)
            except StopIteration:
                watcher.stop.set()
                return {}

        watcher.query = windows
        watcher.screenshot = lambda label: order.append(f"screenshot {label}")
        with (
            mock.patch.object(spike, "run", lambda cmd, **kw: order.append(f"{cmd[1]} {cmd[-1]}")),
            mock.patch.object(spike.time, "sleep", lambda s: None),
        ):
            watcher.run()
        self.assertEqual(order, ["windowfocus 7", f"type {spike.KEY_NAME}", "screenshot association-dialog", "key Return"])
        self.assertEqual(
            watcher.actions, ["association dialog 'KeePassXC - New key association request': named key and confirmed"]
        )


class WaitUntilStoredTest(unittest.TestCase):
    def wait(self, reads):
        reads = list(reads)

        def read_keys():
            return reads.pop(0) if len(reads) > 1 else reads[0]

        with mock.patch.object(spike.harness, "wait_until", polling_wait):
            return spike.wait_until_stored(read_keys)

    def test_the_named_key_ends_the_wait(self):
        result = self.wait([[], ["laptop"], ["laptop", spike.KEY_NAME]])
        self.assertEqual(result, {"stored": True, "keys": ["laptop", spike.KEY_NAME]})

    def test_a_key_under_no_database_hash_is_not_this_association(self):
        result = self.wait([[f"{spike.KEY_NAME} (under no database hash)"]])
        self.assertFalse(result["stored"])

    def test_another_key_is_not_this_association(self):
        result = self.wait([["laptop"]])
        self.assertEqual(result, {"stored": False, "keys": ["laptop"]})


class ScreenshotTest(unittest.TestCase):
    def test_no_display_gives_no_picture(self):
        self.assertIsNone(spike.x_screenshot(":815-no-such-display"))


class RoundOneReviewTest(unittest.TestCase):
    """The findings of the first review of #1012: each test fails on its head d54a0508."""

    def test_a_dialog_counts_as_taken_while_it_is_being_confirmed(self):
        # The Connect loop counts dialogs from the moment the watcher takes one, so a dialog that is slow to close
        # does not make it open another popup while the association is in flight.
        watcher = spike.DialogWatcher({})
        seen = []
        rounds = iter([{"7": "KeePassXC - New key association request"}])

        def query():
            try:
                return next(rounds)
            except StopIteration:
                watcher.stop.set()
                return {}

        def confirm(wid, keys, label):
            seen.append((watcher.dialogs_taken(), len(watcher.actions)))
            return "closed"

        watcher.query = query
        watcher.confirm = confirm
        with mock.patch.object(spike.time, "sleep", lambda s: None):
            watcher.run()
        self.assertEqual(seen, [(1, 0)])
        self.assertEqual(watcher.dialogs_taken(), 1)

    def test_no_reload_is_pressed_after_the_deadline(self):
        cannot = {"text": "Cannot connect", "buttons": [{"id": "reload-status-button", "text": "Reload"}]}
        states = [cannot, cannot]
        result = spike.settle_popup(lambda: states.pop(0), lambda i: None, lambda: None, deadline=time.monotonic() - 1)
        self.assertEqual(result["reloads"], 0)

    def steps(self, **changes):
        steps = {
            "association_stored": {"stored": True, "keys": [spike.KEY_NAME]},
            "popup_after_association": {"text": f"is connected ... identifier: {spike.KEY_NAME}", "buttons": []},
            "autofill": {"username_filled": True, "password_filled": True},
        }
        steps.update(changes)
        return steps

    def test_the_verdict_needs_the_stored_key_the_connected_popup_and_autofill(self):
        self.assertTrue(spike.passed(self.steps()))
        self.assertFalse(spike.passed(self.steps(association_stored={"stored": False, "keys": ["error: x"]})))
        self.assertFalse(spike.passed(self.steps(popup_after_association={"text": "Cannot connect", "buttons": []})))
        self.assertFalse(spike.passed(self.steps(popup_after_association={"text": "is connected ... laptop"})))
        self.assertFalse(spike.passed(self.steps(autofill={"username_filled": True, "password_filled": False})))
        self.assertFalse(spike.passed({"autofill": {"username_filled": True, "password_filled": True}}))

    def run_main(self, diagnostics=None):
        """main() with a fixture server that fails at once: returns (exception raised, report.json or None)."""

        class Server:
            port = 1

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def url(self, path):
                raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as tmp:
            artifacts = Path(tmp) / "artifacts"
            env = {k: v for k, v in os.environ.items() if k not in ("XDG_RUNTIME_DIR", "NULAVIO_TEST_ENGINE_LOG")}
            patches = [
                mock.patch.object(spike.harness, "FixtureServer", Server),
                mock.patch.object(sys, "argv", ["spike", "--artifacts", str(artifacts)]),
                mock.patch.object(spike.tempfile, "tempdir", tmp),
                mock.patch.dict(os.environ, env, clear=True),
            ]
            if diagnostics:
                patches.append(mock.patch.object(spike, "diagnostics", diagnostics))
            for patch in patches:
                patch.start()
            try:
                with self.assertRaises(Exception) as raised:
                    spike.main()
            finally:
                for patch in reversed(patches):
                    patch.stop()
            path = artifacts / "report.json"
            return raised.exception, (json.loads(path.read_text()) if path.exists() else None)

    def test_an_exception_still_writes_the_report(self):
        error, report = self.run_main()
        self.assertIsInstance(error, RuntimeError)
        self.assertIsNotNone(report)
        self.assertIn("boom", report["error"])
        self.assertIn("diagnostics_at_failure", report)

    def test_a_failing_diagnostic_probe_does_not_replace_the_failure_or_stop_the_teardown(self):
        def broken(runtime, work):
            raise OSError("log unreadable")

        error, report = self.run_main(broken)
        self.assertIsInstance(error, RuntimeError)
        self.assertIn("log unreadable", report["diagnostics_at_failure"]["error"])

    def test_a_picture_that_cannot_be_written_does_not_stop_the_step(self):
        notes = []
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(spike, "x_screenshot", lambda display: b"png"):
            spike.save_x_screenshot(":99", Path(tmp) / "missing" / "x-association-dialog.png", notes.append)
        self.assertEqual(len(notes), 1)
        self.assertIn("x-association-dialog.png failed", notes[0])

    def test_stopping_the_watcher_waits_for_the_dialog_it_is_confirming(self):
        watcher = spike.DialogWatcher({})
        release = threading.Event()
        rounds = iter([{"7": "KeePassXC - New key association request"}])
        watcher.query = lambda: next(rounds, {})

        def confirm(wid, keys, label):
            release.wait(5)
            return "closed"

        watcher.confirm = confirm
        watcher.start()
        self.assertTrue(spike.harness.wait_until(lambda: watcher.dialogs_taken() == 1, timeout=5, interval=0.05))
        threading.Timer(0.3, release.set).start()
        report = spike.stop_watcher(watcher)
        self.assertFalse(watcher.is_alive())
        self.assertEqual(len(report["dialog_actions"]), 1)

    def test_a_display_that_cannot_be_asked_is_not_a_closed_dialog(self):
        def xdotool(stderr, returncode=1):
            return lambda cmd, **kw: subprocess.CompletedProcess(cmd, returncode, stdout="", stderr=stderr)

        watcher = spike.DialogWatcher({})
        with mock.patch.object(spike, "run", xdotool("Error: Can't open display: :99\n")):
            self.assertIsNone(watcher.query())
        with mock.patch.object(spike, "run", xdotool("")):
            self.assertEqual(watcher.query(), {})  # a search that finds nothing
        watcher.query = lambda: None
        with (
            mock.patch.object(spike, "run", lambda cmd, **kw: None),
            mock.patch.object(spike.harness, "wait_until", instant_wait),
        ):
            self.assertEqual(watcher.confirm("7", ["Return"], "access-dialog"), "outcome unknown")
        self.assertIn("could not be asked", watcher.timeline[-1])

    def test_a_window_shown_again_is_noted_and_its_next_disappearance_too(self):
        watcher = spike.DialogWatcher({})
        rounds = iter([{"5": "KeePassXC"}, {}, {"5": "KeePassXC"}, {}])

        def query():
            try:
                return next(rounds)
            except StopIteration:
                watcher.stop.set()
                return {}

        watcher.query = query
        with mock.patch.object(spike.time, "sleep", lambda s: None):
            watcher.run()
        events = [line.split("s ", 1)[1] for line in watcher.timeline]
        self.assertEqual(events, ["window 5 'KeePassXC'", "window 5 gone", "window 5 back as 'KeePassXC'", "window 5 gone"])

    def test_each_picture_gives_its_image_back_to_xlib(self):
        calls = []
        keep = []

        class Fn:
            def __init__(self, impl):
                self.impl, self.argtypes, self.restype = impl, None, None

            def __call__(self, *args):
                return self.impl(self, *args)

        def get_image(fn, *args):
            pixels = ctypes.create_string_buffer(b"\x10\x20\x30\x00" * 2)
            image = fn.restype._type_(width=2, height=1, bytes_per_line=8, bpp=32, data=ctypes.cast(pixels, ctypes.c_void_p))
            keep.append(pixels)
            return ctypes.pointer(image)

        class X11:
            XOpenDisplay = Fn(lambda fn, name: 1)
            XDefaultRootWindow = Fn(lambda fn, dpy: 0)
            XGetImage = Fn(get_image)
            XDestroyImage = Fn(lambda fn, image: calls.append("destroy"))
            XCloseDisplay = Fn(lambda fn, dpy: calls.append("close"))

        with mock.patch("ctypes.CDLL", lambda name: X11):
            png = spike.x_screenshot(":99")
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertEqual(calls, ["destroy", "close"])

    def test_each_storage_read_closes_its_connection(self):
        self.assertRegex(spike.STORED_KEYS, r"finally \{\s*db\?\.close\?\.\(\);")


if __name__ == "__main__":
    unittest.main()
