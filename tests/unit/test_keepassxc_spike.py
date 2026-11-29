"""The KeePassXC native-messaging step presses Connect again when the association dialog does not come (#498), and
waits for the extension to store its key before it opens the popup again (#815)."""

from __future__ import annotations

import contextlib
import ctypes
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import typing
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

    def test_nothing_runs_between_the_name_and_return(self):
        # Round 3 of #1012: the main thread waits for the stored key from the moment the dialog is taken, so a picture
        # of the screen taken before Return (up to its 30 s timeout) spent that wait's time. The dialog is confirmed
        # without one; the screen is still pictured at a failure.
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
        self.assertEqual(order, ["windowfocus 7", f"type {spike.KEY_NAME}", "key Return"])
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

        def confirm(wid, keys):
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

    def run_main(self, diagnostics=None, server=None, extra=(), prepare=None):
        """main() with a fixture server that fails at once: returns (exception raised, report.json or None).
        `server` replaces that server, `extra` adds patches (callables given the temporary folder) and `prepare(artifacts)`
        runs before main()."""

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
            if prepare:
                prepare(artifacts)
            env = {k: v for k, v in os.environ.items() if k not in ("XDG_RUNTIME_DIR", "NULAVIO_TEST_ENGINE_LOG")}
            env["HOME"] = tmp  # the native-messaging manifest goes in the temporary folder
            patches = [
                mock.patch.object(spike.harness, "FixtureServer", server or Server),
                mock.patch.object(sys, "argv", ["spike", "--artifacts", str(artifacts)]),
                mock.patch.object(spike.tempfile, "tempdir", tmp),
                mock.patch.dict(os.environ, env, clear=True),
            ] + [make(tmp) for make in extra]
            if diagnostics:
                patches.append(mock.patch.object(spike, "diagnostics", diagnostics))
            for patch in patches:
                patch.start()
            self.printed = io.StringIO()  # main() prints the report too
            try:
                with self.assertRaises(Exception) as raised, contextlib.redirect_stdout(self.printed):
                    spike.main()
            finally:
                for patch in reversed(patches):
                    patch.stop()
            path = artifacts / "report.json"
            return raised.exception, (json.loads(path.read_text()) if path.is_file() else None)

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
        # Round 2: the picture is taken and written in a process of its own; a write that fails ends that process.
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(spike, "x_screenshot", lambda display: b"png"),
            self.assertRaises(OSError),
        ):
            spike.capture_x_screen(":99", Path(tmp) / "missing" / "x-at-failure.png")
        notes = []
        failing = [sys.executable, "-c", "import sys; sys.exit('No such file or directory')"]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(spike, "screenshot_command", lambda d, p: failing):
            spike.save_x_screenshot(":99", Path(tmp) / "missing" / "x-at-failure.png", notes.append)
        self.assertEqual(len(notes), 1)
        self.assertIn("x-at-failure.png failed", notes[0])

    def test_stopping_the_watcher_waits_for_the_dialog_it_is_confirming(self):
        watcher = spike.DialogWatcher({})
        release = threading.Event()
        rounds = iter([{"7": "KeePassXC - New key association request"}])
        watcher.query = lambda: next(rounds, {})

        def confirm(wid, keys):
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
            self.assertEqual(watcher.confirm("7", ["Return"]), "outcome unknown")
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


class FakeProcess:
    """A process of main() that is never started: it records how it was stopped."""

    stopped: typing.ClassVar[list[str]] = []

    def __init__(self, cmd, **kwargs):
        self.name = cmd[0]
        self.stdin = mock.Mock()

    def terminate(self):
        FakeProcess.stopped.append(self.name)

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


class RoundTwoReviewTest(unittest.TestCase):
    """The findings of the second review of #1012: each test fails on its head a8fa9d23."""

    run_main = RoundOneReviewTest.run_main

    def test_ci_refuses_what_the_step_before_left_at_the_keepassxc_folder(self):
        text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        line = next(line.strip() for line in text.splitlines() if "mkdir" in line and "artifacts/keepassxc" in line)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "runner-folder"
            target.mkdir()
            target.chmod(0o755)  # whatever the umask the suite runs under
            (Path(tmp) / "artifacts").mkdir()
            (Path(tmp) / "artifacts" / "keepassxc").symlink_to(target)
            done = subprocess.run(["sh", "-c", line], cwd=tmp, capture_output=True, text=True, check=False)
            self.assertNotEqual(done.returncode, 0, line)
            self.assertEqual(target.stat().st_mode & 0o777, 0o755)
        with tempfile.TemporaryDirectory() as tmp:  # a clean workspace still gets its folder
            (Path(tmp) / "artifacts").mkdir()
            done = subprocess.run(["sh", "-c", line], cwd=tmp, capture_output=True, text=True, check=False)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual((Path(tmp) / "artifacts" / "keepassxc").stat().st_mode & 0o777, 0o777)

    def connect_with_a_late_dialog(self, taken_on_call: int):
        """One press of Connect; the watcher takes its dialog on the `taken_on_call`th look at the count after it."""
        presses, opened, looks = [], [], []

        def open_popup():
            opened.append(1)
            return NOT_CONFIGURED

        def press(state):
            presses.append(1)
            return True

        def taken():
            if presses:
                looks.append(1)
            return 1 if len(looks) >= taken_on_call else 0

        with mock.patch.object(spike.harness, "wait_until", instant_wait):
            result = spike.connect_until_dialog(open_popup, press, taken, attempts=4, wait=0)
        return result, len(presses), len(opened)

    def test_a_dialog_taken_after_the_wait_ends_the_loop_before_another_popup(self):
        result, presses, opened = self.connect_with_a_late_dialog(2)  # look 1: the wait; look 2: before the popup
        self.assertEqual((result["answered"], result["attempts"], presses, opened), (True, 1, 1, 1))
        self.assertIn("came after the last wait", result["log"][-1])

    def test_a_dialog_taken_while_the_popup_opens_again_stops_a_second_connect(self):
        result, presses, opened = self.connect_with_a_late_dialog(3)  # look 3: after the popup, before Connect
        self.assertEqual((result["answered"], presses, opened), (True, 1, 2))

    def test_a_capture_that_ends_its_own_process_does_not_end_the_step(self):
        # libX11 ends the process whose X connection breaks; here the capture process ends the same way.
        notes = []
        dying = [sys.executable, "-c", "import os, sys; sys.stderr.write('XIO: fatal IO error 11\\n'); os._exit(1)"]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(spike, "screenshot_command", lambda d, p: dying):
            spike.save_x_screenshot(":99", Path(tmp) / "x-at-failure.png", notes.append)
        self.assertEqual(notes, ["screenshot x-at-failure.png failed: exit status 1 XIO: fatal IO error 11"])

    def test_a_display_that_cannot_be_read_is_noted(self):
        notes = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x-at-failure.png"
            spike.save_x_screenshot(":815-no-such-display", path, notes.append)
            self.assertFalse(path.exists())
        self.assertEqual(notes, ["screenshot x-at-failure.png unavailable: the X display could not be read"])

    def test_a_server_that_cannot_start_still_writes_the_report(self):
        def refused():
            raise OSError("Address already in use")

        error, report = self.run_main(server=refused)
        self.assertIsInstance(error, OSError)
        self.assertIn("Address already in use", report["error"])

    def test_a_teardown_step_that_fails_keeps_the_failure_the_other_steps_and_the_report(self):
        class Server:
            port = 1

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def url(self, path):
                return "http://127.0.0.1:1/login"

        class Session:
            def __init__(self, **kwargs):
                pass

            def start(self):
                raise RuntimeError("engine did not start")

            def cleanup(self):
                raise subprocess.TimeoutExpired(["firefox"], 10)

        def done(cmd, stdin="", env=None):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        FakeProcess.stopped = []
        extra = [
            lambda tmp: mock.patch.object(spike, "run", done),
            lambda tmp: mock.patch.object(spike.subprocess, "Popen", FakeProcess),
            lambda tmp: mock.patch.object(spike.harness, "Session", Session),
            lambda tmp: mock.patch.object(spike.harness, "wait_until", instant_wait),
            lambda tmp: mock.patch.object(spike, "save_x_screenshot", lambda *a: None),
            lambda tmp: mock.patch.object(spike.time, "sleep", lambda s: None),
        ]
        error, report = self.run_main(server=Server, extra=extra)
        self.assertIsInstance(error, RuntimeError)
        self.assertIn("engine did not start", report["error"])
        self.assertIn("TimeoutExpired", report["teardown_errors"][0])
        self.assertEqual(FakeProcess.stopped, ["keepassxc", "Xvfb"])
        self.assertFalse(report["watcher_running_at_teardown"])

    def test_a_report_that_cannot_be_written_keeps_the_failure_and_is_printed(self):
        error, _ = self.run_main(prepare=lambda artifacts: (artifacts / "report.json").mkdir(parents=True))
        self.assertIsInstance(error, RuntimeError)
        printed = json.loads(self.printed.getvalue())
        self.assertIn("boom", printed["error"])
        self.assertIn("report_write_error", printed)

    def test_a_watcher_still_busy_at_teardown_is_said_in_the_report(self):
        watcher = spike.DialogWatcher({})
        release = threading.Event()
        rounds = iter([{"7": "KeePassXC - New key association request"}])
        watcher.query = lambda: next(rounds, {})

        def confirm(wid, keys):
            release.wait(10)
            return "closed"

        watcher.confirm = confirm
        watcher.start()
        try:
            self.assertTrue(spike.harness.wait_until(lambda: watcher.dialogs_taken() == 1, timeout=5, interval=0.05))
            report = spike.stop_watcher(watcher, timeout=0.2)
        finally:
            release.set()
            watcher.join(5)
        self.assertTrue(report["watcher_running_at_teardown"])
        self.assertIn("timeline ends unfinished", report["timeline"][-1])

    def test_a_dialog_that_closed_just_after_the_last_poll_is_closed(self):
        watcher = spike.DialogWatcher({})
        looks = iter([{"7": "KeePassXC - Association"}, {}])  # the wait's last poll, then the look after it
        watcher.query = lambda: next(looks)
        with (
            mock.patch.object(spike, "run", lambda cmd, **kw: None),
            mock.patch.object(spike.harness, "wait_until", instant_wait),
        ):
            self.assertEqual(watcher.confirm("7", ["Return"]), "closed")


class RoundFourTest(unittest.TestCase):
    """CI run 46302163779: "not configured" after the key was stored. The report says which part of the extension's
    own status test failed (#815)."""

    def state(self, **changes):
        state = {
            "keepassxc_available": True,
            "database_closed": False,
            "configured": True,
            "error": None,
            "database_hash": "3d9aecab84b2",
            "keys_in_memory": 1,
            "stored_hashes": ["3d9aecab84b2"],
        }
        state.update(changes)
        return state

    def test_a_key_in_memory_that_fails_the_test_is_named_with_the_extensions_error(self):
        cause = spike.not_configured_cause(self.state(error="KeePassXC association failed, try again."))
        self.assertEqual(cause, "the stored key failed the association test: KeePassXC association failed, try again.")

    def test_a_key_ring_in_memory_without_the_stored_key(self):
        cause = spike.not_configured_cause(self.state(configured=False, keys_in_memory=0, error="No saved databases found."))
        self.assertEqual(cause, "the key ring in memory lacks the key storage holds for this database")

    def test_a_database_hash_other_than_the_stored_keys(self):
        cause = spike.not_configured_cause(self.state(configured=False, database_hash="e3b0c44298fc"))
        self.assertEqual(cause, "the database hash differs from the one the key was stored under")

    def test_a_port_marked_lost_while_keepassxc_shows_available_is_named_and_only_that_is_reconnected(self):
        lost = self.state(error="Cannot connect to KeePassXC. Check that browser integration is enabled in KeePassXC settings.")
        self.assertTrue(spike.lost_connection(lost))
        self.assertEqual(
            spike.not_configured_cause(lost), "the extension marked its connection lost while it shows KeePassXC available"
        )
        # The other states keep their failure: no reconnect for them.
        for other in (
            self.state(error="KeePassXC association failed, try again."),
            self.state(configured=False, error=lost["error"]),
            {**lost, "keepassxc_available": False},
            {**lost, "database_closed": True},
            {"error_reading": "boom"},
        ):
            self.assertFalse(spike.lost_connection(other), other)

    def test_the_reconnect_is_what_the_extensions_reload_button_sends(self):
        # popups/popup.js: #reload-status-button sends {action: 'reconnect'} and nothing else.
        self.assertEqual(re.findall(r'"action": "([a-z_]+)"', spike.RECONNECT), ["reconnect"])

    def test_no_key_stored_and_an_unreadable_state(self):
        self.assertEqual(spike.not_configured_cause(self.state(configured=False, stored_hashes=[])), "no key stored")
        self.assertIn("unreadable: boom", spike.not_configured_cause({"error_reading": "boom"}))

    def test_the_state_is_read_with_messages_that_send_nothing_to_keepassxc_and_change_nothing(self):
        # get_status with internalPoll=true skips testAssociation (background/event.js); the other two only read.
        script = spike.EXTENSION_STATE
        self.assertIn('{action: "get_status", args: [true]}', script)
        self.assertEqual(
            sorted(re.findall(r'action: "([a-z_]+)"', script)), ["check_database_hash", "get_connected_database", "get_status"]
        )
        self.assertEqual(len(re.findall(r"sendMessage\(", script)), 1)  # every message goes through ask()
        self.assertNotIn(".set(", script)  # storage is only read
        self.assertNotIn(".remove(", script)

    def test_a_state_that_cannot_be_read_is_noted(self):
        class Broken:
            def execute_async(self, script, args=None):
                raise RuntimeError("no such window")

        self.assertEqual(spike.extension_state(Broken()), {"error_reading": "no such window"})

    def test_keepassxc_saved_keys_are_named_from_the_export_and_never_valued(self):
        xml = (
            "<KeePassFile><Meta><CustomData>"
            "<Item><Key>KPXC_RANDOM_SLUG</Key><Value>x</Value></Item>"
            "<Item><Key>KPXC_BROWSER_nulavio-spike</Key><Value>secret-public-key</Value></Item>"
            "</CustomData></Meta></KeePassFile>"
        )
        calls = []

        def run(cmd, stdin="", env=None):
            calls.append((cmd, stdin))
            return subprocess.CompletedProcess(cmd, 0, stdout=xml, stderr="")

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(spike, "run", run):
            db = Path(tmp) / "spike.kdbx"
            self.assertEqual(spike.saved_browser_keys(db), "no database file")
            db.write_bytes(b"")
            self.assertEqual(spike.saved_browser_keys(db), ["nulavio-spike"])
        self.assertNotIn(spike.DB_PASSWORD, " ".join(calls[0][0]))  # the password goes on stdin, not the command line
        self.assertEqual(calls[0][1], spike.DB_PASSWORD + "\n")

    def test_an_export_that_fails_is_said(self):
        failed = mock.Mock(return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="bad"))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(spike, "run", failed):
            db = Path(tmp) / "spike.kdbx"
            db.write_bytes(b"")
            self.assertEqual(spike.saved_browser_keys(db), "export failed with status 1")

    def test_an_export_that_hangs_or_cannot_start_is_said_and_does_not_end_the_step(self):
        # The export is evidence only, and `main` runs none: before the association (diagnostics) and after the
        # autofill it must not fail a step `main` passes (round 5 of #1012).
        for error in (subprocess.TimeoutExpired(["keepassxc-cli"], 60), FileNotFoundError("keepassxc-cli")):
            hangs = mock.patch.object(spike, "run", mock.Mock(side_effect=error))
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as tmp, hangs:
                work = Path(tmp)
                (work / "spike.kdbx").write_bytes(b"")
                said = spike.saved_browser_keys(work / "spike.kdbx")
                self.assertIsInstance(said, str)
                self.assertTrue(said.startswith("export failed: "), said)
                self.assertEqual(spike.diagnostics(work, work)["saved_browser_keys"], said)


class ReconnectLoopTest(unittest.TestCase):
    """main()'s loop after the association sends the Reload button's reconnect in the lost-port state only, at most 4
    times and none after the 60 s deadline (#815). The whole step runs with fakes; it stops at the login page."""

    run_main = RoundOneReviewTest.run_main
    LOST = RoundFourTest.state(None, error="Cannot connect to KeePassXC. Check that browser integration is enabled.")

    def run_loop(self, state, step=2.0, connected_after=None):
        """main() with `state` as the extension's view after the association and a clock that `sleep` moves by `step`
        seconds; the popup says "is connected" once `connected_after` reconnects were sent. Returns (sent, report)."""
        clock = [0.0]
        sent = []

        def sleep(seconds):
            clock[0] += step

        class Server:
            port = 1

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def url(self, path):
                return "http://127.0.0.1:1/login"

        class Marionette:
            def chrome(self, script, args=None):
                return {"popup": "moz-extension://x/popup.html", "options": None}

            def send(self, *args):
                pass

            def switch_to(self, handle):
                pass

            def window_handles(self):
                return ["main"]

            def execute_async(self, script, args=None):
                sent.append(script)

            def navigate(self, url):
                raise LookupError("stop at the login page")

        class Session:
            def __init__(self, **kwargs):
                pass

            def start(self):
                return Marionette()

            def cleanup(self):
                pass

        class Watcher:
            screenshot = None

            def __init__(self, env):
                pass

            def windows(self):
                return {"1": "spike.kdbx - KeePassXC"}

            def start(self):
                pass

            def note(self, text):
                pass

            def dialogs_taken(self):
                return 0

        connected = {"text": "KeePassXC-Browser is connected ... nulavio-spike", "buttons": []}
        openings = []

        def settle(open_popup, press_reload, close_popup, deadline=None, **kw):
            openings.append(deadline)
            if len(openings) == 1 or (connected_after is not None and len(sent) >= connected_after):
                return {**connected, "reloads": 0}  # the popup before the association, or after the recovery
            return {**NOT_CONFIGURED, "reloads": 0}

        def done(cmd, stdin="", env=None):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        fake_time = type("FakeTime", (), {"monotonic": staticmethod(lambda: clock[0]), "sleep": staticmethod(sleep)})
        FakeProcess.stopped = []
        extra = [
            lambda tmp: mock.patch.object(spike, "run", done),
            lambda tmp: mock.patch.object(spike.subprocess, "Popen", FakeProcess),
            lambda tmp: mock.patch.object(spike.harness, "Session", Session),
            lambda tmp: mock.patch.object(spike.harness, "wait_until", instant_wait),
            lambda tmp: mock.patch.object(spike, "DialogWatcher", Watcher),
            lambda tmp: mock.patch.object(spike, "stop_watcher", lambda w: {}),
            lambda tmp: mock.patch.object(spike, "find_sockets", lambda roots: [Path("s")]),
            lambda tmp: mock.patch.object(spike, "can_connect", lambda path: True),
            lambda tmp: mock.patch.object(spike, "settle_popup", settle),
            lambda tmp: mock.patch.object(spike, "extension_state", lambda m: dict(state)),
            lambda tmp: mock.patch.object(spike, "wait_until_stored", lambda read: {"stored": True, "keys": [spike.KEY_NAME]}),
            lambda tmp: mock.patch.object(spike, "save_x_screenshot", lambda *a: None),
            lambda tmp: mock.patch.object(spike, "time", fake_time),
        ]
        error, report = self.run_main(server=Server, extra=extra, diagnostics=lambda runtime, work: {})
        self.assertIsInstance(error, LookupError)  # the loop ended and the step went on to the login page
        self.assertGreater(len(openings), 1)
        return sent, report

    def test_a_lost_port_is_reconnected_at_most_4_times(self):
        sent, report = self.run_loop(self.LOST)
        self.assertEqual(sent, [spike.RECONNECT] * 4)
        self.assertEqual(report["steps"]["reconnects_after_association"], 4)
        self.assertEqual(report["not_configured_cause"], spike.not_configured_cause(self.LOST))

    def test_no_reconnect_is_sent_after_the_deadline(self):
        sent, report = self.run_loop(self.LOST, step=25.0)  # openings 25 s apart: the 4th is past the 60 s deadline
        self.assertEqual(len(sent), 3)
        self.assertEqual(report["steps"]["reconnects_after_association"], 3)

    def test_the_loop_ends_when_the_reconnect_brings_the_popup_back(self):
        sent, report = self.run_loop(self.LOST, connected_after=1)
        self.assertEqual(sent, [spike.RECONNECT])
        self.assertEqual(report["steps"]["reconnects_after_association"], 1)
        self.assertIn("is connected", report["steps"]["popup_after_association"]["text"])

    def test_any_other_not_configured_is_never_reconnected(self):
        for state in (
            RoundFourTest.state(None, error="KeePassXC association failed, try again."),
            RoundFourTest.state(None, configured=False, error=self.LOST["error"]),
            {**self.LOST, "database_closed": True},
        ):
            with self.subTest(state=state):
                sent, report = self.run_loop(state)
                self.assertEqual(sent, [])
                self.assertEqual(report["steps"]["reconnects_after_association"], 0)


if __name__ == "__main__":
    unittest.main()
