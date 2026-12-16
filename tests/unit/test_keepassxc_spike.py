"""The KeePassXC native-messaging step presses Connect again when the association dialog does not come (#498), and
waits for the extension to store its key before it opens the popup again (#815)."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import importlib.util
import io
import json
import os
import re
import stat
import struct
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
CANNOT_CONNECT = {"text": "Cannot connect to KeePassXC", "buttons": [{"id": "reload-status-button", "text": "Reload"}]}


def instant_wait(predicate, timeout=0.0, interval=0.0):
    return predicate()


@contextlib.contextmanager
def on_a_clock(clock=None, monotonic=None, sleep=None, run=None):
    """The waits on a clock that only their pauses move: confirm() waits on its own clock since round 1 of #1044, so
    without it a dialog that does not close takes `CONFIRM_WAIT` of real time.

    The clock is the calling thread's only (#1524): `spike.time` is the process's `time` module, and any other thread
    that pauses or reads the time meanwhile (one left running by an earlier test, on a loaded machine) gets the real
    functions. Shared, such a pause moved this clock, and a wait that had not reached its last second was over: a
    dialog that closes in that second was "outcome unknown".

    `monotonic` and `sleep`, when given, stand for reading `clock` and for moving it by the pause, for a test whose
    reads move its clock or whose pauses oversleep; they are the calling thread's only as well.

    `run`, when given, stands for `spike.run` in the calling thread only (#1536): another thread's command (a watcher
    left running by an earlier test) runs nothing and fails as an xdotool that cannot start, an OSError, which query()
    and confirm() take as such. It neither moves this test's clock nor counts as one of its looks."""
    clock = clock if clock is not None else [0.0]
    own_monotonic = monotonic or (lambda: clock[0])
    own_sleep = sleep or (lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    owner, real_monotonic, real_sleep = threading.get_ident(), time.monotonic, time.sleep

    def fake_monotonic():
        return own_monotonic() if threading.get_ident() == owner else real_monotonic()

    def fake_sleep(seconds):
        if threading.get_ident() != owner:
            return real_sleep(seconds)
        own_sleep(seconds)
        return None

    def own_run(cmd, *args, **kwargs):
        if threading.get_ident() != owner:
            raise OSError(f"{' '.join(cmd[:2])}: not the thread of the test this fake is for")
        return run(cmd, *args, **kwargs)

    with (
        mock.patch.object(spike.time, "monotonic", fake_monotonic),
        mock.patch.object(spike.time, "sleep", fake_sleep),
        mock.patch.object(spike, "run", own_run) if run is not None else contextlib.nullcontext(),
    ):
        yield clock


def xdotool_done(cmd, *_):
    """What an xdotool command that succeeded gives back (confirm() reads its status)."""
    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


def polling_wait(predicate, timeout=0.0, interval=0.0):
    """harness.wait_until without the clock: up to ten reads."""
    for _ in range(10):
        value = predicate()
        if value:
            return value
    return predicate()


class ThreadCheckedTest(unittest.TestCase):
    """A test of this module that fails when a thread it started still runs at its end (#1536).

    Its fakes of `spike.run` and of `spike.time` are the process's: a `DialogWatcher` left running after a bounded wait
    ran out (a loaded machine) would be answered by a later test's fakes, unseen. The test that started it fails
    instead, after its own cleanups, and a leftover watcher is told to stop. The threads are read from
    `threading.enumerate()`, not `is_alive()`, which some tests replace."""

    def setUp(self):
        super().setUp()
        before = set(threading.enumerate())
        self.addCleanup(self.assert_no_thread_left, before)

    def assert_no_thread_left(self, before):
        left = [thread for thread in threading.enumerate() if thread not in before]
        for thread in left:
            if isinstance(thread, REAL_WATCHER):
                thread.stop.set()
        self.assertEqual(left, [], "threads this test started still run at its end")


REAL_WATCHER = spike.DialogWatcher  # some tests patch spike.DialogWatcher


class ConnectUntilDialogTest(ThreadCheckedTest):
    def run_flow(self, dialog_after_press: int | None, popups=None, attempts: int = 4, answered_before: int = 0):
        """Dialog opens on the Nth press of Connect (None: never); `answered_before` dialogs were answered earlier."""
        presses = []
        popups = list(popups or [])

        def open_popup(guard=None):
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


class SettlePopupTest(ThreadCheckedTest):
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


class WatcherTest(ThreadCheckedTest):
    def test_dialog_renamed_after_opening_is_still_answered(self):
        watcher = spike.DialogWatcher({})
        calls = []
        rounds = iter([{"7": "KeePassXC"}, {"7": "KeePassXC - Association"}, {"7": "KeePassXC - Association"}])

        def windows(timeout=60, titles=True):
            try:
                return next(rounds)
            except StopIteration:
                watcher.stop.set()
                return {}

        watcher.query = windows
        with (
            mock.patch.object(spike, "run", lambda cmd, **kw: xdotool_done(cmd, calls.append(cmd))),
            mock.patch.object(spike.time, "sleep", lambda s: None),
        ):
            watcher.run()
        self.assertEqual(len(watcher.actions), 1)
        self.assertEqual(watcher.titles, {"KeePassXC", "KeePassXC - Association"})

    def test_answered_window_renamed_again_is_not_answered_twice(self):
        watcher = spike.DialogWatcher({})
        rounds = iter([{"7": "KeePassXC - Association"}, {"7": "KeePassXC - Associate key"}, {"7": "KeePassXC - Associate key"}])

        def windows(timeout=60, titles=True):
            try:
                return next(rounds)
            except StopIteration:
                watcher.stop.set()
                return {}

        watcher.query = windows
        with (
            mock.patch.object(spike, "run", lambda cmd, **kw: xdotool_done(cmd)),
            mock.patch.object(spike.time, "sleep", lambda s: None),
        ):
            watcher.run()
        self.assertEqual(len(watcher.actions), 1)

    def test_dialog_that_stays_open_is_reported(self):
        watcher = spike.DialogWatcher({})
        reads = []

        def windows(timeout=60, titles=True):
            reads.append(1)
            if len(reads) > 3:
                watcher.stop.set()
            return {"7": "KeePassXC - Association"}

        watcher.query = windows
        with on_a_clock(run=lambda cmd, **kw: xdotool_done(cmd)):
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

        def windows(timeout=60, titles=True):
            try:
                return next(rounds)
            except StopIteration:
                watcher.stop.set()
                return {}

        watcher.query = windows
        watcher.screenshot = lambda label: order.append(f"screenshot {label}")
        with (
            mock.patch.object(spike, "run", lambda cmd, **kw: xdotool_done(cmd, order.append(f"{cmd[1]} {cmd[-1]}"))),
            mock.patch.object(spike.time, "sleep", lambda s: None),
        ):
            watcher.run()
        self.assertEqual(order, ["windowfocus 7", f"type {spike.KEY_NAME}", "key Return"])
        self.assertEqual(
            watcher.actions, ["association dialog 'KeePassXC - New key association request': named key and confirmed"]
        )


class WaitUntilStoredTest(ThreadCheckedTest):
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


class ScreenshotTest(ThreadCheckedTest):
    def test_no_display_gives_no_picture(self):
        self.assertIsNone(spike.x_screenshot(":815-no-such-display"))


class RoundOneReviewTest(ThreadCheckedTest):
    """The findings of the first review of #1012: each test fails on its head d54a0508."""

    def test_a_dialog_counts_as_taken_while_it_is_being_confirmed(self):
        # The Connect loop counts dialogs from the moment the watcher takes one, so a dialog that is slow to close
        # does not make it open another popup while the association is in flight.
        watcher = spike.DialogWatcher({})
        seen = []
        rounds = iter([{"7": "KeePassXC - New key association request"}])

        def query(timeout=60, titles=True):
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

    def run_main(self, diagnostics=None, server=None, extra=(), prepare=None, raises=True):
        """main() with a fixture server that fails at once: returns (exception raised, report.json or None).
        `server` replaces that server, `extra` adds patches (callables given the temporary folder) and `prepare(artifacts)`
        runs before main(). With `raises` false, main() must return, and its exit status is returned in place of the
        exception; `raises` may also name the exception class main() must raise (a KeyboardInterrupt, say)."""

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
                with contextlib.redirect_stdout(self.printed):
                    if raises:
                        with self.assertRaises(Exception if raises is True else raises) as raised:
                            spike.main()
                        outcome = raised.exception
                    else:
                        outcome = spike.main()
            finally:
                for patch in reversed(patches):
                    patch.stop()
            path = artifacts / "report.json"
            return outcome, (json.loads(path.read_text()) if path.is_file() else None)

    def test_an_exception_still_writes_the_report(self):
        error, report = self.run_main()
        self.assertIsInstance(error, RuntimeError)
        self.assertIsNotNone(report)
        self.assertIn("boom", report["error"])
        self.assertIn("diagnostics_at_failure", report)

    def test_a_failing_diagnostic_probe_does_not_replace_the_failure_or_stop_the_teardown(self):
        def broken(runtime, work):
            raise OSError("log unreadable")

        # The step fails once KeePassXC is started: before that no diagnostics are read (#1034, point 5).
        server, extra = started_then_failing()
        error, report = self.run_main(broken, server=server, extra=extra)
        self.assertIsInstance(error, RuntimeError)
        self.assertIn("log unreadable", report["diagnostics_at_failure"]["error"])
        self.assertEqual(FakeProcess.stopped, ["keepassxc", "Xvfb"])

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
        watcher.query = lambda timeout=60, titles=True: next(rounds, {})

        def confirm(wid, keys):
            release.wait(5)
            return "closed"

        watcher.confirm = confirm
        watcher.start()
        self.assertTrue(spike.harness.wait_until(lambda: watcher.dialogs_taken() == 1, timeout=5, interval=0.05))
        timer = threading.Timer(0.3, release.set)
        timer.start()
        report = spike.stop_watcher(watcher)
        timer.join(5)  # it ends once it has released the dialog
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
        watcher.query = lambda timeout=60, titles=True: None
        with on_a_clock(run=lambda cmd, **kw: xdotool_done(cmd)):
            self.assertEqual(watcher.confirm("7", ["Return"]), "outcome unknown")
        self.assertIn("could not be asked", watcher.timeline[-1])

    def test_a_window_shown_again_is_noted_and_its_next_disappearance_too(self):
        watcher = spike.DialogWatcher({})
        rounds = iter([{"5": "KeePassXC"}, {}, {"5": "KeePassXC"}, {}])

        def query(timeout=60, titles=True):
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


def started_then_failing(cleanup=None):
    """A fixture server and the patches for run_main() of a step that fails once it has started KeePassXC: the engine
    does not start. `cleanup` replaces the session's cleanup. Returns (server, extra)."""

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
            if cleanup:
                cleanup()

    def done(cmd, stdin="", env=None, timeout=60):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    FakeProcess.stopped = []
    real_sleep = time.sleep  # the watcher's thread polls with it: a short real sleep keeps it from holding the GIL
    return Server, [
        lambda tmp: mock.patch.object(spike, "run", done),
        lambda tmp: mock.patch.object(spike.subprocess, "Popen", FakeProcess),
        lambda tmp: mock.patch.object(spike.harness, "Session", Session),
        lambda tmp: mock.patch.object(spike.harness, "wait_until", instant_wait),
        lambda tmp: mock.patch.object(spike, "save_x_screenshot", lambda *a: None),
        lambda tmp: mock.patch.object(spike.time, "sleep", lambda s: real_sleep(min(s, 0.001))),
    ]


class RoundTwoReviewTest(ThreadCheckedTest):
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

        def open_popup(guard=None):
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

        def done(cmd, stdin="", env=None, timeout=60):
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
        watcher.query = lambda timeout=60, titles=True: next(rounds, {})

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
        watcher.query = lambda timeout=60, titles=True: next(looks)
        with on_a_clock(run=lambda cmd, **kw: xdotool_done(cmd)):
            self.assertEqual(watcher.confirm("7", ["Return"]), "closed")


class RoundFourTest(ThreadCheckedTest):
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

        def run(cmd, stdin="", env=None, timeout=60):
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


class ReconnectLoopTest(ThreadCheckedTest):
    """main()'s loop after the association sends the Reload button's reconnect in the lost-port state only, at most 4
    times and none after the 60 s deadline (#815). The whole step runs with fakes; it stops at the login page."""

    run_main = RoundOneReviewTest.run_main
    LOST = RoundFourTest.state(None, error="Cannot connect to KeePassXC. Check that browser integration is enabled.")

    def run_loop(
        self,
        state,
        step=2.0,
        connected_after=None,
        reconnect_result=True,
        reconnect_takes=0.0,
        after_popup=None,
        stored=True,
        popup=None,
        raises=LookupError,
        reload_error=None,
    ):
        """main() with `state` as the extension's view after the association and a clock that `sleep` moves by `step`
        seconds; the popup says "is connected" once `connected_after` reconnects were sent. Returns (sent, report).

        A reconnect gives `reconnect_result` back (raises it, when it is an exception) and moves the clock by
        `reconnect_takes` seconds; a popup that is not connected says `after_popup` (NOT_CONFIGURED by default);
        `stored` is what the wait for the stored key finds.
        `popup(label)` replaces popup_state and the real settle_popup runs. `raises` is the exception main() ends
        with, or None when it must return (its status is then in self.status). A Reload's click raises
        `reload_error` when it is given (Marionette's own failure, after the click may have run)."""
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
                clock[0] += reconnect_takes
                if isinstance(reconnect_result, BaseException):
                    raise reconnect_result  # Marionette's own failure, after the script may have run
                return reconnect_result

            def execute(self, script, args=None):
                if reload_error is not None:  # the Reload button's click
                    raise reload_error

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
            return {**(after_popup or NOT_CONFIGURED), "reloads": 0}

        def done(cmd, stdin="", env=None, timeout=60):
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
            lambda tmp: mock.patch.object(spike, "extension_state", lambda m: dict(state)),
            lambda tmp: mock.patch.object(
                spike, "wait_until_stored", lambda read: {"stored": stored, "keys": [spike.KEY_NAME] if stored else []}
            ),
            lambda tmp: mock.patch.object(spike, "save_x_screenshot", lambda *a: None),
            lambda tmp: mock.patch.object(spike, "time", fake_time),
        ]
        if popup is None:
            extra.append(lambda tmp: mock.patch.object(spike, "settle_popup", settle))
        else:
            extra.append(lambda tmp: mock.patch.object(spike, "popup_state", lambda m, url, label, *a, **kw: popup(label)))
        outcome, report = self.run_main(server=Server, extra=extra, diagnostics=lambda runtime, work: {}, raises=raises)
        if raises:
            self.assertIsInstance(outcome, raises)  # LookupError: the loop ended and the step went on to the login page
        else:
            self.status = outcome
        if popup is None and stored:
            self.assertGreater(len(openings), 1)
        self.openings = len(openings)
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


class ConnectLoopClaimsTest(ThreadCheckedTest):
    """#1015, points 1 and 2: once the watcher has taken a dialog, the Connect loop presses neither Connect nor Reload
    and opens no popup again. The watcher takes a dialog under the lock the loop holds while it looks at the count and
    acts, so a dialog is taken either before a look (which then sees it) or after the action, never in between."""

    def flow(self, taken_at):
        """main()'s Connect loop, with its real reopening, popup opening and settling, against a popup that says "Cannot
        connect" when it opens and "not configured" when it opens after a Reload. The watcher takes the dialog right
        before the loop's `taken_at`th hold of the lock (it got the lock first), or right before a close of the popup
        made without the lock, counted with the holds (#1034, point 1). Returns (result, events)."""
        events, taken, holds, held = [], [0], [0], [False]
        shown, reloaded = [None], [False]

        def moment():
            holds[0] += 1
            if holds[0] == taken_at:
                taken[0] = 1
                events.append("taken")

        class Claims:
            def __enter__(self):
                moment()
                held[0] = True

            def __exit__(self, *exc):
                held[0] = False
                return False

        class Marionette:
            def new_tab(self):
                return "tab"

            def switch_to(self, handle):
                pass

            def navigate(self, url):
                events.append("open")
                shown[0] = NOT_CONFIGURED if reloaded[0] else CANNOT_CONNECT
                reloaded[0] = False

            def execute(self, script, args=None):
                return shown[0]

            def screenshot_png(self):
                return b"png"

        m = Marionette()

        def reload(button_id):
            events.append("reload")
            reloaded[0] = True

        def close():
            if not held[0]:
                moment()
            events.append("close")

        def settle(guard):
            return spike.settle_popup(
                lambda: spike.popup_state(m, "moz-extension://x/popup.html", "before", Path(tmp), guard=guard),
                reload,
                close,
                pause=0,
                guard=guard,
            )

        def open_popup(guard):
            return spike.reopen_popup(close, settle, guard)

        def press(state):
            if not any("connect" in b["text"].lower() for b in state["buttons"]):
                return False
            events.append("connect")
            return True

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(spike.harness, "wait_until", instant_wait),
            mock.patch.object(spike.time, "sleep", lambda s: None),
        ):
            first = [NOT_CONFIGURED]
            result = spike.connect_until_dialog(
                lambda guard: first.pop() if first else open_popup(guard), press, lambda: taken[0], claims=Claims()
            )
        return result, events

    def test_nothing_is_pressed_or_opened_once_the_dialog_is_taken(self):
        # Holds of the lock in attempt 2: the close of attempt 1's popup, the new popup's opening, its Reload, its close,
        # its opening again, Connect; attempt 1's Connect is the first. The dialog is taken at each of them in turn.
        # Since #1034 (point 1) both closes are held too, and nothing is closed once the dialog is taken.
        _, untaken = self.flow(taken_at=0)
        self.assertEqual(untaken[:7], ["connect", "close", "open", "reload", "close", "open", "connect"])
        for at in range(2, 8):
            with self.subTest(taken_at=at):
                result, events = self.flow(taken_at=at)
                self.assertTrue(result["answered"], result)
                after = events[events.index("taken") + 1 :]
                self.assertEqual(after, [], events)
                self.assertEqual(events[: events.index("taken")], untaken[: at - 1])

    def test_connect_is_pressed_while_the_watcher_cannot_take_a_dialog(self):
        claims = threading.Lock()
        held = []

        def press(state):
            held.append(claims.locked())
            return True

        with mock.patch.object(spike.harness, "wait_until", instant_wait):
            spike.connect_until_dialog(lambda guard: NOT_CONFIGURED, press, lambda: 0, attempts=2, wait=0, claims=claims)
        self.assertEqual(held, [True, True])
        self.assertFalse(claims.locked())

    def test_the_watcher_takes_a_dialog_under_the_same_lock(self):
        watcher = spike.DialogWatcher({})
        held = []

        class Answered(set):
            def add(self, wid):
                held.append(watcher.claims.locked())
                super().add(wid)

        watcher.answered = Answered()
        rounds = iter([{"7": "KeePassXC - New key association request"}])

        def query(timeout=60, titles=True):
            try:
                return next(rounds)
            except StopIteration:
                watcher.stop.set()
                return {}

        watcher.query = query
        watcher.confirm = lambda wid, keys: "closed"
        with mock.patch.object(spike.time, "sleep", lambda s: None):
            watcher.run()
        self.assertEqual(held, [True])

    def test_a_reload_refused_by_the_guard_ends_the_settling(self):
        presses = []
        result = spike.settle_popup(
            lambda: CANNOT_CONNECT, presses.append, lambda: presses.append("close"), guard=lambda action, *a: False
        )
        self.assertEqual((presses, result["reloads"]), ([], 0))

    def test_a_popup_refused_by_the_guard_is_not_loaded(self):
        m = mock.Mock()
        m.new_tab.return_value = "tab"
        state = spike.popup_state(m, "moz-extension://x/popup.html", "before", Path("/nonexistent"), guard=lambda a, *x: False)
        m.navigate.assert_not_called()
        m.screenshot_png.assert_not_called()
        self.assertEqual((state["text"], state["buttons"]), ("", []))


class ReportRobustnessTest(ThreadCheckedTest):
    """#1015, points 3 to 5: each of these ways out leaves a report with the reason."""

    run_main = RoundOneReviewTest.run_main

    def test_an_artifacts_path_that_is_a_file_still_prints_the_report(self):
        error, report = self.run_main(prepare=lambda artifacts: artifacts.write_text("x"))
        self.assertIsInstance(error, FileExistsError)
        self.assertIsNone(report)  # it cannot be written there; the log has it
        printed = json.loads(self.printed.getvalue())
        self.assertIn("FileExistsError", printed["error"])
        self.assertIn("report_write_error", printed)

    def test_a_preset_runtime_folder_that_cannot_be_changed_writes_the_report(self):
        preset = lambda tmp: mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(Path(tmp) / "missing")})  # noqa: E731
        error, report = self.run_main(extra=[preset])
        self.assertIsInstance(error, FileNotFoundError)
        self.assertIn("FileNotFoundError", report["error"])
        self.assertTrue(report["xdg_runtime_dir_preset"])

    def test_a_work_folder_that_cannot_be_made_writes_the_report(self):
        def refused(prefix=None):
            raise PermissionError("no temporary folder")

        error, report = self.run_main(extra=[lambda tmp: mock.patch.object(spike.tempfile, "mkdtemp", refused)])
        self.assertIsInstance(error, PermissionError)
        self.assertIn("no temporary folder", report["error"])

    def test_a_fixture_server_that_fails_to_shut_down_is_in_the_report_and_keeps_the_failure(self):
        class Server:
            port = 1

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                raise OSError("server_close failed")

            def url(self, path):
                raise RuntimeError("boom")

        error, report = self.run_main(server=Server)
        self.assertIsInstance(error, RuntimeError)
        self.assertIn("boom", report["error"])
        self.assertIn("server_close failed", report["teardown_errors"][-1])

    def test_a_reload_pressed_before_an_exception_is_counted(self):
        connected = {"text": f"KeePassXC-Browser is connected ... {spike.KEY_NAME}", "buttons": []}
        after = []

        def popup(label):
            if label == "before":
                return dict(connected)
            after.append(1)
            if len(after) == 1:
                return dict(CANNOT_CONNECT)
            raise RuntimeError("the popup's tab was closed")

        _, report = ReconnectLoopTest.run_loop(self, ReconnectLoopTest.LOST, popup=popup, raises=RuntimeError)
        self.assertIn("tab was closed", report["error"])
        self.assertEqual(report["steps"]["popup_reloads_after_association"], 1)
        self.assertEqual(report["steps"]["popup_reloads"], 0)


class WatcherRobustnessTest(ThreadCheckedTest):
    """#1015, points 6 and 7: a watcher told to stop takes no dialog more, and an xdotool command that times out does
    not end it unnoted."""

    def test_a_dialog_seen_after_the_stop_request_is_noted_and_not_taken(self):
        watcher = spike.DialogWatcher({})
        confirmed = []

        def query(timeout=60, titles=True):
            watcher.stop.set()  # stop_watcher runs while this list is read
            return {"7": "KeePassXC - New key association request", "8": "KeePassXC - Access request"}

        watcher.query = query
        watcher.confirm = lambda wid, keys: confirmed.append(wid) or "closed"
        with mock.patch.object(spike.time, "sleep", lambda s: None):
            watcher.run()
        self.assertEqual((confirmed, watcher.dialogs_taken(), watcher.actions), ([], 0, []))
        self.assertEqual(sum("not answered: the watcher was told to stop" in line for line in watcher.timeline), 2)

    def test_stop_watcher_sets_the_stop_under_the_claims_lock(self):
        watcher = spike.DialogWatcher({})
        held = []
        watcher.stop = mock.Mock(set=lambda: held.append(watcher.claims.locked()))
        spike.stop_watcher(watcher)
        self.assertEqual(held, [True])

    def test_a_query_that_times_out_or_cannot_start_is_a_display_that_could_not_be_asked(self):
        watcher = spike.DialogWatcher({})
        for error in (subprocess.TimeoutExpired(["xdotool"], 60), FileNotFoundError("xdotool")):
            with self.subTest(error=type(error).__name__), mock.patch.object(spike, "run", mock.Mock(side_effect=error)):
                self.assertIsNone(watcher.query())

    def test_a_query_gives_each_command_what_is_left_of_its_time(self):
        watcher = spike.DialogWatcher({})
        timeouts = []
        clock = [0.0]

        def run(cmd, stdin="", env=None, timeout=60):
            timeouts.append(timeout)
            clock[0] += 4
            return subprocess.CompletedProcess(cmd, 0, stdout="1 2 3" if cmd[1] == "search" else "w", stderr="")

        with mock.patch.object(spike, "run", run), mock.patch.object(spike.time, "monotonic", lambda: clock[0]):
            self.assertIsNone(watcher.query(timeout=10))  # 4 s each: the third title is past the 10 s
        self.assertEqual(timeouts, [10, 6, 2])

    def test_a_key_press_that_times_out_is_noted_and_the_dialog_still_looked_at(self):
        watcher = spike.DialogWatcher({})
        looks = []

        def query(timeout=60, titles=True):
            looks.append(timeout)
            return {}

        watcher.query = query
        with (
            mock.patch.object(spike, "run", mock.Mock(side_effect=subprocess.TimeoutExpired(["xdotool"], 60))),
            mock.patch.object(spike.harness, "wait_until", instant_wait),
        ):
            self.assertEqual(watcher.confirm("7", [spike.KEY_NAME, "Return"]), "closed")
        self.assertTrue(any("a key press failed" in line for line in watcher.timeline), watcher.timeline)
        self.assertTrue(looks and all(t <= spike.CONFIRM_WAIT for t in looks), looks)

    def test_a_watcher_that_fails_says_why_in_the_timeline(self):
        watcher = spike.DialogWatcher({})

        def query(timeout=60, titles=True):
            raise subprocess.TimeoutExpired(["xdotool"], 60)

        watcher.query = query
        watcher.run()
        self.assertIn("watcher ended: TimeoutExpired", watcher.timeline[-1])


class AfterAssociationTest(ThreadCheckedTest):
    """#1015, points 10 to 13: the loop after the association."""

    run_main = RoundOneReviewTest.run_main
    LOST = ReconnectLoopTest.LOST
    run_loop = ReconnectLoopTest.run_loop

    def test_a_reconnect_sent_in_the_budget_gets_one_more_look(self):
        # The reconnect takes the clock past the deadline: the popup is looked at once more, and that look decides.
        sent, report = self.run_loop(self.LOST, reconnect_takes=61, connected_after=1)
        self.assertEqual(len(sent), 1)
        self.assertIn("is connected", report["steps"]["popup_after_association"]["text"])

    def test_after_the_deadline_nothing_more_is_sent(self):
        sent, report = self.run_loop(self.LOST, reconnect_takes=61)
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.openings, 3)  # before the association, the reconnect's, the look after it
        self.assertEqual(report["steps"]["reconnects_after_association"], 1)

    def test_each_reconnect_keeps_what_it_got_back(self):
        _, report = self.run_loop(self.LOST, reconnect_result="Error: Could not establish connection.")
        results = report["steps"]["reconnect_results"]
        self.assertEqual(results, ["rejected: Error: Could not establish connection."] * 4)
        self.assertEqual(report["steps"]["reconnects_after_association"], 4)
        _, report = self.run_loop(self.LOST, connected_after=1)
        self.assertEqual(report["steps"]["reconnect_results"], ["delivered"])

    def test_the_cause_is_named_only_for_a_popup_that_says_not_configured(self):
        failed = RoundFourTest.state(None, error="KeePassXC association failed, try again.")
        for text in ("Checking status...", "Database is closed"):
            with self.subTest(text=text):
                _, report = self.run_loop(failed, after_popup={"text": text, "buttons": []})
                self.assertNotIn("not_configured_cause", report)
        said = {"text": "KeePassXC-Browser has not been configured. Click the connect button", "buttons": []}
        _, report = self.run_loop(failed, after_popup=said)
        self.assertEqual(report["not_configured_cause"], spike.not_configured_cause(failed))

    def test_a_key_that_was_not_stored_skips_the_popups_and_the_autofill(self):
        sent, report = self.run_loop(self.LOST, stored=False, raises=None)
        self.assertEqual(self.status, 1)
        self.assertEqual((sent, self.openings), ([], 1))  # only the popup before the association
        self.assertNotIn("popup_after_association", report["steps"])
        self.assertNotIn("autofill", report["steps"])
        self.assertIn("not stored", report["steps"]["skipped_after_association"])
        self.assertIn("diagnostics_at_failure", report)


class Pr1030RoundOneTest(ThreadCheckedTest):
    """OpenCodeReview's round 1 on #1030: each test fails on its head 6635bc24."""

    run_main = RoundOneReviewTest.run_main
    run_loop = ReconnectLoopTest.run_loop

    def test_a_dialog_taken_before_the_first_press_stops_that_press(self):
        # The watcher takes a dialog after the loop first read the count and before its first hold of the lock.
        result, events = ConnectLoopClaimsTest.flow(self, taken_at=1)
        self.assertEqual(events, ["taken"])
        self.assertEqual((result["answered"], result["attempts"]), (True, 0))
        self.assertIn("before any press", result["log"][-1])

    def test_an_xdotool_command_that_exits_with_an_error_is_noted(self):
        watcher = spike.DialogWatcher({})
        sent = []

        def run(cmd, stdin="", env=None, timeout=60):
            sent.append(cmd[1])
            failed = cmd[1] == "type"
            return subprocess.CompletedProcess(cmd, 1 if failed else 0, stdout="", stderr="XGetInputFocus failed\n" * failed)

        watcher.query = lambda timeout=60, titles=True: {}
        with mock.patch.object(spike, "run", run), mock.patch.object(spike.harness, "wait_until", instant_wait):
            self.assertEqual(watcher.confirm("7", [spike.KEY_NAME, "Return"]), "closed")
        self.assertEqual(sent, ["windowfocus", "type", "key"])  # what is pressed is unchanged; the failure is said
        notes = [line for line in watcher.timeline if "exited with status" in line]
        self.assertEqual(len(notes), 1, watcher.timeline)
        self.assertIn("window 7: xdotool type exited with status 1 XGetInputFocus failed", notes[0])

    def test_a_reconnect_whose_marionette_call_raises_is_kept(self):
        sent, report = self.run_loop(ReconnectLoopTest.LOST, reconnect_result=TimeoutError("no reply"), raises=TimeoutError)
        self.assertEqual(len(sent), 1)
        self.assertIn("no reply", report["error"])
        self.assertEqual(report["steps"]["reconnect_results"], ["sent, outcome unknown"])
        self.assertEqual(report["steps"]["reconnects_after_association"], 1)


class Pr1030RoundTwoTest(ThreadCheckedTest):
    """OpenCodeReview's round 2 on #1030 (and CodeRabbit's open threads): each test fails on its head a701358c."""

    run_main = RoundOneReviewTest.run_main
    run_loop = ReconnectLoopTest.run_loop
    ASSOCIATION = "KeePassXC - New key association request"
    ACCESS = "KeePassXC - Access request"
    SKIPPED = "timed out or could not start, and no key after it was sent"

    def watch_two_dialogs(self, run):
        """The real watch() and confirm() over an association and an access dialog, with xdotool's commands given to
        `run`. Returns the watcher."""
        watcher = spike.DialogWatcher({})
        looks = []

        def query(timeout=60, titles=True):
            looks.append(timeout)
            if len(looks) == 1:
                return {"7": self.ASSOCIATION, "8": self.ACCESS}
            if len(looks) > 3:  # the watcher's next poll, after both dialogs were confirmed
                watcher.stop.set()
            return {}

        watcher.query = query
        with (
            mock.patch.object(spike, "run", run),
            mock.patch.object(spike.harness, "wait_until", instant_wait),
            mock.patch.object(spike.time, "sleep", lambda s: None),
        ):
            watcher.run()
        return watcher

    def test_a_dialog_whose_key_presses_could_not_run_is_not_reported_as_confirmed(self):
        sent = []

        def run(cmd, stdin="", env=None, timeout=60):
            sent.append(cmd[1])
            if (cmd[1], cmd[-1]) in {("type", spike.KEY_NAME), ("windowfocus", "8")}:
                raise subprocess.TimeoutExpired(cmd, timeout)
            return xdotool_done(cmd)

        watcher = self.watch_two_dialogs(run)
        self.assertEqual(sent, ["windowfocus", "type", "windowfocus"])  # Return was sent to neither
        self.assertEqual(
            watcher.actions,
            [
                f"association dialog '{self.ASSOCIATION}': xdotool type {self.SKIPPED}",
                f"access dialog '{self.ACCESS}': xdotool windowfocus {self.SKIPPED}",
            ],
        )
        # An error status is noted only: Return exits 1 in every real run while the key is stored (#1034).
        failed = lambda cmd, *a, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="X error\n")  # noqa: E731
        watcher = self.watch_two_dialogs(failed)
        self.assertEqual(
            watcher.actions,
            [
                f"association dialog '{self.ASSOCIATION}': named key and confirmed",
                f"access dialog '{self.ACCESS}': pressed default button",
            ],
        )

    def test_a_window_query_that_fails_is_noted_by_the_real_query(self):
        watcher = spike.DialogWatcher({})
        searches = []

        def run(cmd, stdin="", env=None, timeout=60):
            searches.append(cmd[1])
            if len(searches) == 1:
                raise subprocess.TimeoutExpired(cmd, timeout)
            watcher.stop.set()  # the watcher stops on its next poll
            return xdotool_done(cmd)

        with mock.patch.object(spike, "run", run), mock.patch.object(spike.time, "sleep", lambda s: None):
            watcher.run()
        self.assertEqual(searches, ["search", "search"])
        self.assertIn("the X display could not be asked: xdotool search: TimeoutExpired", watcher.timeline[0])
        self.assertIn("the X display answers again", watcher.timeline[1])

    def test_a_failure_that_repeats_is_noted_once_and_each_change_of_cause_again(self):
        watcher = spike.DialogWatcher({})
        answers = iter(
            [
                subprocess.TimeoutExpired(["xdotool"], 60),
                subprocess.TimeoutExpired(["xdotool"], 12.5),  # another time budget, the same cause
                FileNotFoundError("xdotool"),
                subprocess.CompletedProcess(["xdotool"], 1, stdout="", stderr="serial 27\n"),
                subprocess.CompletedProcess(["xdotool"], 1, stdout="", stderr="serial 31\n"),  # stderr differs, same cause
                subprocess.CompletedProcess(["xdotool"], 0, stdout="", stderr=""),
                subprocess.TimeoutExpired(["xdotool"], 60),
            ]
        )

        def run(cmd, stdin="", env=None, timeout=60):
            answer = next(answers)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        with mock.patch.object(spike, "run", run):
            results = [watcher.query() for _ in range(7)]
        self.assertEqual(results, [None] * 5 + [{}, None])
        self.assertEqual(
            [line.split("s ", 1)[1] for line in watcher.timeline],
            [
                "the X display could not be asked: xdotool search: TimeoutExpired",
                "the X display could not be asked: xdotool search: FileNotFoundError",
                "the X display could not be asked: xdotool search exited with status 1",
                "the X display answers again",
                "the X display could not be asked: xdotool search: TimeoutExpired",
            ],
        )

    def test_a_look_whose_last_command_ends_past_its_time_could_not_ask_the_display(self):
        watcher = spike.DialogWatcher({})
        clock = [0.0]
        for windows, took in (("", {"search": 11}), ("1", {"search": 4, "getwindowname": 7})):
            with self.subTest(windows=windows):
                clock[0] = 0.0

                def run(cmd, stdin="", env=None, timeout=60, windows=windows, took=took):
                    clock[0] += took[cmd[1]]  # a command whose start took long: its own timeout did not bound that
                    return subprocess.CompletedProcess(cmd, 0, stdout=windows if cmd[1] == "search" else "w", stderr="")

                with mock.patch.object(spike, "run", run), mock.patch.object(spike.time, "monotonic", lambda: clock[0]):
                    self.assertIsNone(watcher.query(timeout=10))

    def test_a_reload_whose_reply_marionette_loses_is_counted(self):
        connected = {"text": f"KeePassXC-Browser is connected ... {spike.KEY_NAME}", "buttons": []}

        def popup(label):
            return dict(connected) if label == "before" else dict(CANNOT_CONNECT)

        _, report = self.run_loop(
            ReconnectLoopTest.LOST, popup=popup, reload_error=TimeoutError("reply lost"), raises=TimeoutError
        )
        self.assertIn("reply lost", report["error"])
        self.assertEqual(report["steps"]["popup_reloads_after_association"], 1)


class Pr1030RoundThreeTest(ThreadCheckedTest):
    """OpenCodeReview's round 3 on #1030: fails on its head ad429c41."""

    run_main = RoundOneReviewTest.run_main

    def test_an_interruption_while_the_fixture_server_shuts_down_still_leaves_the_report(self):
        # `main` wrote the report before the server's shutdown (the ExitStack's exit); #1030 moved that shutdown
        # before the report, so a Ctrl-C there must not take the report with it. The interruption is still raised.
        class Server:
            port = 1

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                raise KeyboardInterrupt

            def url(self, path):
                raise RuntimeError("boom")

        error, report = self.run_main(server=Server, raises=KeyboardInterrupt)
        self.assertIsInstance(error, KeyboardInterrupt)
        self.assertIsNotNone(report)
        self.assertIn("boom", report["error"])
        self.assertIn("KeyboardInterrupt", report["teardown_errors"][-1])
        self.assertIn("boom", json.loads(self.printed.getvalue())["error"])


class Issue1034Test(ThreadCheckedTest):
    """The robustness points of #1034 (left by round 1 to 3 of #1030): each test fails on main (361a2d5a)."""

    run_main = RoundOneReviewTest.run_main
    flow = ConnectLoopClaimsTest.flow

    def test_a_retry_keeps_the_tab_that_pressed_connect_once_a_dialog_is_taken(self):
        # Point 1: the watcher takes the dialog after the retry's unlocked look and before the close of the popup.
        result, events = self.flow(taken_at=2)
        self.assertEqual(events, ["connect", "taken"])  # nothing closed, opened or pressed after it
        self.assertEqual((result["answered"], result["attempts"]), (True, 1))
        self.assertIn("before Connect", result["log"][-1])

    def test_the_close_after_a_reload_is_refused_once_a_dialog_is_taken(self):
        # Point 1, round 3 of #1030: the dialog is taken during the Reload's pause.
        actions, allowed = [], [True]

        def guard(action, *args):
            if not (allowed.pop(0) if allowed else False):
                return False
            action(*args)
            return True

        with mock.patch.object(spike.time, "sleep", lambda s: None):
            result = spike.settle_popup(
                lambda: dict(CANNOT_CONNECT), lambda i: actions.append("reload"), lambda: actions.append("close"), guard=guard
            )
        self.assertEqual(actions, ["reload"])
        self.assertEqual((result["text"], result["reloads"]), (CANNOT_CONNECT["text"], 1))

    def test_the_dialogs_outcome_comes_by_its_deadline_with_time_for_the_last_look(self):
        # Point 3: a display that hangs, each search taking all the time it has.
        watcher = spike.DialogWatcher({})
        clock, searches = [0.0], []

        def run(cmd, stdin="", env=None, timeout=60):
            if cmd[1] != "search":
                return xdotool_done(cmd)
            searches.append(timeout)
            clock[0] += timeout
            raise subprocess.TimeoutExpired(cmd, timeout)

        # confirm() waits on its own clock since round 1 of #1044, and its pauses move this one.
        with on_a_clock(clock, run=run):
            self.assertEqual(watcher.confirm("7", [spike.KEY_NAME, "Return"]), "outcome unknown")
        self.assertLessEqual(clock[0], spike.CONFIRM_WAIT)
        # The first look ends when the last part of the wait starts, and a look in that part has what is left after
        # one pause.
        self.assertEqual(len(searches), 2, searches)
        self.assertAlmostEqual(searches[0], spike.CONFIRM_WAIT - spike.LAST_LOOK)
        self.assertAlmostEqual(searches[1], spike.LAST_LOOK - 0.3)

    def test_a_search_ended_by_a_signal_could_not_ask_the_display(self):
        # Point 4.
        watcher = spike.DialogWatcher({})
        for status, windows in ((-9, None), (1, {})):  # status 1 with nothing on stderr: a search that found nothing
            with (
                self.subTest(status=status),
                mock.patch.object(
                    spike, "run", lambda cmd, status=status, **kw: subprocess.CompletedProcess(cmd, status, "", "")
                ),
            ):
                self.assertEqual(watcher.query(), windows)
        self.assertIn("the X display could not be asked: xdotool search exited with status -9", watcher.timeline[0])

    def test_a_look_past_its_time_is_one_cause_whatever_its_time(self):
        # The round-3 note: in confirm() each look has less time, and that is not a new cause.
        watcher = spike.DialogWatcher({})
        clock = [0.0]

        def run(cmd, stdin="", env=None, timeout=60):
            clock[0] += 20
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(spike, "run", run), mock.patch.object(spike.time, "monotonic", lambda: clock[0]):
            self.assertEqual([watcher.query(timeout=10), watcher.query(timeout=3)], [None, None])
        notes = [line for line in watcher.timeline if "could not be asked" in line]
        self.assertEqual(len(notes), 1, watcher.timeline)
        self.assertIn("the look took longer than its time of 10.0 s", notes[0])

    def test_an_xdotool_error_keeps_the_first_line_of_stderr_too(self):
        # Point 2 is not changed (the keys still go on); the note names the X error as well as its serial.
        watcher = spike.DialogWatcher({})
        said = "X Error of failed request:  BadWindow (invalid Window parameter)\n  Major opcode of failed request:  20\n"
        said += "  Current serial number in output stream:  27\n"

        def run(cmd, stdin="", env=None, timeout=60):
            return subprocess.CompletedProcess(cmd, int(cmd[1] == "key"), stdout="", stderr=said if cmd[1] == "key" else "")

        watcher.query = lambda timeout=60, titles=True: {}
        with mock.patch.object(spike, "run", run), mock.patch.object(spike.harness, "wait_until", instant_wait):
            self.assertEqual(watcher.confirm("7", [spike.KEY_NAME, "Return"]), "closed")
        note = next(line for line in watcher.timeline if "exited with status" in line)
        self.assertIn("failed request:  BadWindow (invalid Window parameter)", note)
        self.assertIn("Current serial number in output stream:  27", note)

    def probes(self):
        """Patches that record the socket probes: (roots searched, extra)."""
        roots = []
        return roots, [
            lambda tmp: mock.patch.object(spike, "find_sockets", lambda paths: roots.append(list(paths)) or [Path("s")]),
            lambda tmp: mock.patch.object(spike, "can_connect", lambda path: False),
        ]

    def test_a_failure_before_keepassxc_started_probes_no_socket(self):
        # Point 5: the sockets under XDG_RUNTIME_DIR and the temporary folder are not this run's yet.
        roots, extra = self.probes()
        error, report = self.run_main(extra=extra)
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(roots, [])
        self.assertEqual(report["diagnostics_at_failure"], {"skipped": "this run did not start KeePassXC"})
        # Once this run has started KeePassXC, a failure reads them, in the runtime folder and the temporary one.
        roots, probes = self.probes()
        server, extra = started_then_failing()
        error, report = self.run_main(server=server, extra=extra + probes)
        self.assertIn("engine did not start", report["error"])
        self.assertIn(2, [len(found) for found in roots])
        self.assertEqual(report["diagnostics_at_failure"]["sockets"], {"s": False})

    def test_an_interruption_in_a_teardown_step_still_leaves_the_report_and_the_other_steps(self):
        # Point 6: the watcher's, the session's and a process's stop; the fixture server's is Pr1030RoundThreeTest.
        def interrupt():
            raise KeyboardInterrupt

        real_stop_watcher, real_stop_process = spike.stop_watcher, spike.stop_process

        def stop_watcher(watcher):
            real_stop_watcher(watcher)  # the watcher's thread is stopped, then the interruption comes
            interrupt()

        def stop_process(proc):
            real_stop_process(proc)
            if proc.name == "keepassxc":
                interrupt()

        for step in ("watcher", "session", "process"):
            with self.subTest(step=step):
                server, extra = started_then_failing(cleanup=interrupt if step == "session" else None)
                if step == "watcher":
                    extra.append(lambda tmp: mock.patch.object(spike, "stop_watcher", stop_watcher))
                if step == "process":
                    extra.append(lambda tmp: mock.patch.object(spike, "stop_process", stop_process))
                error, report = self.run_main(server=server, extra=extra, raises=KeyboardInterrupt)
                self.assertIsInstance(error, KeyboardInterrupt)
                self.assertIsNotNone(report)
                self.assertIn("engine did not start", report["error"])
                self.assertEqual([e for e in report["teardown_errors"] if "KeyboardInterrupt" in e], ["KeyboardInterrupt()"])
                self.assertEqual(FakeProcess.stopped, ["keepassxc", "Xvfb"])
                self.assertIn("engine did not start", json.loads(self.printed.getvalue())["error"])

    def test_no_temporary_folder_still_leaves_the_report(self):
        # Point 7: also with --artifacts given, which the parser's default no longer needs.
        def none():
            raise FileNotFoundError("No usable temporary directory found")

        no_temp = lambda tmp: mock.patch.object(spike.tempfile, "gettempdir", none)  # noqa: E731
        error, report = self.run_main(extra=[no_temp])
        self.assertIsInstance(error, FileNotFoundError)
        self.assertIn("No usable temporary directory", report["error"])
        no_artifacts = lambda tmp: mock.patch.object(sys, "argv", ["spike"])  # noqa: E731
        error, report = self.run_main(extra=[no_temp, no_artifacts])
        self.assertIsInstance(error, FileNotFoundError)
        self.assertIsNone(report)
        printed = json.loads(self.printed.getvalue())
        self.assertIn("No usable temporary directory", printed["error"])
        self.assertIn("no artifacts folder", printed["report_write_error"])

    def test_an_empty_runtime_variable_is_none_and_the_folder_made_for_it_is_removed(self):
        # Point 8.
        real_mkdtemp = tempfile.mkdtemp
        with tempfile.TemporaryDirectory() as outer:
            made = []

            def mkdtemp(prefix=None):
                made.append(real_mkdtemp(prefix=prefix, dir=outer))
                return made[-1]

            empty = lambda tmp: mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""})  # noqa: E731
            folders = lambda tmp: mock.patch.object(spike.tempfile, "mkdtemp", mkdtemp)  # noqa: E731
            error, report = self.run_main(extra=[empty, folders])
            self.assertIsInstance(error, RuntimeError)
            self.assertFalse(report["xdg_runtime_dir_preset"])
            self.assertTrue(any("nulavio-xdg-runtime-" in path for path in made), made)
            self.assertEqual([path for path in made if Path(path).exists()], [])


class Pr1044RoundOneTest(ThreadCheckedTest):
    """OpenCodeReview's round 1 on #1044: each test fails on its head 4ab17cbe."""

    run_main = RoundOneReviewTest.run_main

    def confirm_on_a_clock(self, step, closes_at=None, first_search=None):
        """confirm() of window 7 on a clock that its pauses and xdotool's commands move, `step` s each. The window is
        shown until `closes_at` s after the keys (never with None); `first_search`, when given, is the clock the
        first search ends at, past its time. Returns (outcome, the look times, the clock, the watcher)."""
        watcher = spike.DialogWatcher({})
        clock, looks = [0.0], []

        def run(cmd, stdin="", env=None, timeout=60):
            if cmd[1] == "search":
                looks.append(timeout)
            clock[0] = first_search if cmd[1] == "search" and first_search and len(looks) == 1 else clock[0] + step
            shown = cmd[1] != "search" or closes_at is None or clock[0] < closes_at
            return subprocess.CompletedProcess(cmd, 0, stdout="7" if shown else "", stderr="")

        with on_a_clock(clock, run=run):
            outcome = watcher.confirm("7", ["Return"])  # two commands of `step` before the keys are done
        return outcome, looks, clock[0] - 2 * step, watcher

    def test_a_dialog_that_closes_in_the_last_second_is_closed(self):
        # A display that answers at once: on 4ab17cbe the last look ended about 13.8 s after the keys.
        outcome, _, ended, watcher = self.confirm_on_a_clock(0.02, closes_at=14.5)
        self.assertEqual(outcome, "closed")
        self.assertLessEqual(ended, spike.CONFIRM_WAIT)
        outcome, _, ended, watcher = self.confirm_on_a_clock(0.02)
        self.assertEqual(outcome, "stayed open")
        self.assertLessEqual(ended, spike.CONFIRM_WAIT)
        said = next(line for line in watcher.timeline if "still open" in line)
        self.assertRegex(said, r"still open 14\.[89] s after it was confirmed")  # when the last look ended

    def test_a_look_that_ends_late_leaves_the_time_after_it_to_another_look(self):
        # A search whose start took until 14.8 s: on 4ab17cbe the wait paused past the deadline ("no time left").
        outcome, looks, ended, watcher = self.confirm_on_a_clock(0.02, closes_at=14.8, first_search=14.8)
        self.assertEqual(outcome, "closed")
        self.assertEqual(len(looks), 2)
        self.assertLessEqual(ended, spike.CONFIRM_WAIT)
        self.assertNotIn("no time left", " ".join(watcher.timeline))

    def test_a_display_that_last_answered_early_is_outcome_unknown(self):
        watcher = spike.DialogWatcher({})
        clock, answers = [0.0], iter([{"7": "KeePassXC - Association"}])
        watcher.query = lambda timeout=60, titles=True: next(answers, None)
        with on_a_clock(clock, run=lambda cmd, **kw: xdotool_done(cmd)):
            self.assertEqual(watcher.confirm("7", ["Return"]), "outcome unknown")
        self.assertLessEqual(clock[0], spike.CONFIRM_WAIT)

    def test_an_interrupted_diagnostic_still_leaves_the_picture(self):
        pictures = []

        def diagnostics(runtime, work):
            raise KeyboardInterrupt

        server, extra = started_then_failing()
        extra.append(lambda tmp: mock.patch.object(spike, "save_x_screenshot", lambda d, path, note: pictures.append(path.name)))
        error, report = self.run_main(diagnostics=diagnostics, server=server, extra=extra, raises=KeyboardInterrupt)
        self.assertIsInstance(error, KeyboardInterrupt)
        self.assertEqual(pictures, ["x-at-failure.png"])
        self.assertEqual(report["teardown_errors"], ["KeyboardInterrupt()"])
        self.assertEqual(FakeProcess.stopped, ["keepassxc", "Xvfb"])

    def test_an_interrupted_stop_of_the_watcher_keeps_what_it_got(self):
        def join(watcher, timeout=None):
            # The watcher really ends first, while `run` is still patched: left running, it could call the real
            # xdotool once run_main() has restored it (round 3 of #1044).
            threading.Thread.join(watcher, 5)
            watcher.note("seen before the interruption")
            raise KeyboardInterrupt

        server, extra = started_then_failing()
        extra.append(lambda tmp: mock.patch.object(spike.DialogWatcher, "join", join))
        error, report = self.run_main(server=server, extra=extra, raises=KeyboardInterrupt)
        self.assertIsInstance(error, KeyboardInterrupt)
        self.assertEqual(report["teardown_errors"], ["KeyboardInterrupt()"])
        self.assertTrue(any("seen before the interruption" in line for line in report["timeline"]), report)
        for key in ("keepassxc_windows_seen", "dialog_actions", "watcher_running_at_teardown"):
            self.assertIn(key, report)
        self.assertEqual(FakeProcess.stopped, ["keepassxc", "Xvfb"])


class Issue1524Test(ThreadCheckedTest):
    """A one-off "outcome unknown" in a loaded full unit run: another thread's pause moved the test's fake clock."""

    def test_another_thread_neither_moves_nor_reads_the_fake_clock(self):
        read, before = [], time.monotonic()
        with on_a_clock() as clock:
            other = threading.Thread(target=lambda: (spike.time.sleep(0.01), read.append(spike.time.monotonic())))
            other.start()
            other.join(5)
            self.assertEqual(clock[0], 0.0)  # on 0ff5692a the other thread's pause moved it to 0.01
            self.assertGreaterEqual(read[0], before + 0.01)  # the real clock, after a real pause
            spike.time.sleep(0.5)
            self.assertEqual((clock[0], spike.time.monotonic()), (0.5, 0.5))  # the test's own thread moves and reads it

    def test_a_test_own_monotonic_and_sleep_are_the_test_thread_only(self):
        # Pr1044RoundTwoTest's pauses oversleep and Pr1044RoundFourTest's reads move its clock. On 2e9a7e06 both
        # patched spike.time themselves, and another thread's 1 s pause in the wait gave them "outcome unknown" and a
        # single look; on_a_clock() had no `monotonic` or `sleep` for them.
        own, read, before = [], [], time.monotonic()
        with on_a_clock(monotonic=lambda: own.append("read") or 7.0, sleep=own.append) as clock:
            other = threading.Thread(target=lambda: (spike.time.sleep(0.01), read.append(spike.time.monotonic())))
            other.start()
            other.join(5)
            self.assertEqual(own, [])  # the other thread's pause and read reach neither of the test's own
            self.assertGreaterEqual(read[0], before + 0.01)  # the real clock, after a real pause
            spike.time.sleep(0.5)
            self.assertEqual((spike.time.monotonic(), own, clock[0]), (7.0, [0.5, "read"], 0.0))


class Issue1536Test(ThreadCheckedTest):
    """A watcher a test starts could outlive it unseen and be answered by a later test's fake `run` (#1536)."""

    def watcher_test(self, ends):
        """Runs a test that starts a watcher, which takes a dialog and confirms it until `release` is set; with `ends`
        the test stops it before it ends. Returns the test's result and the watcher, released and joined here."""
        watcher, release = spike.DialogWatcher({}), threading.Event()
        rounds = iter([{"7": "KeePassXC - New key association request"}])
        watcher.query = lambda timeout=60, titles=True: next(rounds, {})
        watcher.confirm = lambda wid, keys: "closed" if release.wait(5) else "stayed open"

        class Inner(ThreadCheckedTest):
            def test_a_watcher(inner):
                watcher.start()
                inner.assertTrue(spike.harness.wait_until(lambda: watcher.dialogs_taken() == 1, timeout=5, interval=0.05))
                if ends:
                    release.set()
                    spike.stop_watcher(watcher)

        result = unittest.TestResult()
        try:
            Inner("test_a_watcher").run(result)
        finally:
            release.set()
            watcher.join(5)  # this test is checked too
        return result, watcher

    def test_a_watcher_that_outlives_its_test_fails_that_test(self):
        result, watcher = self.watcher_test(ends=False)
        self.assertEqual((result.testsRun, result.errors, len(result.failures)), (1, [], 1))
        self.assertIn("threads this test started still run at its end", result.failures[0][1])
        self.assertIn("DialogWatcher", result.failures[0][1])
        self.assertTrue(watcher.stop.is_set())  # told to stop by the check: it takes no dialog more
        # A watcher stopped before its test ends passes.
        result, _ = self.watcher_test(ends=True)
        self.assertEqual((result.testsRun, result.errors, result.failures), (1, [], []))

    def test_the_fake_run_answers_the_test_own_thread_only(self):
        # On 51ecf20e on_a_clock() had no `run`: the tests patched spike.run for every thread, and a watcher left by an
        # earlier test had its search answered by the fake, which counted it as one of the test's looks.
        searches, answers = [], []

        def run(cmd, **kw):
            searches.append(cmd[1])
            return subprocess.CompletedProcess(cmd, 0, stdout="7", stderr="")

        leftover = spike.DialogWatcher({})
        with on_a_clock(run=run) as clock:
            other = threading.Thread(target=lambda: answers.append(leftover.query(timeout=1)))
            other.start()
            other.join(5)
            self.assertEqual((searches, answers, clock[0]), ([], [None], 0.0))  # nothing ran, a display not asked
            self.assertIn("could not be asked: xdotool search: OSError", leftover.timeline[-1])
            self.assertEqual(spike.DialogWatcher({}).query(timeout=1, titles=False), {"7": ""})  # the test's own thread
        self.assertEqual(searches, ["search"])


class Pr1044RoundTwoTest(ThreadCheckedTest):
    """The independent check of round 1 on #1044: a pause that sleeps longer than it asked."""

    def test_a_pause_that_oversleeps_starts_no_look_with_less_than_the_shortest_time(self):
        # Round 2 of #1044: each pause sleeps 0.2 s longer than it asked, as on a loaded runner. Without the check
        # before each look, the last look got a negative time, its search timed out, and the wait said "could not be
        # asked" and ended past the deadline.
        watcher = spike.DialogWatcher({})
        clock, looks = [0.0], []

        def run(cmd, stdin="", env=None, timeout=60):
            if cmd[1] == "search":
                looks.append(timeout)
                if timeout <= 0:
                    raise subprocess.TimeoutExpired(cmd, timeout)
            clock[0] += 0.02
            return subprocess.CompletedProcess(cmd, 0, stdout="7", stderr="")

        with on_a_clock(clock, sleep=lambda s: clock.__setitem__(0, clock[0] + s + 0.2), run=run):
            outcome = watcher.confirm("7", ["Return"])
        self.assertEqual(outcome, "stayed open")
        self.assertGreaterEqual(min(looks), spike.SHORTEST_LOOK)
        self.assertNotIn("could not be asked", " ".join(watcher.timeline))
        self.assertLessEqual(clock[0] - 0.04, spike.CONFIRM_WAIT + 0.2)  # only the last pause's oversleep is past it


class Pr1044RoundThreeTest(ThreadCheckedTest):
    """OpenCodeReview's second review on #1044 (round 3 here): each test fails on its head 46ab155f."""

    run_main = RoundOneReviewTest.run_main
    confirm_on_a_clock = Pr1044RoundOneTest.confirm_on_a_clock

    def test_with_no_time_for_a_pause_the_next_look_starts_at_once(self):
        # A search that ends 14.81 s after the keys, past its time: on 46ab155f no look followed ("outcome unknown").
        outcome, looks, ended, watcher = self.confirm_on_a_clock(0.02, closes_at=14.86, first_search=14.85)
        self.assertEqual(outcome, "closed")
        self.assertEqual(len(looks), 2)
        self.assertGreaterEqual(min(looks), spike.SHORTEST_LOOK)
        self.assertLessEqual(ended, spike.CONFIRM_WAIT)
        # The same search with the dialog closing a little later: the looks go on without a pause while the shortest
        # time is left, and the last of them sees it closed.
        outcome, looks, ended, watcher = self.confirm_on_a_clock(0.02, closes_at=14.94, first_search=14.85)
        self.assertEqual(outcome, "closed")
        self.assertGreater(len(looks), 2)
        self.assertGreaterEqual(min(looks), spike.SHORTEST_LOOK)
        self.assertLessEqual(ended, spike.CONFIRM_WAIT)
        # Still open at the end: the last look that fits says so, and when it ended.
        outcome, looks, ended, watcher = self.confirm_on_a_clock(0.02, first_search=14.85)
        self.assertEqual(outcome, "stayed open")
        self.assertLessEqual(ended, spike.CONFIRM_WAIT)
        self.assertRegex(next(line for line in watcher.timeline if "still open" in line), r"still open 14\.[89] s after")
        # Declared: a dialog that closes after the last look that fits before the deadline has started is "stayed open".
        outcome, looks, ended, watcher = self.confirm_on_a_clock(0.02, closes_at=14.96, first_search=14.85)
        self.assertEqual(outcome, "stayed open")
        self.assertLessEqual(ended, spike.CONFIRM_WAIT)

    def test_a_look_that_takes_no_time_ends_the_looks_without_a_pause(self):
        # The looks without a pause stop on a look that did not move the clock: no endless loop.
        watcher = spike.DialogWatcher({})
        clock, looks = [0.0], []

        def query(timeout=60, titles=True):
            looks.append(timeout)
            return {"7": "KeePassXC - Association"}

        watcher.query = query
        with on_a_clock(clock, run=lambda cmd, **kw: xdotool_done(cmd)):
            self.assertEqual(watcher.confirm("7", ["Return"]), "stayed open")
        self.assertLessEqual(clock[0], spike.CONFIRM_WAIT)
        self.assertLess(len(looks), 60)

    def test_a_look_that_would_start_just_before_the_last_second_waits_for_it(self):
        # A display that loses every search sent before the last second and answers the ones after it. On 46ab155f a
        # look that started 0.07 s before that second had all of it, and hung through it ("outcome unknown").
        watcher = spike.DialogWatcher({})
        clock, starts, keys = [0.0], [], []

        def run(cmd, stdin="", env=None, timeout=60):
            if cmd[1] == "search":
                starts.append(clock[0] - keys[0])
                if len(starts) == 1:
                    clock[0] = keys[0] + 13.61  # then a window name (0.02) and a pause (0.3): 13.93 s after the keys
                    return subprocess.CompletedProcess(cmd, 0, stdout="7", stderr="")
                if starts[-1] < spike.CONFIRM_WAIT - spike.LAST_LOOK:
                    clock[0] += timeout
                    raise subprocess.TimeoutExpired(cmd, timeout)
                clock[0] += 0.02
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")  # by then the dialog has closed
            clock[0] += 0.02
            if cmd[1] == "key":
                keys.append(clock[0])
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with on_a_clock(clock, run=run):
            self.assertEqual(watcher.confirm("7", ["Return"]), "closed")
        self.assertAlmostEqual(starts[1], spike.CONFIRM_WAIT - spike.LAST_LOOK)
        self.assertLessEqual(clock[0] - keys[0], spike.CONFIRM_WAIT)

    def test_the_watcher_is_reported_running_as_it_was_read_before_its_lists(self):
        # A watcher that ends between the copies and the reading: on 46ab155f, the report said it had stopped and left
        # out what it added last.
        watcher = spike.DialogWatcher({})

        def ends_now():
            watcher.timeline.append("window 7 closed")
            return False

        watcher.is_alive = ends_now
        report = spike.watcher_report(watcher)
        self.assertFalse(report["watcher_running_at_teardown"])
        self.assertIn("window 7 closed", report["timeline"])
        # A stop that times out: the note and the report come from the same reading, also if the watcher then ends.
        watcher = spike.DialogWatcher({})
        readings = iter([True, True, False])
        watcher.is_alive = lambda: next(readings, False)
        watcher.join = lambda timeout=None: None
        report = spike.stop_watcher(watcher, timeout=0)
        self.assertTrue(any("the timeline ends unfinished" in line for line in report["timeline"]))
        self.assertTrue(report["watcher_running_at_teardown"])

    def test_an_interrupted_stop_reports_the_watcher_as_it_was_read(self):
        # The interrupted stop's note and flag come from one reading too: on 46ab155f the note said the timeline ends
        # unfinished and the flag that the watcher had stopped.
        readings = []

        def join(watcher, timeout=None):
            threading.Thread.join(watcher, 5)  # ended while `run` is still patched
            readings.extend([True, False])  # still running when read, ended right after
            raise KeyboardInterrupt

        def is_alive(watcher):
            return readings.pop(0) if readings else threading.Thread.is_alive(watcher)

        server, extra = started_then_failing()
        extra.append(lambda tmp: mock.patch.object(spike.DialogWatcher, "join", join))
        extra.append(lambda tmp: mock.patch.object(spike.DialogWatcher, "is_alive", is_alive))
        error, report = self.run_main(server=server, extra=extra, raises=KeyboardInterrupt)
        self.assertIsInstance(error, KeyboardInterrupt)
        self.assertTrue(any("the timeline ends unfinished" in line for line in report["timeline"]), report)
        self.assertTrue(report["watcher_running_at_teardown"])

    def test_an_interrupted_removal_of_the_work_folder_still_leaves_the_report(self):
        removed, real_rmtree = [], spike.shutil.rmtree

        def rmtree(path, ignore_errors=False):
            if not removed:
                removed.append(path)
                raise KeyboardInterrupt
            removed.append(path)
            real_rmtree(path, ignore_errors)

        error, report = self.run_main(
            raises=KeyboardInterrupt, extra=[lambda tmp: mock.patch.object(spike.shutil, "rmtree", rmtree)]
        )
        self.assertIsInstance(error, KeyboardInterrupt)
        self.assertIsNotNone(report)
        self.assertEqual(len(removed), 2, removed)  # the work folder, then this run's XDG_RUNTIME_DIR
        self.assertIn("KeyboardInterrupt()", report["teardown_errors"])

    def test_an_interrupted_write_of_the_report_still_prints_it(self):
        error, written = self.run_main(raises=KeyboardInterrupt, extra=Issue1065Test.half_write())
        self.assertIsInstance(error, KeyboardInterrupt)
        self.assertIsNone(written)
        printed = json.loads(self.printed.getvalue())
        self.assertEqual(printed["report_write_error"], "KeyboardInterrupt()")
        self.assertIn("boom", printed["error"])


class Pr1044RoundFourTest(ThreadCheckedTest):
    """OpenCodeReview's third review on #1044 (round 4 here): each test fails on its head b2509601."""

    def test_a_search_that_saw_the_dialog_gone_is_not_lost_to_a_slow_title_lookup(self):
        # The first search hangs until the last second, and each window's title then takes 0.75 s. On b2509601 the
        # search 14.35 s after the keys saw the dialog gone, its title lookups ran past the deadline, and the outcome
        # was "outcome unknown". main gave every look 1 s or more and said "closed", after the deadline.
        watcher = spike.DialogWatcher({})
        clock, searches = [0.0], []

        def run(cmd, stdin="", env=None, timeout=60):
            if cmd[1] == "search":
                searches.append(clock[0])
                if len(searches) == 1:
                    clock[0] += timeout
                    raise subprocess.TimeoutExpired(cmd, timeout)
                clock[0] += 0.05
                return subprocess.CompletedProcess(cmd, 0, stdout="9" if clock[0] >= 14.2 else "7 9", stderr="")
            if cmd[1] == "getwindowname":
                if timeout < 0.75:
                    clock[0] += timeout
                    raise subprocess.TimeoutExpired(cmd, timeout)
                clock[0] += 0.75
                return subprocess.CompletedProcess(cmd, 0, stdout="KeePassXC", stderr="")
            return xdotool_done(cmd)

        with on_a_clock(clock, run=run):
            self.assertEqual(watcher.confirm("7", ["Return"]), "closed")
        self.assertLessEqual(clock[0], spike.CONFIRM_WAIT)
        # The watcher's own looks still read the titles.
        with on_a_clock(clock, run=run):
            self.assertEqual(watcher.query(), {"9": "KeePassXC"})

    def test_a_look_started_before_the_last_second_does_not_say_stayed_open(self):
        # The first look saw the dialog and ended just before the last second, and confirm() read the clock just after
        # it; every later look failed. On b2509601 that early look was the "stayed open" evidence.
        watcher = spike.DialogWatcher({})
        clock, reads, looks = [0.0], [], []

        def monotonic():
            if reads:
                clock[0] += reads.pop()
            return clock[0]

        def query(timeout=60, titles=True):
            looks.append(clock[0])
            if len(looks) == 1:
                clock[0] = spike.CONFIRM_WAIT - spike.LAST_LOOK - 0.0005
                reads.append(0.001)
                return {"7": "KeePassXC - Association"}
            clock[0] += timeout
            return None

        watcher.query = query
        with on_a_clock(clock, monotonic=monotonic, run=lambda cmd, **kw: xdotool_done(cmd)):
            self.assertEqual(watcher.confirm("7", ["Return"]), "outcome unknown")
        self.assertGreater(len(looks), 1)
        self.assertLessEqual(clock[0], spike.CONFIRM_WAIT)


class Issue1065Test(ThreadCheckedTest):
    """#1065: an interrupted write of report.json never leaves one that does not parse. The interruption tests fail on
    main 055cfd4f, where report.json was written in place with Path.write_text; the last two guard what that write
    already did (the file's mode, a report path that is a folder). The files are read when main() prints the report:
    run_main removes the folder after main() returns. Issue1065EveryStepTest interrupts each step of the write once."""

    run_main = RoundOneReviewTest.run_main

    @staticmethod
    def half_write():
        """Patches (for run_main's `extra`) that write half of the report and then raise KeyboardInterrupt, as a Ctrl-C
        in the middle of the write: through Path.write_text (the write before #1065) and through the file the atomic
        write opens (os.fdopen)."""
        real_write_text, real_fdopen = Path.write_text, os.fdopen

        def write_text(path, data, *args, **kwargs):
            if path.name.startswith(("report.json", ".report.json")):
                real_write_text(path, data[: len(data) // 2], *args, **kwargs)
                raise KeyboardInterrupt
            return real_write_text(path, data, *args, **kwargs)

        class HalfWriter:
            def __init__(self, handle):
                self.handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.handle.close()
                return False

            def write(self, data):
                self.handle.write(data[: len(data) // 2])
                self.handle.flush()
                raise KeyboardInterrupt

            def __getattr__(self, name):
                return getattr(self.handle, name)

        def fdopen(fd, *args, **kwargs):
            return HalfWriter(real_fdopen(fd, *args, **kwargs))

        return [
            lambda tmp: mock.patch.object(Path, "write_text", write_text),
            lambda tmp: mock.patch.object(spike.os, "fdopen", fdopen),
        ]

    def interrupted_at(self, name):
        """A patch of spike.os.<name> that raises KeyboardInterrupt, as a Ctrl-C at that point of the write."""

        def interrupt(*args, **kwargs):
            raise KeyboardInterrupt

        return lambda tmp: mock.patch.object(spike.os, name, interrupt)

    def leftovers(self, artifacts):
        return sorted(p.name for p in artifacts.iterdir() if p.name != "report.json") if artifacts.is_dir() else []

    def run_and_look(self, extra, prepare=None):
        """run_main, interrupted by `extra`: returns (report.json as text or None, files left besides it)."""
        seen = {}

        def keep(artifacts):
            seen["artifacts"] = artifacts
            if prepare:
                prepare(artifacts)

        captured = {}
        real_print = print

        def print_and_capture(*args, **kwargs):
            artifacts = seen["artifacts"]
            path = artifacts / "report.json"
            captured["text"] = path.read_text() if path.is_file() else None
            captured["left"] = self.leftovers(artifacts)
            real_print(*args, **kwargs)

        error, _ = self.run_main(
            raises=KeyboardInterrupt,
            prepare=keep,
            extra=[*extra, lambda tmp: mock.patch("builtins.print", print_and_capture)],
        )
        self.assertIsInstance(error, KeyboardInterrupt)
        printed = json.loads(self.printed.getvalue())  # the log still has the whole report
        self.assertEqual(printed["report_write_error"], "KeyboardInterrupt()")  # the interruption hit the write
        self.assertIn("boom", printed["error"])
        return captured["text"], captured["left"]

    def test_a_write_interrupted_halfway_leaves_no_report_that_does_not_parse(self):
        text, left = self.run_and_look(self.half_write())
        self.assertIsNone(text)
        self.assertEqual(left, [])  # the temporary file is removed too

    def test_an_interruption_at_each_later_point_leaves_no_report_that_does_not_parse(self):
        # fsync and link only exist in the atomic write: on main the write ends without them, so the half write
        # stands in for the before (the test above). link publishes the new report since round 6 of #1118.
        for name in ("fsync", "link"):
            with self.subTest(interrupted_at=name):
                text, left = self.run_and_look([self.interrupted_at(name)])
                self.assertIsNone(text)
                self.assertEqual(left, [])

    def test_a_write_over_an_earlier_report_interrupted_at_every_attempt_is_in_place(self):
        # Round 6 of #1118 (the coordinator's decision, open to the maintainer's veto): a report already there is
        # written in place, exactly as main did, so everything about that file stays. Until 7240c95c the writer's own
        # plain report was replaced atomically here. Since #1065's fix a write an interruption ends is made again
        # (Issue1065EveryStepTest); this half write interrupts every one of them, so the last can still leave the
        # report partial, and the step's log says the write failed and holds the whole report.
        earlier = {"steps": {}, "earlier": True}
        seen = {}

        def prepare(artifacts):
            artifacts.mkdir(parents=True)
            (artifacts / "report.json").write_text(json.dumps(earlier))
            seen["inode"] = (artifacts / "report.json").stat().st_ino
            seen["artifacts"] = artifacts

        real_print = print

        def print_and_look(*args, **kwargs):
            path = seen["artifacts"] / "report.json"
            seen["looked"] = (path.read_text(), path.stat().st_ino, self.leftovers(seen["artifacts"]))
            path.unlink()  # run_main parses what is left; this test only reads it
            real_print(*args, **kwargs)

        error, _ = self.run_main(
            raises=KeyboardInterrupt,
            prepare=prepare,
            extra=[*self.half_write(), lambda tmp: mock.patch("builtins.print", print_and_look)],
        )
        text, inode, left = seen["looked"]
        self.assertIsInstance(error, KeyboardInterrupt)
        self.assertEqual(json.loads(self.printed.getvalue())["report_write_error"], "KeyboardInterrupt()")
        self.assertNotEqual(text, json.dumps(earlier))  # written into, not kept
        self.assertEqual((inode, left), (seen["inode"], []))  # the same file; no temporary one

    def test_a_written_report_parses_leaves_no_temporary_file_and_is_readable_by_others(self):
        seen = {}
        real_print = print

        def print_and_capture(*args, **kwargs):
            path = seen["artifacts"] / "report.json"
            seen["mode"] = path.stat().st_mode & 0o777
            seen["left"] = self.leftovers(seen["artifacts"])
            real_print(*args, **kwargs)

        old_umask = os.umask(0o022)
        try:
            error, report = self.run_main(
                prepare=lambda artifacts: seen.update(artifacts=artifacts),
                extra=[lambda tmp: mock.patch("builtins.print", print_and_capture)],
            )
        finally:
            os.umask(old_umask)
        self.assertIsInstance(error, RuntimeError)
        self.assertIn("boom", report["error"])
        self.assertNotIn("report_write_error", report)
        self.assertEqual(seen["left"], [])
        # As Path.write_text made it (0666 less the umask): CI uploads it as another user than the step's (#1065).
        self.assertEqual(seen["mode"], 0o644)

    def test_a_report_path_that_is_a_folder_leaves_no_temporary_file(self):
        seen = {}

        def prepare(artifacts):
            seen["artifacts"] = artifacts
            (artifacts / "report.json").mkdir(parents=True)

        real_print = print

        def print_and_capture(*args, **kwargs):
            seen["left"] = self.leftovers(seen["artifacts"])
            real_print(*args, **kwargs)

        error, _ = self.run_main(prepare=prepare, extra=[lambda tmp: mock.patch("builtins.print", print_and_capture)])
        self.assertIsInstance(error, RuntimeError)
        self.assertIn("report_write_error", json.loads(self.printed.getvalue()))
        self.assertEqual(seen["left"], [])


class Pr1118RoundOneTest(ThreadCheckedTest):
    """Round 1 of #1118 (OpenCodeReview on 49a87553): the atomic write of report.json keeps what the in-place write did
    and opens no entry that is already there. Each test fails on 49a87553."""

    run_main = RoundOneReviewTest.run_main

    def run_capturing(self, look, prepare=None, extra=(), raises=True):
        """run_main; `look(artifacts)` runs when main() prints the report, before run_main removes the folder."""
        seen = {}
        real_print = print

        def keep(artifacts):
            seen["artifacts"] = artifacts
            if prepare:
                prepare(artifacts)

        def print_and_look(*args, **kwargs):
            seen["looked"] = look(seen["artifacts"])
            real_print(*args, **kwargs)

        error, _ = self.run_main(
            raises=raises,
            prepare=keep,
            extra=[*extra, lambda tmp: mock.patch("builtins.print", print_and_look)],
        )
        return error, json.loads(self.printed.getvalue()), seen["looked"]

    @staticmethod
    def earlier_report(mode):
        def prepare(artifacts):
            artifacts.mkdir(parents=True)
            path = artifacts / "report.json"
            path.write_text(json.dumps({"steps": {}, "earlier": True}))
            path.chmod(mode)

        return prepare

    def test_an_entry_at_the_temporary_name_is_never_opened(self):
        # A hard link to another file at the temporary name (the earlier PID-only name, and the new name with its random
        # part pinned): the write must neither truncate nor publish that file.
        def prepare(artifacts):
            artifacts.mkdir(parents=True)
            victim = artifacts.parent / "victim"
            victim.write_text("not the report")
            for name in (f".report.json.{os.getpid()}.part", f".report.json.{os.getpid()}.feedface.part"):
                os.link(victim, artifacts / name)

        error, printed, victim = self.run_capturing(
            lambda artifacts: (artifacts.parent / "victim").read_text(),
            prepare=prepare,
            extra=[lambda tmp: mock.patch("secrets.token_hex", lambda n=None: "feedface")],
        )
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(victim, "not the report")
        # Since round 6 a temporary file that cannot be made writes the new report in place, as main did.
        self.assertNotIn("report_write_error", printed)

    def test_an_earlier_report_keeps_its_mode(self):
        old_umask = os.umask(0o022)
        try:
            error, printed, mode = self.run_capturing(
                lambda artifacts: (artifacts / "report.json").stat().st_mode & 0o777,
                prepare=self.earlier_report(0o600),
            )
        finally:
            os.umask(old_umask)
        self.assertIsInstance(error, RuntimeError)
        self.assertNotIn("report_write_error", printed)
        self.assertEqual(mode, 0o600)  # as the in-place write left it, not 0644 from the umask

    @unittest.skipIf(os.geteuid() == 0, "root writes every file")
    def test_a_read_only_earlier_report_is_not_replaced(self):
        error, printed, looked = self.run_capturing(
            lambda artifacts: ((artifacts / "report.json").read_text(), Issue1065Test.leftovers(None, artifacts)),
            prepare=self.earlier_report(0o444),
        )
        text, left = looked
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(json.loads(text), {"steps": {}, "earlier": True})
        self.assertIn("PermissionError", printed["report_write_error"])
        self.assertEqual(left, [])

    def test_an_interruption_after_the_rename_is_not_a_failed_write(self):
        real_fsync = os.fsync

        def fsync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):  # the folder's sync, after the rename
                raise KeyboardInterrupt
            return real_fsync(fd)

        error, printed, text = self.run_capturing(
            lambda artifacts: (artifacts / "report.json").read_text(),
            extra=[lambda tmp: mock.patch.object(spike.os, "fsync", fsync)],
            raises=KeyboardInterrupt,
        )
        self.assertIsInstance(error, KeyboardInterrupt)  # still raised, after the report is printed
        self.assertNotIn("report_write_error", printed)
        self.assertIn("boom", json.loads(text)["error"])  # the file is this run's report


def acl_blob(*entries: tuple[int, int, int]) -> bytes:
    """A POSIX ACL as the kernel stores it in system.posix_acl_*: version 2, then (tag, permissions, id) entries."""
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)


NO_ID = 0xFFFFFFFF
ACCESS_ACL = "system.posix_acl_access"
# user::rw-, user:<the test's own uid>:r--, group::r--, mask::r--, other::--- (mode 0640); an id that is mapped in any
# user namespace the tests run in
NAMED_USER_ACL = acl_blob((0x01, 6, NO_ID), (0x02, 4, os.geteuid()), (0x04, 4, NO_ID), (0x10, 4, NO_ID), (0x20, 0, NO_ID))
SECONDARY_GROUPS = [g for g in os.getgroups() if g != os.getegid()]


class Pr1118RoundTwoTest(ThreadCheckedTest):
    """Round 2 of #1118 (OpenCodeReview on d86f2ed8): what a replaced report keeps, the entries that are not replaced,
    the interruption that comes as the rename returns and the descriptor of a write that fails. Each test fails on
    d86f2ed8 but the two that guard a mode already kept there (a wider earlier mode, a new report's umask); the ACL and
    group ones are skipped where the file system or the user's groups cannot show it."""

    run_main = RoundOneReviewTest.run_main
    run_capturing = Pr1118RoundOneTest.run_capturing
    earlier_report = staticmethod(Pr1118RoundOneTest.earlier_report)
    EARLIER: typing.ClassVar[dict] = {"steps": {}, "earlier": True}

    def report_and_left(self, artifacts):
        return (artifacts / "report.json").read_text(), Issue1065Test.leftovers(None, artifacts)

    def set_acl(self, path, name, blob):
        try:
            os.setxattr(path, name, blob)
        except OSError as exc:
            if exc.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):
                self.skipTest("this file system has no POSIX ACLs")
            raise

    def staging_modes(self):
        """A patch of os.open that records the mode each temporary file has when it is created; returns (patch, modes)."""
        real_open, modes = os.open, []

        def recording_open(path, flags, mode=0o777, *args, **kwargs):
            fd = real_open(path, flags, mode, *args, **kwargs)
            if str(path).endswith(".part"):
                modes.append(os.fstat(fd).st_mode & 0o777)
            return fd

        return (lambda tmp: mock.patch.object(spike.os, "open", recording_open)), modes

    def test_a_replacement_is_not_readable_by_others_before_its_data_is_written(self):
        patch, modes = self.staging_modes()
        old_umask = os.umask(0o022)
        try:
            error, printed, mode = self.run_capturing(
                lambda artifacts: (artifacts / "report.json").stat().st_mode & 0o777,
                prepare=self.earlier_report(0o600),
                extra=[patch],
            )
        finally:
            os.umask(old_umask)
        self.assertIsInstance(error, RuntimeError)
        self.assertNotIn("report_write_error", printed)
        # 0644 from the umask on d86f2ed8; a 0600 staging file until 7240c95c; since round 6 a report already there is
        # written in place, so no other file holds its data.
        self.assertEqual(modes, [])
        self.assertEqual(mode, 0o600)

    def test_a_replacement_gets_a_wider_earlier_mode_after_its_data(self):
        old_umask = os.umask(0o022)
        try:
            _, printed, mode = self.run_capturing(
                lambda artifacts: (artifacts / "report.json").stat().st_mode & 0o777,
                prepare=self.earlier_report(0o664),
            )
        finally:
            os.umask(old_umask)
        self.assertNotIn("report_write_error", printed)
        self.assertEqual(mode, 0o664)

    def test_a_new_report_is_still_made_with_the_umask(self):
        patch, modes = self.staging_modes()
        old_umask = os.umask(0o022)
        try:
            _, printed, mode = self.run_capturing(
                lambda artifacts: (artifacts / "report.json").stat().st_mode & 0o777, extra=[patch]
            )
        finally:
            os.umask(old_umask)
        self.assertNotIn("report_write_error", printed)
        self.assertEqual((modes, mode), ([0o644], 0o644))

    @unittest.skipUnless(SECONDARY_GROUPS, "the user has no second group to give the earlier report")
    def test_a_replacement_keeps_the_earlier_group(self):
        def prepare(artifacts):
            self.earlier_report(0o660)(artifacts)
            os.chown(artifacts / "report.json", -1, SECONDARY_GROUPS[0])

        _, printed, owner = self.run_capturing(
            lambda artifacts: ((p := (artifacts / "report.json").stat()).st_uid, p.st_gid, p.st_mode & 0o777),
            prepare=prepare,
        )
        self.assertNotIn("report_write_error", printed)
        self.assertEqual(owner, (os.geteuid(), SECONDARY_GROUPS[0], 0o660))  # the step's own group on d86f2ed8

    def test_a_replacement_keeps_the_earlier_access_acl(self):
        def prepare(artifacts):
            self.earlier_report(0o640)(artifacts)
            self.set_acl(artifacts / "report.json", ACCESS_ACL, NAMED_USER_ACL)

        _, printed, looked = self.run_capturing(
            lambda artifacts: (
                os.getxattr(artifacts / "report.json", ACCESS_ACL),
                (artifacts / "report.json").stat().st_mode & 0o777,
            ),
            prepare=prepare,
        )
        self.assertNotIn("report_write_error", printed)
        self.assertEqual(looked, (NAMED_USER_ACL, 0o640))  # no ACL on d86f2ed8

    def test_a_replacement_drops_an_acl_inherited_from_the_folder(self):
        def prepare(artifacts):
            self.earlier_report(0o640)(artifacts)
            self.set_acl(artifacts, "system.posix_acl_default", NAMED_USER_ACL)

        def look(artifacts):
            try:
                return os.getxattr(artifacts / "report.json", ACCESS_ACL)
            except OSError as exc:
                return errno.errorcode[exc.errno]

        _, printed, acl = self.run_capturing(look, prepare=prepare)
        self.assertNotIn("report_write_error", printed)
        self.assertEqual(acl, "ENODATA")  # the earlier report had none; d86f2ed8 published the folder's

    def test_a_report_that_is_a_link_is_neither_followed_nor_replaced(self):
        def prepare(artifacts):
            artifacts.mkdir(parents=True)
            (artifacts.parent / "collected.json").write_text('{"collected": true}')  # run_main reads it
            (artifacts / "report.json").symlink_to(artifacts.parent / "collected.json")

        error, printed, looked = self.run_capturing(
            lambda artifacts: (
                (artifacts / "report.json").is_symlink(),
                (artifacts.parent / "collected.json").read_text(),
                Issue1065Test.leftovers(None, artifacts),
            ),
            prepare=prepare,
        )
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(looked, (True, '{"collected": true}', []))  # d86f2ed8 replaced the link with the report
        self.assertIn("not a regular file", printed["report_write_error"])

    def test_an_interruption_as_the_rename_returns_is_not_a_failed_write(self):
        real_link = os.link  # the publication since round 6 (os.replace before)

        def link(source, target, **dir_fds):  # the folder's descriptor since round 3
            real_link(source, target, **dir_fds)
            raise KeyboardInterrupt

        error, printed, looked = self.run_capturing(
            self.report_and_left,
            extra=[lambda tmp: mock.patch.object(spike.os, "link", link)],
            raises=KeyboardInterrupt,
        )
        text, left = looked
        self.assertIsInstance(error, KeyboardInterrupt)  # still raised, after the report is printed
        self.assertNotIn("report_write_error", printed)  # set on d86f2ed8
        self.assertIn("boom", json.loads(text)["error"])
        self.assertEqual(left, [])

    def test_a_write_that_fails_before_fdopen_takes_the_descriptor_closes_it(self):
        real_open, staged = os.open, {}

        def recording_open(path, flags, mode=0o777, *args, **kwargs):
            fd = real_open(path, flags, mode, *args, **kwargs)
            if str(path).endswith(".part"):
                staged.update(fd=fd, ino=os.fstat(fd).st_ino)
            return fd

        real_fdopen = os.fdopen

        def fdopen(fd, *args, **kwargs):
            if os.readlink(f"/proc/self/fd/{fd}").endswith(".part"):
                raise OSError(errno.ENOMEM, "Cannot allocate memory")
            return real_fdopen(fd, *args, **kwargs)

        def still_open(artifacts):
            try:
                return os.fstat(staged["fd"]).st_ino == staged["ino"]
            except OSError:
                return False

        try:
            error, printed, leaked = self.run_capturing(
                still_open,
                extra=[
                    lambda tmp: mock.patch.object(spike.os, "open", recording_open),
                    lambda tmp: mock.patch.object(spike.os, "fdopen", fdopen),
                ],
            )
        finally:
            if staged and still_open(None):
                os.close(staged["fd"])  # d86f2ed8 left it open
        self.assertIsInstance(error, RuntimeError)
        self.assertNotIn("report_write_error", printed)  # since round 6: written in place after the failure, as main
        self.assertFalse(leaked)

    @unittest.skipIf(os.geteuid() == 0, "root writes in every folder")
    def test_a_folder_that_cannot_take_new_files_still_runs_the_step(self):
        # Round 1 stopped the step at setup here; a folder holding writable files the step overwrites could run it on
        # main, so it runs again. Since round 5 the writable report there is written in place, as on main; 734726f2
        # left it, with "cannot take the new file that replaces report.json".
        seen = {}

        def prepare(artifacts):
            self.earlier_report(0o644)(artifacts)
            seen["inode"] = (artifacts / "report.json").stat().st_ino
            artifacts.chmod(0o555)

        def look(artifacts):
            artifacts.chmod(0o755)  # given back so run_main can remove the folder
            return (*self.report_and_left(artifacts), (artifacts / "report.json").stat().st_ino)

        error, printed, looked = self.run_capturing(look, prepare=prepare)
        text, left, inode = looked
        self.assertIsInstance(error, RuntimeError)  # the step's own failure, not the folder's (PermissionError)
        self.assertIn("boom", printed["error"])
        self.assertNotIn("report_write_error", printed)
        self.assertIn("boom", json.loads(text)["error"])
        self.assertEqual((inode, left), (seen["inode"], []))  # in place


class Pr1118RoundThreeTest(ThreadCheckedTest):
    """Round 3 of #1118 (OpenCodeReview and CodeRabbit on 942ba2f3): what changes while the new report is written. Main
    wrote report.json in place, so it followed such a change; each of these tests fails on 942ba2f3, which published its
    report over it, mixed two states or stranded its temporary file. The last test pins a setgid bit the kernel clears
    to main's outcome (round 4)."""

    run_main = RoundOneReviewTest.run_main
    run_capturing = Pr1118RoundOneTest.run_capturing
    earlier_report = staticmethod(Pr1118RoundOneTest.earlier_report)
    report_and_left = Pr1118RoundTwoTest.report_and_left
    EARLIER: typing.ClassVar[dict] = Pr1118RoundTwoTest.EARLIER

    @staticmethod
    def while_written(change):
        """A patch of os.fsync that runs `change(artifacts)` once, at the sync of the staged file: after the checks of
        the earlier entry, before the rename."""
        real_fsync = os.fsync

        def make(tmp):
            artifacts, done = Path(tmp) / "artifacts", []

            def fsync(fd):
                if not done and stat.S_ISREG(os.fstat(fd).st_mode):
                    done.append(True)
                    change(artifacts)
                return real_fsync(fd)

            return mock.patch.object(spike.os, "fsync", fsync)

        return make

    def test_a_read_only_report_that_appears_while_the_new_one_is_written_is_left(self):
        def plant(artifacts):
            (artifacts / "report.json").write_text(json.dumps(self.EARLIER))
            (artifacts / "report.json").chmod(0o444)

        error, printed, looked = self.run_capturing(self.report_and_left, extra=[self.while_written(plant)])
        text, left = looked
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(json.loads(text), self.EARLIER)  # 942ba2f3 replaced it; main's write was refused
        # Since round 6 the link finds it (EEXIST) and the write goes in place, where the kernel refuses it, as main.
        self.assertIn("PermissionError", printed["report_write_error"])
        self.assertEqual(left, [])

    def test_a_link_that_appears_while_the_report_is_written_is_neither_followed_nor_replaced(self):
        def plant(artifacts):
            (artifacts.parent / "collected.json").write_text('{"collected": true}')
            (artifacts / "report.json").symlink_to(artifacts.parent / "collected.json")

        error, printed, looked = self.run_capturing(
            lambda artifacts: (
                (artifacts / "report.json").is_symlink(),
                (artifacts.parent / "collected.json").read_text(),
                Issue1065Test.leftovers(None, artifacts),
            ),
            extra=[self.while_written(plant)],
        )
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(looked, (True, '{"collected": true}', []))  # 942ba2f3 replaced the link
        self.assertIn("not a regular file", printed["report_write_error"])  # found by the link (EEXIST), round 6

    def test_a_mode_narrowed_on_an_earlier_report_is_never_widened_again(self):
        # 942ba2f3 published its report with the mode read before a change made while it wrote (0640 over 0600).
        # Since round 6 a report already there is written in place, as main, so the mode is the file's own whenever it
        # was changed; the narrowing here comes as the write opens the file.
        real_open = os.open

        def narrowing_open(path, flags, *args, **kwargs):
            if str(path) == "report.json" and flags & os.O_TRUNC:
                os.chmod(path, 0o600, dir_fd=kwargs.get("dir_fd"))
            return real_open(path, flags, *args, **kwargs)

        error, printed, looked = self.run_capturing(
            lambda artifacts: (artifacts / "report.json").stat().st_mode & 0o777,
            prepare=self.earlier_report(0o640),
            extra=[lambda tmp: mock.patch.object(spike.os, "open", narrowing_open)],
        )
        self.assertIsInstance(error, RuntimeError)
        self.assertNotIn("report_write_error", printed)
        self.assertEqual(looked, 0o600)

    def test_a_folder_renamed_while_the_report_is_written_still_gets_the_report(self):
        def rotate(artifacts):
            artifacts.rename(artifacts.parent / "rotated")
            artifacts.mkdir()

        def look(artifacts):
            rotated = artifacts.parent / "rotated"
            return (
                json.loads((rotated / "report.json").read_text())["error"],
                sorted(p.name for p in rotated.iterdir()),
                sorted(p.name for p in artifacts.iterdir()),
            )

        error, printed, (said, in_rotated, in_fresh) = self.run_capturing(look, extra=[self.while_written(rotate)])
        self.assertIsInstance(error, RuntimeError)
        self.assertNotIn("report_write_error", printed)  # FileNotFoundError on 942ba2f3
        self.assertIn("boom", said)  # as main, which wrote into the file it had opened there
        self.assertEqual((in_rotated, in_fresh), (["report.json"], []))  # 942ba2f3 left its .part in "rotated"

    def test_a_setgid_report_is_written_in_place_as_on_main(self):
        # Main's in-place write keeps a setgid bit for a writer in the file's group and the kernel clears it for one
        # outside (real probe, kernel 7.3.4: 02640 stayed for a member, became 0640 otherwise). Round 3 refused the
        # write where fchmod cleared it; since round 6 the write is in place, so the kernel decides as it did on main.
        seen = {}

        def prepare(artifacts):
            self.earlier_report(0o2640)(artifacts)
            seen["inode"] = (artifacts / "report.json").stat().st_ino

        error, printed, looked = self.run_capturing(
            lambda artifacts: (
                json.loads((artifacts / "report.json").read_text()),
                ((p := (artifacts / "report.json").stat()).st_ino, p.st_mode & 0o7777),
                Issue1065Test.leftovers(None, artifacts),
            ),
            prepare=prepare,
        )
        report, status, left = looked
        self.assertIsInstance(error, RuntimeError)
        self.assertNotIn("report_write_error", printed)  # 61130470: "report.json's mode cannot be kept"
        self.assertIn("boom", report["error"])
        self.assertEqual((status, left), ((seen["inode"], 0o2640), []))  # the step's own group: kept, as on main


class Pr1118RoundFiveTest(ThreadCheckedTest):
    """Round 5 of #1118 (the coordinator's decision, open to the maintainer's veto): the atomic publish only for a new
    report or the writer's own plain file; any other existing report is written in place, exactly as main did. Each
    test fails on 734726f2, which published a new file over the report or left it with report_write_error. Since round 6
    every report already there is written in place; the last test, a guard of the atomic publish until then, now pins
    that."""

    run_main = RoundOneReviewTest.run_main
    run_capturing = Pr1118RoundOneTest.run_capturing
    earlier_report = staticmethod(Pr1118RoundOneTest.earlier_report)
    set_acl = Pr1118RoundTwoTest.set_acl

    def written_in_place(self, prepare, extra=()):
        """run_main over an earlier report made by `prepare`; asserts that this run's report went into the same inode
        with its owner, group and mode, and nothing was left beside it. Returns the printed report."""
        seen = {}

        def keep(artifacts):
            prepare(artifacts)
            p = (artifacts / "report.json").stat()
            seen["before"] = (p.st_ino, p.st_uid, p.st_gid, p.st_mode & 0o7777)

        def look(artifacts):
            p = (artifacts / "report.json").stat()
            return (
                json.loads((artifacts / "report.json").read_text()),
                (p.st_ino, p.st_uid, p.st_gid, p.st_mode & 0o7777),
                Issue1065Test.leftovers(None, artifacts),
            )

        error, printed, (report, after, left) = self.run_capturing(look, prepare=keep, extra=extra)
        self.assertIsInstance(error, RuntimeError)
        self.assertIn("boom", report["error"])
        self.assertEqual((after, left), (seen["before"], []))  # the same file: in place
        return printed

    @unittest.skipUnless(SECONDARY_GROUPS, "the user has no second group to give the earlier report")
    def test_a_report_of_another_group_is_written_in_place(self):
        # A real probe (user namespace, kernel 7.3.4) of a group the writer is not in: main wrote in place, 0640 1000:5;
        # fd2479b3 refused; 734726f2 wrote in place too. A group the writer is in (here) went through fchown on
        # 734726f2, and a namespace's unmapped group (shown as the overflow gid) got another real group that way.
        def prepare(artifacts):
            self.earlier_report(0o660)(artifacts)
            os.chown(artifacts / "report.json", -1, SECONDARY_GROUPS[0])

        printed = self.written_in_place(prepare)
        self.assertNotIn("report_write_error", printed)

    @unittest.skipUnless(SECONDARY_GROUPS, "the user has no second group to give the folder")
    def test_a_setgid_folder_of_another_group_writes_the_own_report_in_place(self):
        # A new file there would take the folder's group, not the report's.
        def prepare(artifacts):
            self.earlier_report(0o640)(artifacts)
            os.chown(artifacts, -1, SECONDARY_GROUPS[0])
            artifacts.chmod(0o2755)

        self.assertNotIn("report_write_error", self.written_in_place(prepare))

    def test_a_report_with_an_access_acl_is_written_in_place(self):
        def prepare(artifacts):
            self.earlier_report(0o640)(artifacts)
            self.set_acl(artifacts / "report.json", ACCESS_ACL, NAMED_USER_ACL)

        self.assertNotIn("report_write_error", self.written_in_place(prepare))

    def test_a_report_whose_acl_cannot_be_read_is_written_in_place(self):
        real_getxattr = os.getxattr

        def getxattr(path, attribute, *args, **kwargs):
            if attribute == ACCESS_ACL:
                raise OSError(errno.EIO, "Input/output error")
            return real_getxattr(path, attribute, *args, **kwargs)

        printed = self.written_in_place(
            self.earlier_report(0o640), extra=[lambda tmp: mock.patch.object(spike.os, "getxattr", getxattr)]
        )
        self.assertNotIn("report_write_error", printed)

    def test_a_report_with_an_overflow_id_is_written_in_place(self):
        # In a user namespace, an id that is not mapped shows as the overflow id; another id may be the same number
        # outside. The writer's own ids stand in for it here. 734726f2 has no such check (create=True).
        overflow = (os.geteuid(), os.getegid())
        printed = self.written_in_place(
            self.earlier_report(0o640),
            extra=[lambda tmp: mock.patch.object(spike, "overflow_ids", lambda: overflow, create=True)],
        )
        self.assertNotIn("report_write_error", printed)

    def test_a_staged_file_that_cannot_take_the_mode_is_removed_and_the_report_written_in_place(self):
        def fchmod(fd, mode):
            raise OSError(errno.EINVAL, "Invalid argument")

        printed = self.written_in_place(
            self.earlier_report(0o640), extra=[lambda tmp: mock.patch.object(spike.os, "fchmod", fchmod)]
        )
        self.assertNotIn("report_write_error", printed)

    def test_the_own_plain_report_is_written_in_place_too(self):
        # Round 6: any report already there is written in place; 7240c95c renamed a new file over this one.
        self.assertNotIn("report_write_error", self.written_in_place(self.earlier_report(0o640)))


class Pr1118RoundSixTest(ThreadCheckedTest):
    """Round 6 of #1118 (the coordinator's decision, open to the maintainer's veto): the atomic publish only for a new
    report, through os.link, which never replaces an entry; a report already there is written in place, as main. The
    first four tests fail on 7240c95c, which replaced the writer's own report with a new inode or refused; the last
    guards the fallback for a file system without hard links."""

    run_main = RoundOneReviewTest.run_main
    run_capturing = Pr1118RoundOneTest.run_capturing
    earlier_report = staticmethod(Pr1118RoundOneTest.earlier_report)
    written_in_place = Pr1118RoundFiveTest.written_in_place
    while_written = staticmethod(Pr1118RoundThreeTest.while_written)

    def test_a_hard_linked_report_is_updated_under_both_names(self):
        def prepare(artifacts):
            self.earlier_report(0o640)(artifacts)
            os.link(artifacts / "report.json", artifacts.parent / "other-name.json")

        error, printed, (here, there) = self.run_capturing(
            lambda artifacts: (
                (artifacts / "report.json").read_text(),
                (artifacts.parent / "other-name.json").read_text(),
            ),
            prepare=prepare,
        )
        self.assertIsInstance(error, RuntimeError)
        self.assertNotIn("report_write_error", printed)
        self.assertIn("boom", json.loads(there)["error"])  # 7240c95c left the other name with the earlier report
        self.assertEqual(here, there)

    def test_a_user_attribute_of_the_report_is_kept(self):
        def prepare(artifacts):
            self.earlier_report(0o640)(artifacts)
            try:
                os.setxattr(artifacts / "report.json", "user.nulavio-test", b"kept")
            except OSError as exc:
                if exc.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):
                    self.skipTest("this file system has no user extended attributes")
                raise

        error, printed, attribute = self.run_capturing(
            lambda artifacts: os.getxattr(artifacts / "report.json", "user.nulavio-test"), prepare=prepare
        )
        self.assertIsInstance(error, RuntimeError)
        self.assertNotIn("report_write_error", printed)
        self.assertEqual(attribute, b"kept")  # 7240c95c published a new file without it

    def test_a_report_that_appears_before_the_publication_is_written_in_place(self):
        # The link finds it (EEXIST); 7240c95c refused ("changed while the new one was written").
        seen = {}

        def plant(artifacts):
            (artifacts / "report.json").write_text('{"planted": true}')
            seen["inode"] = (artifacts / "report.json").stat().st_ino

        error, printed, (report, inode, left) = self.run_capturing(
            lambda artifacts: (
                json.loads((artifacts / "report.json").read_text()),
                (artifacts / "report.json").stat().st_ino,
                Issue1065Test.leftovers(None, artifacts),
            ),
            extra=[self.while_written(plant)],
        )
        self.assertIsInstance(error, RuntimeError)
        self.assertNotIn("report_write_error", printed)
        self.assertIn("boom", report["error"])
        self.assertEqual((inode, left), (seen["inode"], []))  # into the file that appeared, as main would have

    def test_a_staged_file_that_cannot_be_synced_is_removed_and_the_report_written_in_place(self):
        real_fsync = os.fsync

        def fsync(fd):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, "Input/output error")
            return real_fsync(fd)

        error, printed, (report, left) = self.run_capturing(
            lambda artifacts: (
                json.loads((artifacts / "report.json").read_text()),
                Issue1065Test.leftovers(None, artifacts),
            ),
            extra=[lambda tmp: mock.patch.object(spike.os, "fsync", fsync)],
        )
        self.assertIsInstance(error, RuntimeError)
        self.assertNotIn("report_write_error", printed)  # 7240c95c: "Input/output error"
        self.assertIn("boom", report["error"])
        self.assertEqual(left, [])

    def test_a_file_system_without_hard_links_gets_the_report(self):
        # Through os.replace until #1161's fix (point 2), in place since.
        def link(*args, **kwargs):
            raise OSError(errno.EPERM, "Operation not permitted")  # as on a file system without hard links

        error, printed, (report, left) = self.run_capturing(
            lambda artifacts: (
                json.loads((artifacts / "report.json").read_text()),
                Issue1065Test.leftovers(None, artifacts),
            ),
            extra=[lambda tmp: mock.patch.object(spike.os, "link", link)],
        )
        self.assertIsInstance(error, RuntimeError)
        self.assertNotIn("report_write_error", printed)
        self.assertIn("boom", report["error"])
        self.assertEqual(left, [])


# Holds a read lease on argv[1] until the kernel asks for it back (SIGIO), then gives it back and exits 0; exits 1 when
# no one asks within 30 s, and 2 when this file system gives no lease.
LEASE_HOLDER = """
import fcntl, os, signal, sys, time
fd = os.open(sys.argv[1], os.O_RDONLY)
def release(*_):
    fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
    os._exit(0)
signal.signal(signal.SIGIO, release)
try:
    fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
except OSError as exc:
    print(f"no lease: {exc}", flush=True)
    sys.exit(2)
print("ready", flush=True)
time.sleep(30)
sys.exit(1)
"""


class Pr1118RoundSevenTest(ThreadCheckedTest):
    """Round 7 of #1118 (independent check of f6cfad0b). Both tests fail on f6cfad0b."""

    run_main = RoundOneReviewTest.run_main
    run_capturing = Pr1118RoundOneTest.run_capturing
    earlier_report = staticmethod(Pr1118RoundOneTest.earlier_report)

    def test_a_report_under_another_process_s_read_lease_is_written_once_the_lease_is_broken(self):
        # Main's Path.write_text waits while the kernel breaks the lease; f6cfad0b opened with O_NONBLOCK and was
        # refused at once (BlockingIOError, EWOULDBLOCK). A real lease, held by a child that gives it back on SIGIO.
        holder = {}

        def prepare(artifacts):
            self.earlier_report(0o640)(artifacts)
            proc = subprocess.Popen(
                [sys.executable, "-I", "-c", LEASE_HOLDER, str(artifacts / "report.json")],
                stdout=subprocess.PIPE,
                text=True,
            )
            holder["proc"] = proc
            holder["said"] = proc.stdout.readline().strip()

        try:
            error, printed, report = self.run_capturing(
                lambda artifacts: json.loads((artifacts / "report.json").read_text()), prepare=prepare
            )
        finally:
            proc = holder.get("proc")
            if proc is not None:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=10)
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                proc.stdout.close()
        if holder.get("said") != "ready":
            self.skipTest(f"this file system gives no read lease: {holder.get('said')}")
        self.assertIsInstance(error, RuntimeError)
        self.assertNotIn("report_write_error", printed)  # f6cfad0b: BlockingIOError(11, ...)
        self.assertIn("boom", report["error"])
        self.assertEqual(proc.returncode, 0)  # the lease was asked back, not timed out

    def test_an_interruption_as_the_temporary_file_is_made_leaves_no_temporary_file(self):
        real_open = os.open

        def interrupted_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if str(path).endswith(".part"):
                os.close(fd)
                raise KeyboardInterrupt  # as a Ctrl-C right as the open returns, before the write's try
            return fd

        seen = {}

        def keep(artifacts):
            seen["artifacts"] = artifacts

        real_print = print

        def print_and_look(*args, **kwargs):
            artifacts = seen["artifacts"]
            seen["left"] = sorted(p.name for p in artifacts.iterdir()) if artifacts.is_dir() else []
            real_print(*args, **kwargs)

        error, _ = self.run_main(
            raises=KeyboardInterrupt,
            prepare=keep,
            extra=[
                lambda tmp: mock.patch.object(spike.os, "open", interrupted_open),
                lambda tmp: mock.patch("builtins.print", print_and_look),
            ],
        )
        self.assertIsInstance(error, KeyboardInterrupt)
        self.assertEqual(seen["left"], [])  # f6cfad0b left an empty .report.json.<pid>.<hex>.part


class OneInterruption:
    """One KeyboardInterrupt, a Ctrl-C, at one step of the report's write: the `at`-th call it makes to the os functions
    in NAMES or to the methods of a file os.fdopen gives. `when` is "before" (the call is not made), "returning" (made,
    then interrupted before its result is used) or "halfway" (a write: half of the data, then interrupted). One only:
    a Ctrl-C is one signal, so a step done again after it is not interrupted again. `faults` maps a name to a function
    of the call's arguments that may raise an OSError in place of the call (a file system without hard links, say)."""

    NAMES = ("open", "fdopen", "fstat", "lstat", "fsync", "link", "replace", "unlink", "close")

    def __init__(self, at=None, when="before", faults=None):
        self.at, self.when, self.faults = at, when, faults or {}
        self.calls: list[list] = []  # [name, detail, whether it returned]
        self.fired: tuple[str, str] | None = None
        self.unclosed: list[int] = []  # descriptors a close interrupted before it was made left open
        self.files: list = []
        self.real = {name: getattr(os, name) for name in self.NAMES}

    def step(self, name, call, detail=None, after=None):
        index = len(self.calls)
        self.calls.append([name, detail, False])
        hit = self.fired is None and index == self.at
        if hit and self.when == "before":
            self.fired = (name, "before")
            raise KeyboardInterrupt
        result = call()
        self.calls[index][2] = True
        if hit and self.when == "returning":
            self.fired = (name, "returning")
            if after is not None:
                after(result)  # what the interpreter drops as the interruption unwinds (a file object it closes)
            raise KeyboardInterrupt
        return result

    def wrapped(self, name):
        real = self.real[name]

        def call(*args, **kwargs):
            detail = None
            if name == "fsync":
                detail = "folder" if stat.S_ISDIR(self.real["fstat"](args[0]).st_mode) else "file"
            if name == "close" and self.fired is None and len(self.calls) == self.at and self.when == "before":
                self.unclosed.append(args[0])

            def made():
                fault = self.faults.get(name)
                if fault is not None:
                    fault(*args, **kwargs)
                return real(*args, **kwargs)

            after = {"open": self.real["close"], "fdopen": lambda handle: handle.close()}.get(name)
            result = self.step(name, made, detail, after)
            if name == "fdopen":
                self.files.append(result)
                return self.File(self, result)
            return result

        return call

    class File:
        def __init__(self, steps, handle):
            self.steps, self.handle = steps, handle

        def write(self, data):
            steps = self.steps
            if steps.when == "halfway" and steps.fired is None and len(steps.calls) == steps.at:
                steps.calls.append(["write", None, False])
                steps.fired = ("write", "halfway")
                self.handle.write(data[: len(data) // 2])
                self.handle.flush()
                raise KeyboardInterrupt
            return steps.step("write", lambda: self.handle.write(data))

        def flush(self):
            return self.steps.step("flush", self.handle.flush)

        def close(self):
            return self.steps.step("close-file", self.handle.close)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()
            return False

    def __enter__(self):
        self.patches = [mock.patch.object(spike.os, name, self.wrapped(name)) for name in self.NAMES]
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *exc):
        for patch in reversed(self.patches):
            patch.stop()
        for handle in self.files:  # what a garbage collection would close later
            handle.close()
        for fd in self.unclosed:
            with contextlib.suppress(OSError):
                os.close(fd)
        return False


def no_temporary_file(path, *args, **kwargs):
    if str(path).endswith(".part"):
        raise OSError(errno.EACCES, "Permission denied")  # a folder that cannot take the temporary file


class Issue1065EveryStepTest(ThreadCheckedTest):
    """#1065: a Ctrl-C at any one step of the write of report.json leaves no report.json that does not parse, also when
    the report is written in place (a report already there, or a new one where the temporary file cannot be made or
    linked). Each step is interrupted in turn: before it, as it returns, and a write halfway. The interruption is never
    lost: it is raised (the write failed: nothing new is in report.json) or returned (the report is written, the caller
    raises it after printing the report). The in-place cases fail on 23eb7ec4, which wrote in place with no second
    attempt, and so does an interruption as the folder's descriptor is closed, which it raised as a failed write."""

    NEW = json.dumps({"steps": {}, "error": "boom", "padding": "x" * 20000}, indent=2)  # more than one buffer's worth
    EARLIER = json.dumps({"steps": {}, "earlier": True})

    def write(self, folder, steps):
        """write_atomically under `steps`: returns (interruption raised, interruption returned)."""
        with steps:
            try:
                return None, spike.write_atomically(folder / "report.json", self.NEW)
            except KeyboardInterrupt as exc:
                return exc, None

    def each_step(self, prepare, faults=None):
        """Runs the write once per step and kind of interruption, each in a new folder made by `prepare`; yields
        (step, folder, raised, returned, steps) with the folder still there."""
        with tempfile.TemporaryDirectory() as tmp:
            clean = Path(tmp) / "clean"
            prepare(clean)
            steps = OneInterruption(faults=faults)
            raised, returned = self.write(clean, steps)
            self.assertEqual((raised, returned), (None, None))
            self.assertEqual(json.loads((clean / "report.json").read_text())["error"], "boom")
            calls = steps.calls
        for at, (name, _, returned) in enumerate(calls):
            for when in ("before", *(["returning"] if returned else []), *(["halfway"] if name == "write" else [])):
                with tempfile.TemporaryDirectory() as tmp:
                    folder = Path(tmp) / "artifacts"
                    prepare(folder)
                    steps = OneInterruption(at, when, faults)
                    raised, returned = self.write(folder, steps)
                    yield f"{name} #{at} {when}", folder, raised, returned, steps

    def check(self, label, folder, raised, returned, steps, earlier):
        """What every interrupted write leaves: the interruption, raised or returned; no file besides report.json; and a
        report.json that parses, this run's when the write returned, else the one there before (`earlier`, or none)."""
        self.assertIsNotNone(steps.fired, label)
        self.assertIsInstance(raised or returned, KeyboardInterrupt, label)
        self.assertFalse(raised and returned, label)
        names = sorted(p.name for p in folder.iterdir())
        self.assertEqual([n for n in names if n != "report.json"], [], label)
        text = (folder / "report.json").read_text() if "report.json" in names else None
        if text is not None:
            json.loads(text)  # parses
        self.assertEqual(text, earlier if raised else self.NEW, label)

    @staticmethod
    def new_folder(folder):
        folder.mkdir(parents=True)

    def earlier_folder(self, folder):
        folder.mkdir(parents=True)
        (folder / "report.json").write_text(self.EARLIER)
        (folder / "report.json").chmod(0o640)

    def test_a_new_report(self):
        for label, folder, raised, returned, steps in self.each_step(self.new_folder):
            with self.subTest(label):
                self.check(label, folder, raised, returned, steps, None)

    def test_a_report_already_there_is_written_whole_in_place(self):
        for label, folder, raised, returned, steps in self.each_step(self.earlier_folder):
            with self.subTest(label):
                inode = (folder / "report.json").stat().st_ino
                self.check(label, folder, raised, returned, steps, self.EARLIER)
                self.assertEqual((folder / "report.json").stat().st_ino, inode, label)  # in place: the same file
                self.assertEqual((folder / "report.json").stat().st_mode & 0o777, 0o640, label)

    def test_a_new_report_where_the_temporary_file_cannot_be_made(self):
        for label, folder, raised, returned, steps in self.each_step(self.new_folder, {"open": no_temporary_file}):
            with self.subTest(label):
                self.check(label, folder, raised, returned, steps, None)

    def test_an_interrupted_write_over_an_earlier_report_is_done_again_and_the_interruption_raised_after(self):
        # main(): a Ctrl-C halfway through the in-place write. 23eb7ec4 left half a report and said the write failed.
        seen = {}

        def prepare(artifacts):
            self.earlier_folder(artifacts)
            seen["inode"] = (artifacts / "report.json").stat().st_ino
            seen["artifacts"] = artifacts

        real_print = print

        def print_and_look(*args, **kwargs):
            path = seen["artifacts"] / "report.json"
            seen["looked"] = (path.read_text(), path.stat().st_ino)
            real_print(*args, **kwargs)

        def halfway(tmp):
            steps = OneInterruption(when="halfway")
            real_fdopen = steps.wrapped("fdopen")

            def fdopen(fd, *args, **kwargs):
                if steps.at is None and os.readlink(f"/proc/self/fd/{fd}").endswith("/report.json"):
                    steps.at = len(steps.calls) + 1  # the write right after this fdopen
                return real_fdopen(fd, *args, **kwargs)

            return mock.patch.object(spike.os, "fdopen", fdopen)

        error, written = RoundOneReviewTest.run_main(
            self,
            raises=KeyboardInterrupt,
            prepare=prepare,
            extra=[halfway, lambda tmp: mock.patch("builtins.print", print_and_look)],
        )
        text, inode = seen["looked"]
        printed = json.loads(self.printed.getvalue())
        self.assertIsInstance(error, KeyboardInterrupt)  # still raised, after the report is printed
        self.assertNotIn("report_write_error", printed)  # "KeyboardInterrupt()" on 23eb7ec4
        self.assertIn("boom", printed["error"])
        self.assertEqual(json.loads(text), printed)  # the whole report, in the same file
        self.assertEqual(inode, seen["inode"])
        self.assertEqual(written, printed)


def no_hard_links(*args, **kwargs):
    raise OSError(errno.EPERM, "Operation not permitted")  # as on a file system without hard links


class Issue1161Test(ThreadCheckedTest):
    """#1161: the folder is synced also when an interruption comes as the report is published (point 1), and where
    os.link fails with anything but EEXIST the report is written in place, as main, rather than renamed over an entry
    that appeared just before (point 2). Point 3, an interruption of the in-place write, is #1065's fix
    (Issue1065EveryStepTest). Each test fails on 2c27942f, which skipped that sync and fell back to os.replace. What is
    left of points 2 and 3 (no atomic publication without hard links, an existing report written in place) is
    documented in write_atomically as known limits."""

    each_step = Issue1065EveryStepTest.each_step
    write = Issue1065EveryStepTest.write
    check = Issue1065EveryStepTest.check
    new_folder = staticmethod(Issue1065EveryStepTest.new_folder)
    NEW = Issue1065EveryStepTest.NEW

    def test_the_folder_is_synced_after_the_link_whatever_step_is_interrupted(self):
        for label, folder, raised, returned, steps in self.each_step(self.new_folder):
            with self.subTest(label):
                self.check(label, folder, raised, returned, steps, None)
                linked = [i for i, (name, _, done) in enumerate(steps.calls) if name == "link" and done]
                if linked:  # the report is published: its name is synced, also after an interruption of the sync
                    synced = [name for name, detail, done in steps.calls[linked[0] :] if detail == "folder" and done]
                    self.assertIn("fsync", synced, label)

    def test_an_interruption_as_the_report_is_published_tries_the_folder_sync_once_and_returns_it(self):
        # Point 1: the "already published" path goes through the same best-effort sync as the normal one. A folder that
        # cannot be synced (EINVAL, as some file systems answer) is left so: the interruption is returned, not the
        # OSError, and the published report stays. A plain sync_folder there raised that OSError as a failed write.
        real_fstat = os.fstat

        def folder_unsyncable(fd):
            if stat.S_ISDIR(real_fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "Invalid argument")

        faults = {"fsync": folder_unsyncable}
        with tempfile.TemporaryDirectory() as tmp:
            dry = Path(tmp) / "dry"
            dry.mkdir()
            steps = OneInterruption(faults=faults)
            self.assertEqual(self.write(dry, steps), (None, None))
            link = next(i for i, (name, _, _) in enumerate(steps.calls) if name == "link")
            folder = Path(tmp) / "artifacts"
            folder.mkdir()
            steps = OneInterruption(link, "returning", faults)  # os.link has published the report
            raised, returned = self.write(folder, steps)
            self.assertEqual(sorted(p.name for p in folder.iterdir()), ["report.json"])
            self.assertEqual((folder / "report.json").read_text(), self.NEW)
        self.assertEqual(steps.fired, ("link", "returning"))
        self.assertIsNone(raised)
        self.assertIsInstance(returned, KeyboardInterrupt)  # for the caller to raise once the report is printed
        tried = [detail for name, detail, _ in steps.calls[link + 1 :] if name == "fsync"]
        self.assertEqual(tried, ["folder"])  # tried once: an OSError is not tried again

    def test_a_new_report_on_a_file_system_without_hard_links(self):
        for label, folder, raised, returned, steps in self.each_step(self.new_folder, {"link": no_hard_links}):
            with self.subTest(label):
                self.check(label, folder, raised, returned, steps, None)

    def test_an_entry_that_appears_where_the_link_fails_is_not_replaced(self):
        # The rename that followed a link error replaced it; main's in-place write followed a regular file and the
        # write leaves any other entry as it is (round 1 of #1118).
        real_link = os.link  # os.link is the step's failing one while the report is written

        def regular(folder):
            (folder / "report.json").write_text('{"planted": true}')
            real_link(folder / "report.json", folder.parent / "planted")

        def link_to_elsewhere(folder):
            (folder.parent / "planted").write_text('{"planted": true}')
            (folder / "report.json").symlink_to(folder.parent / "planted")

        for plant, error in ((regular, None), (link_to_elsewhere, FileExistsError)):
            with self.subTest(plant.__name__), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp) / "artifacts"
                folder.mkdir()

                def link(*args, plant=plant, folder=folder, **kwargs):
                    plant(folder)  # appears right before the publication
                    no_hard_links()

                steps = OneInterruption(faults={"link": link})
                with steps:
                    try:
                        outcome = spike.write_atomically(folder / "report.json", self.NEW)
                    except OSError as exc:
                        outcome = exc
                planted = folder.parent / "planted"
                left = sorted(p.name for p in folder.iterdir())
                self.assertEqual(left, ["report.json"])
                if error is None:
                    self.assertIsNone(outcome)
                    self.assertTrue((folder / "report.json").samefile(planted))  # written into it, in place
                    self.assertEqual(planted.read_text(), self.NEW)
                else:
                    self.assertIsInstance(outcome, error)
                    self.assertTrue((folder / "report.json").is_symlink())  # neither replaced nor followed
                    self.assertEqual(planted.read_text(), '{"planted": true}')


class InterruptionThenErrorTest(ThreadCheckedTest):
    """#1065: a Ctrl-C that ends one write, followed by an OSError in the write made after it, raises the Ctrl-C with
    that error as its cause, so main() still raises it after printing the report. Without that, the OSError took its
    place: main() said the write failed (report_write_error) and the Ctrl-C was lost. Two places do it: write_existing,
    when the in-place write made again fails, and write_in_folder, when the staged file's removal after a failed link is
    interrupted and the in-place write then fails."""

    NEW = Issue1065EveryStepTest.NEW
    EARLIER = Issue1065EveryStepTest.EARLIER

    def interrupted_then_denied(self, folder, at, when, faults):
        """write_atomically with a Ctrl-C at step `at` (`when`), the report's open denied once it has come: returns the
        exception raised and the steps."""
        steps = OneInterruption(at, when, faults)

        def deny_report_after_the_interruption(name, *args, **kwargs):
            if steps.fired is not None and name == "report.json":
                raise PermissionError(errno.EACCES, "Permission denied", "report.json")

        steps.faults["open"] = deny_report_after_the_interruption
        with steps, self.assertRaises(BaseException) as raised:
            spike.write_atomically(folder / "report.json", self.NEW)
        return raised.exception, steps

    @staticmethod
    def first(calls, name, after=None):
        start = 0 if after is None else next(i for i, (n, _, _) in enumerate(calls) if n == after)
        return next(i for i, (n, _, _) in enumerate(calls) if i > start and n == name)

    def clean_calls(self, prepare, faults):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "artifacts"
            prepare(folder)
            steps = OneInterruption(faults=faults)
            with steps:
                self.assertIsNone(spike.write_atomically(folder / "report.json", self.NEW))
            return steps.calls

    def test_a_write_in_place_made_again_that_fails_keeps_the_interruption(self):
        def prepare(folder):
            folder.mkdir(parents=True)
            (folder / "report.json").write_text(self.EARLIER)

        at = self.first(self.clean_calls(prepare, {}), "write")  # the report's first write, in place
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "artifacts"
            prepare(folder)
            error, steps = self.interrupted_then_denied(folder, at, "halfway", {})
            self.assertEqual(steps.fired, ("write", "halfway"))
            self.assertIsInstance(error, KeyboardInterrupt)  # the PermissionError on 1bb146e3 without the branch
            self.assertIsInstance(error.__cause__, PermissionError)
            self.assertEqual(sorted(p.name for p in folder.iterdir()), ["report.json"])

    def test_a_failed_link_whose_staged_file_removal_is_interrupted_keeps_the_interruption(self):
        faults = {"link": no_hard_links}
        at = self.first(self.clean_calls(Issue1065EveryStepTest.new_folder, faults), "unlink", after="link")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "artifacts"
            folder.mkdir()
            error, steps = self.interrupted_then_denied(folder, at, "before", faults)
            self.assertEqual(steps.fired, ("unlink", "before"))
            self.assertIsInstance(error, KeyboardInterrupt)  # the PermissionError on 1bb146e3 without the branch
            self.assertIsInstance(error.__cause__, PermissionError)
            self.assertEqual(list(folder.iterdir()), [])  # the staged file is removed (the unlink made again)

    def test_main_still_raises_the_interruption_after_a_write_made_again_fails(self):
        def prepare(artifacts):
            artifacts.mkdir(parents=True)
            (artifacts / "report.json").write_text(self.EARLIER)

        failing = mock.patch.object(
            spike,
            "write_in_place",
            side_effect=[KeyboardInterrupt(), PermissionError(errno.EACCES, "Permission denied", "report.json")],
        )
        error, _ = RoundOneReviewTest.run_main(self, raises=KeyboardInterrupt, prepare=prepare, extra=[lambda tmp: failing])
        printed = json.loads(self.printed.getvalue())
        self.assertIsInstance(error, KeyboardInterrupt)  # the step's RuntimeError on 1bb146e3 without the branch
        self.assertIsInstance(error.__cause__, PermissionError)
        self.assertIn("report_write_error", printed)  # the write did fail: the report is in the log
        self.assertIn("boom", printed["error"])


if __name__ == "__main__":
    unittest.main()
