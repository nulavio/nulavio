"""`GeckoProfileSession.start()` keeps working for the subclasses that override `enable_marionette` (#875).

The site tools (`scripts/site/capture_site.py`, `scripts/site/record_site.py`) override `enable_marionette(profile_dir)`
with one argument and call the inherited `start()` with none. Since #884 `start()` can also leave the first-run sequence
on; its default path must still make the one-argument call. No engine is started: the launch steps are replaced.

`cleanup()` stops the session's processes, then unmounts each volume under its folder, and only then removes the
folder (#1038); its pieces (the processes, the mount table, the unmount) are faked, apart from a real child process for
the signal sent through a pidfd.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "lib"))

import harness  # noqa: E402
from child_env import child_env  # noqa: E402


class OneArgument(harness.GeckoProfileSession):
    """As the site tools override it."""

    def enable_marionette(self, profile_dir: Path) -> None:
        self.calls.append(("one", Path(profile_dir)))


class Both(harness.GeckoProfileSession):
    def enable_marionette(self, profile_dir: Path, first_run: bool = False) -> None:
        self.calls.append(("both", Path(profile_dir), first_run))


class StartTest(unittest.TestCase):
    def session(self, cls):
        tmp = tempfile.TemporaryDirectory(prefix="nulavio-gps-unit-")
        self.addCleanup(tmp.cleanup)
        s = object.__new__(cls)  # no engine: __init__ needs the Nulavio build
        s.tmp = Path(tmp.name)
        s.name = "Pessoal"
        s.profile_dir = s.tmp / "profiles" / "first"
        s.env = {}
        s.engine = mock.Mock(path=Path("/nonexistent/nulavio"))
        s.calls = []
        s._start_private_bus = lambda: None
        s._run = lambda *args: s.profile_dir.mkdir() or mock.Mock(stderr="")
        s.connect = lambda profile_dir, process: "client"
        return s

    def start(self, s, *urls, **kwargs):
        # `start()` opens NULAVIO_TEST_ENGINE_LOG before the launch: a developer's debugging variable would be opened
        # (and created) by the unit suite, or fail it where it names a directory (#913). Empty, the engine's output goes
        # to DEVNULL, as without it.
        with (
            mock.patch.dict(os.environ, {"NULAVIO_TEST_ENGINE_LOG": ""}),
            mock.patch.object(harness.subprocess, "Popen") as popen,
        ):
            self.assertEqual(s.start(*urls, **kwargs), "client")
        self.assertIs(popen.call_args.kwargs["stdout"], subprocess.DEVNULL)
        return popen.call_args.args[0]

    def test_the_default_start_makes_the_one_argument_call_a_site_tool_overrides(self):
        s = self.session(OneArgument)
        command = self.start(s)
        self.assertEqual(s.calls, [("one", s.profile_dir)])
        self.assertEqual(command, ["/nonexistent/nulavio", "-P", "Pessoal"])

    def test_first_run_and_the_urls_reach_the_profile_and_the_command_line(self):
        s = self.session(Both)
        command = self.start(s, "http://127.0.0.1:1/a", first_run=True)
        self.assertEqual(s.calls, [("both", s.profile_dir, True)])
        self.assertEqual(command, ["/nonexistent/nulavio", "-P", "Pessoal", "http://127.0.0.1:1/a"])

    def test_a_developer_s_engine_log_is_neither_opened_nor_created(self):
        # #913: with NULAVIO_TEST_ENGINE_LOG naming a directory the mocked launch failed (IsADirectoryError), and
        # naming a file that was not there it created that file.
        logs = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="nulavio-gps-unit-")))
        (logs / "a-directory").mkdir()
        for log in (logs / "a-directory", logs / "engine.log"):
            with self.subTest(log=log.name), mock.patch.dict(os.environ, {"NULAVIO_TEST_ENGINE_LOG": str(log)}):
                self.assertEqual(self.start(self.session(OneArgument)), ["/nonexistent/nulavio", "-P", "Pessoal"])
        self.assertEqual(sorted(p.name for p in logs.iterdir()), ["a-directory"], "the unit suite created the log")


class CleanupOrderTest(unittest.TestCase):
    """A volume held by an engine of the session: the engine is stopped first, the volume unmounted (lazily only once
    nothing of the session is left), and the folder removed last, a locked volume's 0500 folder included."""

    def setUp(self):
        from nulavio_launcher.vault import storage

        self.storage = storage
        tmp = Path(tempfile.mkdtemp(prefix="nulavio-gps-unit-"))
        self.addCleanup(self._remove, tmp)
        self.events = []
        self.live = [4101, 4102]  # an engine on the volume and its content process
        self.stubborn = False  # an engine that outlives SIGKILL
        s = object.__new__(harness.GeckoProfileSession)  # no engine: __init__ needs the Nulavio build
        s.tmp = tmp
        s.env = {"HOME": str(s.tmp / "home")}
        s.client = s.process = s.bus = None
        s.STOP_WAIT = 0.5
        s.stop = lambda: self.events.append("stop")
        self.maybe = []  # processes that might be the session's (#1055); none unless a test says so
        s.scan = lambda: (list(self.live), list(self.maybe))
        self.volume = s.tmp / "home" / ".config" / "profiles" / "Banco"
        (self.volume.with_name("Banco.vault") / "cipher").mkdir(parents=True)
        self.volume.mkdir()
        (self.volume / "prefs.js").write_text("// in the volume")
        self.volume.chmod(0o500)  # as a locked volume's folder is
        self.mounts = [(1, "/"), (50, str(self.volume.resolve()))]  # (mount ID, mount point), as the table lists them
        self.reads = 0
        self.broken_reads = set()  # the reads of the mount table that fail (1 is the first)
        self.refused = set()  # mount points whose unmount fails
        self.on_unmount = lambda mountpoint: None
        self.session = s

    @staticmethod
    def _remove(path: Path) -> None:
        for dirpath, _d, _f in os.walk(path):
            os.chmod(dirpath, 0o700)
        shutil.rmtree(path, ignore_errors=True)

    def signal_checked(self, pids, sig, is_it):
        self.events.append(("signal", sig, tuple(pids)))
        if not self.stubborn:
            self.live.clear()
        return list(pids)

    def container(self, mountpoint):
        test = self

        class Container:
            def unmount(self, wait=15.0, lazy_after=False, unless=None):
                held = bool(unless and unless())
                test.events.append(("unmount", str(mountpoint), lazy_after, held))
                if held:
                    raise test.storage.StorageError("in-use", "an engine took the profile")
                if str(mountpoint) in test.refused:
                    raise test.storage.StorageError("busy", "device or resource busy")
                test.on_unmount(str(mountpoint))
                top = max(i for i, (_id, point) in enumerate(test.mounts) if point == str(mountpoint))
                del test.mounts[top]  # the mount on top at that place

        return Container()

    def read_bytes(self, real):
        def read_bytes(path):
            if str(path) != "/proc/self/mountinfo":
                return real(path)
            self.reads += 1
            if self.reads in self.broken_reads:
                raise OSError(5, "Input/output error", str(path))
            rows = [f"{i} 1 0:{i} / {point.replace(' ', chr(92) + '040')} rw - fuse.gocryptfs x rw" for i, point in self.mounts]
            return ("\n".join(rows) + "\n").encode()

        return read_bytes

    def cleanup(self):
        real_rmtree = harness.shutil.rmtree

        def rmtree(path, *args, **kwargs):
            self.events.append(("rmtree", Path(path)))
            return real_rmtree(path, *args, **kwargs)

        with (
            mock.patch.object(harness, "signal_checked", side_effect=self.signal_checked, create=True),
            mock.patch.object(Path, "read_bytes", self.read_bytes(Path.read_bytes)),
            mock.patch.object(self.storage, "Container", side_effect=self.container),
            mock.patch.object(harness.shutil, "rmtree", side_effect=rmtree),
        ):
            self.session.cleanup()

    def test_the_processes_go_first_then_the_volume_then_the_folder(self):
        self.cleanup()
        self.assertEqual(
            self.events,
            [
                "stop",
                ("signal", signal.SIGKILL, (4101, 4102)),
                ("unmount", str(self.volume.resolve()), True, False),
                ("rmtree", self.session.tmp),
            ],
        )
        self.assertFalse(self.session.tmp.exists(), "the folder, with the volume's 0500 one, is gone")

    def test_an_error_of_stop_does_not_skip_the_rest(self):
        def stop():
            self.events.append("stop")
            raise ConnectionError("the engine no longer answers")

        self.session.stop = stop
        with self.assertRaises(ConnectionError):
            self.cleanup()
        self.assertEqual([e if isinstance(e, str) else e[0] for e in self.events], ["stop", "signal", "unmount", "rmtree"])
        self.assertFalse(self.session.tmp.exists())

    def test_a_volume_still_held_is_never_detached_and_the_folder_is_kept(self):
        self.stubborn = True
        with self.assertRaisesRegex(RuntimeError, "still mounted") as raised:
            self.cleanup()
        self.assertIn(str(self.volume.resolve()), str(raised.exception), "the error names the volume left mounted")
        self.assertIn(("unmount", str(self.volume.resolve()), True, True), self.events)
        self.assertNotIn("rmtree", [e if isinstance(e, str) else e[0] for e in self.events])
        self.assertTrue((self.volume / "prefs.js").exists(), "nothing removed through a mounted volume")

    def test_a_session_with_no_volume_still_removes_its_folder(self):
        del self.mounts[1:]
        self.cleanup()
        self.assertEqual([e if isinstance(e, str) else e[0] for e in self.events], ["stop", "signal", "rmtree"])
        self.assertFalse(self.session.tmp.exists())

    def kinds(self) -> list[str]:
        return [e if isinstance(e, str) else e[0] for e in self.events]

    def test_a_mount_table_that_cannot_be_read_first_keeps_the_folder(self):
        """#1046 review, round 1: an empty answer would read as nothing mounted, and the folder go through the volume."""
        self.broken_reads = {1}
        with self.assertRaises(OSError):
            self.cleanup()
        self.assertNotIn("rmtree", self.kinds())
        self.assertTrue((self.volume / "prefs.js").exists(), "nothing removed through a mounted volume")

    def test_a_mount_table_that_cannot_be_read_last_keeps_the_folder(self):
        self.refused = {str(self.volume.resolve())}
        self.broken_reads = {2, 3, 4}
        with self.assertRaises(OSError):
            self.cleanup()
        self.assertNotIn("rmtree", self.kinds())
        self.assertTrue((self.volume / "prefs.js").exists(), "nothing removed through a mounted volume")

    def test_a_mount_made_meanwhile_under_the_folder_gets_its_attempt_and_keeps_the_folder_if_it_stays(self):
        later = str(self.session.tmp.resolve() / "home" / "elsewhere")
        Path(later).mkdir()
        self.on_unmount = lambda mountpoint: later not in dict(self.mounts).values() and self.mounts.append((77, later))
        self.refused = {later}
        with self.assertRaisesRegex(RuntimeError, "elsewhere"):
            self.cleanup()
        self.assertIn(("unmount", later, True, False), self.events)
        self.assertNotIn("rmtree", self.kinds())

    def test_a_mount_over_another_at_the_same_place_is_unmounted_with_it(self):
        self.mounts.append((51, str(self.volume.resolve())))  # mounted over the volume
        self.cleanup()
        self.assertEqual(self.kinds(), ["stop", "signal", "unmount", "unmount", "rmtree"])
        self.assertFalse(self.session.tmp.exists())

    def test_a_started_process_that_is_not_reaped_keeps_its_handle_and_the_folder(self):
        """#1046 review, round 1: the handle let go only once the process is reaped; no folder removed under it."""
        del self.mounts[1:]
        engine = mock.Mock(pid=4200)
        engine.wait.side_effect = subprocess.TimeoutExpired(["nulavio"], 10)
        self.session.process = engine
        with self.assertRaisesRegex(RuntimeError, "4200"):
            self.cleanup()
        self.assertIs(self.session.process, engine)
        self.assertNotIn("rmtree", self.kinds())
        self.assertTrue(self.session.tmp.exists())

    def test_a_started_process_that_is_not_reaped_holds_the_volume_back_though_the_scan_misses_it(self):
        """#1046 review, round 2: its environment unreadable, the scan finds nothing left; its handle still counts, so
        the volume is neither unmounted nor detached under it."""
        engine = mock.Mock(pid=4200)
        engine.wait.side_effect = subprocess.TimeoutExpired(["nulavio"], 10)
        self.session.process = engine
        with self.assertRaisesRegex(RuntimeError, "4200") as raised:
            self.cleanup()
        self.assertIn(str(self.volume.resolve()), str(raised.exception))
        self.assertIn(("unmount", str(self.volume.resolve()), True, True), self.events)
        self.assertNotIn(("unmount", str(self.volume.resolve()), True, False), self.events)
        self.assertIn(str(self.volume.resolve()), dict(self.mounts).values(), "the volume is still mounted")
        self.assertNotIn("rmtree", self.kinds())
        self.assertTrue((self.volume / "prefs.js").exists(), "nothing removed through a mounted volume")

    def test_a_process_left_keeps_the_folder_even_with_no_volume(self):
        del self.mounts[1:]
        self.stubborn = True
        with self.assertRaisesRegex(RuntimeError, "4101"):
            self.cleanup()
        self.assertNotIn("rmtree", self.kinds())
        self.assertTrue(self.session.tmp.exists())

    def test_a_process_that_might_be_the_session_s_holds_the_volume_and_keeps_the_folder(self):
        """#1055: a Vault helper whose environment cannot be read and whose parent has gone is never signalled, but
        is waited for and counted as left, so no volume is detached under it and the folder stays."""
        self.maybe = [4300]
        with self.assertRaisesRegex(RuntimeError, "4300") as raised:
            self.cleanup()
        self.assertIn(str(self.volume.resolve()), str(raised.exception))
        self.assertNotIn(4300, [pid for e in self.events if e[0] == "signal" for pid in e[2]], "never signalled")
        self.assertIn(("unmount", str(self.volume.resolve()), True, True), self.events)
        self.assertNotIn(("unmount", str(self.volume.resolve()), True, False), self.events)
        self.assertNotIn("rmtree", self.kinds())
        self.assertTrue((self.volume / "prefs.js").exists(), "nothing removed through a mounted volume")

    def test_a_process_that_might_be_the_session_s_is_waited_for_before_the_unmount(self):
        """#1055: one that ends by itself within the wait lets the volume go and the folder with it: the stop waits for
        it, so the stop does not return it and no warning reports it."""
        self.maybe = [4300]
        self.session.STOP_WAIT = 5.0  # time for the looks below
        real = self.session.scan
        looks = []

        def scan():
            if not self.live:  # the looks of the wait, after the SIGKILL
                looks.append("look")
                if len(looks) > 2:
                    self.maybe.clear()  # the helper ended by itself, at the wait's third look
            return real()

        stop_processes = self.session.stop_processes
        returned = []

        def stopped():
            returned.extend(stop_processes())
            return list(returned)

        self.session.scan = scan
        self.session.stop_processes = stopped
        with warnings.catch_warnings(record=True) as warned:
            warnings.simplefilter("always")
            self.cleanup()
        self.assertEqual(returned, [], "the stop returned before the helper ended: it was not waited for")
        self.assertEqual([str(w.message) for w in warned if issubclass(w.category, RuntimeWarning)], [])
        self.assertNotIn(("unmount", str(self.volume.resolve()), True, True), self.events)
        self.assertNotIn(4300, [pid for e in self.events if e[0] == "signal" for pid in e[2]], "never signalled")
        self.assertEqual(self.kinds()[-2:], ["unmount", "rmtree"])
        self.assertFalse(self.session.tmp.exists())

    def test_a_process_that_outlived_the_wait_and_went_before_the_unmount_does_not_keep_the_folder(self):
        """#1064: the decision reads the processes after the unmount; the one still there after the wait is reported."""
        self.stubborn = True
        stop_processes = self.session.stop_processes

        def stopped_late():
            left = stop_processes()
            self.live.clear()  # gone after the wait, before the unmount's guard is asked
            return left

        self.session.stop_processes = stopped_late
        with self.assertWarnsRegex(
            RuntimeWarning, r"\[4101, 4102\], the session's or maybe its, were still there after the stop's 0.5 s wait"
        ):
            self.cleanup()
        self.assertIn(("unmount", str(self.volume.resolve()), True, False), self.events)
        self.assertEqual(self.kinds()[-1], "rmtree")
        self.assertFalse(self.session.tmp.exists())

    def test_one_that_might_be_the_session_s_and_went_before_the_unmount_is_not_said_to_have_outlived_sigkill(self):
        """#1055, #1064: it was waited for, never signalled, and the warning that reports it says nothing of SIGKILL."""
        self.maybe = [4300]
        stop_processes = self.session.stop_processes

        def stopped_late():
            left = stop_processes()
            self.maybe.clear()  # the helper ended by itself after the wait, before the unmount's guard is asked
            return left

        self.session.stop_processes = stopped_late
        with self.assertWarns(RuntimeWarning) as warned:
            self.cleanup()
        self.assertNotIn(4300, [pid for e in self.events if e[0] == "signal" for pid in e[2]], "never signalled")
        message = str(warned.warning)
        self.assertIn("[4300]", message)
        self.assertNotIn("SIGKILL", message, "a process that was never signalled is not said to have outlived SIGKILL")
        self.assertEqual(self.kinds()[-1], "rmtree")
        self.assertFalse(self.session.tmp.exists())

    def test_a_process_that_turns_up_after_the_stop_keeps_the_folder(self):
        """#1064: why the list read after the unmount decides: the stop's own list knew nothing of this one."""
        del self.mounts[1:]
        stop_processes = self.session.stop_processes

        def started_meanwhile():
            left = stop_processes()
            self.live.append(4400)
            return left

        self.session.stop_processes = started_meanwhile
        with self.assertRaisesRegex(RuntimeError, r"left processes \[4400\]"):
            self.cleanup()
        self.assertNotIn("rmtree", self.kinds())
        self.assertTrue(self.session.tmp.exists())

    def test_a_volume_mounted_after_the_unmount_s_last_look_keeps_the_folder(self):
        """#1064: a process mounts a volume after the unmount's last read of the table and is gone by the decision:
        the table is read once more once no process is left."""
        late = str(self.session.tmp.resolve() / "home" / "late")
        Path(late).mkdir()
        unmount_volumes = self.session.unmount_volumes

        def mounted_meanwhile():
            left = unmount_volumes()
            self.mounts.append((60, late))
            return left

        self.session.unmount_volumes = mounted_meanwhile
        with self.assertRaisesRegex(RuntimeError, "late"):
            self.cleanup()
        self.assertNotIn("rmtree", self.kinds())
        self.assertTrue(self.session.tmp.exists())

    def test_a_mount_made_meanwhile_that_gets_the_freed_mount_id_gets_its_attempt(self):
        """#1064: the kernel gives the next mount the ID just freed; one made elsewhere under the folder during the
        pass is not taken for "nothing went"."""
        later = str(self.session.tmp.resolve() / "home" / "elsewhere")
        Path(later).mkdir()
        self.on_unmount = lambda mountpoint: later not in dict(self.mounts).values() and self.mounts.append((50, later))
        self.refused = {later}
        with self.assertRaisesRegex(RuntimeError, "elsewhere"):
            self.cleanup()
        self.assertIn(("unmount", later, True, False), self.events)
        self.assertNotIn("rmtree", self.kinds())

    def test_a_volume_mounted_again_at_the_same_place_with_the_same_id_and_device_is_unmounted_too(self):
        """#1064: the same mount ID, place and device as the one that went (the device number is freed and given again
        too): the unmount that succeeded counts as a change, so the new one gets its attempt."""
        point = str(self.volume.resolve())
        again = []

        def mounted_again(mountpoint):
            if not again:
                again.append(mountpoint)
                self.mounts.append((50, point))

        self.on_unmount = mounted_again
        self.cleanup()
        self.assertEqual(self.kinds(), ["stop", "signal", "unmount", "unmount", "rmtree"])
        self.assertFalse(self.session.tmp.exists())

    def test_an_engine_a_test_started_itself_is_killed_reaped_and_holds_the_volume_until_then(self):
        """#1055 (comment): the handle a test hands over (`track`) counts until reaped, whatever the scan finds."""
        engine = mock.Mock(pid=4500, returncode=None)
        engine.wait.side_effect = subprocess.TimeoutExpired(["nulavio"], 10)
        self.assertIs(self.session.track(engine), engine)
        with self.assertRaisesRegex(RuntimeError, "4500"):
            self.cleanup()
        engine.kill.assert_called_once_with()
        self.assertIn(("unmount", str(self.volume.resolve()), True, True), self.events)
        self.assertNotIn("rmtree", self.kinds())
        self.assertEqual(self.session.tracked, (engine,), "kept until reaped")

        self.events.clear()

        def reaped(timeout=None):
            engine.returncode = -signal.SIGKILL
            return engine.returncode

        engine.wait.side_effect = reaped
        self.cleanup()
        self.assertEqual(self.session.tracked, ())
        self.assertEqual(self.kinds()[-2:], ["unmount", "rmtree"])
        self.assertFalse(self.session.tmp.exists())


class StartupChooserCleanTest(unittest.TestCase):
    """`StartupChooserTest.clean()` stops its private display even when the session's clean-up raises (#1046 review,
    round 1): the display has the runner's HOME, so no clean-up of the session reaches it."""

    def chooser_test(self):
        spec = importlib.util.spec_from_file_location("chooser", ROOT / "tests" / "integration" / "test_profile_chooser.py")
        module = importlib.util.module_from_spec(spec)
        with mock.patch.object(harness, "nulavio_engine", lambda: None):  # a unit run starts no browser binary
            spec.loader.exec_module(module)
        tmp = tempfile.TemporaryDirectory(prefix="nulavio-gps-unit-")
        self.addCleanup(tmp.cleanup)
        test = object.__new__(module.StartupChooserTest)
        test.engines = []
        test.session = mock.Mock(tmp=Path(tmp.name))
        test.xvfb = mock.Mock()
        return module, test

    def test_the_display_goes_when_the_session_s_clean_up_raises(self):
        _module, test = self.chooser_test()
        test.session.cleanup.side_effect = RuntimeError("still mounted")
        with self.assertRaisesRegex(RuntimeError, "still mounted"):
            test.clean()
        test.xvfb.terminate.assert_called_once_with()
        test.xvfb.wait.assert_called_once_with(10)

    def test_an_engine_started_by_the_test_is_handed_to_the_session(self):
        """#1055 (comment): the session's clean-up reaps it and holds each volume back until it has."""
        module, test = self.chooser_test()
        with mock.patch.object(module.subprocess, "Popen") as popen:
            engine = test.plain_start({"HOME": str(test.session.tmp / "home")})
        self.assertIs(engine, popen.return_value)
        self.assertEqual(test.engines, [engine])
        test.session.track.assert_called_once_with(engine)

    def test_a_volume_is_left_to_the_session_s_clean_up(self):
        """#1046 review, round 2: `clean()` unmounts nothing itself, so no volume is detached under an engine still on
        it; the session's clean-up, which stops the engines first, does it."""
        module, test = self.chooser_test()
        (test.session.tmp / "home" / "Banco.vault").mkdir(parents=True)
        (test.session.tmp / "home" / "Banco").mkdir()
        box = mock.Mock(mountpoint=test.session.tmp / "home" / "Banco")
        box.mounted.return_value = True
        with (
            mock.patch.object(module.storage, "Container", return_value=box),
            mock.patch.object(module.harness, "wait_until", return_value=True),
        ):
            test.clean()
        box.unmount.assert_not_called()
        test.session.cleanup.assert_called_once_with()
        test.xvfb.terminate.assert_called_once_with()


class IntegrationTeardownTest(unittest.TestCase):
    def test_module_cleanup_runs_even_when_a_session_keeps_its_folder(self):
        cases = (
            ("test_assistant_ui", "AssistantUiTest", ("provider.close", "server.__exit__"), False),
            ("test_content_filter", "ContentFilterDefaultsTest", ("server.__exit__",), False),
            ("test_dns", "DnsChoiceTest", ("doh.stop", "tmp.cleanup"), False),
            ("test_downloads_indicator", "DownloadsIndicatorTest", (), True),
            ("test_horizon_groups", "HorizonGroupsTest", ("server.__exit__",), True),
            ("test_meetings", "MeetingLinksTest", ("server.shutdown",), False),
        )
        old_prefs = {"kept": False, "changed": "original"}
        integration = ROOT / "tests" / "integration"
        with (
            mock.patch.dict(sys.modules),  # Discard integration modules whose skip decorators saw the simulated engine.
            mock.patch.object(sys, "path", [str(integration), *sys.path]),
            mock.patch.object(harness, "nulavio_engine", return_value=None),
        ):
            for module_name, class_name, callbacks, restores_prefs in cases:
                with self.subTest(module=module_name), tempfile.TemporaryDirectory() as tmp:
                    cls = getattr(importlib.import_module(module_name), class_name)
                    session = object.__new__(harness.GeckoProfileSession)
                    session.tmp = Path(tmp)
                    marker = session.tmp / "profile-in-use"
                    marker.touch()
                    session.stop = mock.Mock()
                    session.stop_processes = mock.Mock(return_value=[4101])
                    session.unmount_volumes = mock.Mock(return_value=[])
                    session.processes_left = mock.Mock(return_value=[4101])  # read again after the unmount (#1064)
                    resources = mock.MagicMock()
                    fixtures = {callback.split(".")[0]: getattr(resources, callback.split(".")[0]) for callback in callbacks}
                    prefs = {"kept": False, "changed": "temporary", "added": True}
                    with (
                        mock.patch.multiple(cls, session=session, old_prefs=old_prefs, create=True, **fixtures),
                        mock.patch.object(harness, "PROFILE_TEST_PREFS", prefs),
                    ):
                        with self.assertRaisesRegex(RuntimeError, r"left processes \[4101\].*folder is kept"):
                            cls.tearDownClass()
                        self.assertTrue(marker.is_file())
                        self.assertEqual([call[0] for call in resources.mock_calls], list(callbacks))
                        if restores_prefs:
                            self.assertIs(harness.PROFILE_TEST_PREFS, prefs)
                            self.assertEqual(prefs, old_prefs)


class SignalCheckedTest(unittest.TestCase):
    """The signal goes through a pidfd, and only to a process still checked to be the one meant once it is held."""

    def child(self, **env) -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", "import signal; signal.pause()"], env=child_env({"PATH": "/usr/bin:/bin", **env})
        )
        self.addCleanup(lambda: process.poll() is None and (process.kill() or process.wait(10)))
        return process

    def test_a_process_that_is_not_the_one_meant_is_not_signalled(self):
        process = self.child()
        self.assertEqual(harness.signal_checked([process.pid], signal.SIGKILL, lambda pid: False), [])
        self.assertIsNone(process.poll())
        self.assertEqual(harness.signal_checked([process.pid], signal.SIGKILL, lambda pid: True), [process.pid])
        self.assertEqual(process.wait(10), -signal.SIGKILL)

    def test_the_session_s_processes_are_those_with_its_home_exactly(self):
        s = object.__new__(harness.GeckoProfileSession)
        s.tmp = Path("/nonexistent/nulavio-gps-unit")
        s.env = {"HOME": "/nonexistent/nulavio-gps-unit/home"}
        ours = self.child(HOME="/nonexistent/nulavio-gps-unit/home")
        other = self.child(HOME="/nonexistent/nulavio-gps-unit/home2", XDG_CONFIG_HOME="/nonexistent/nulavio-gps-unit/home")
        self.assertTrue(harness.wait_until(lambda: s.is_session_process(ours.pid), timeout=10))
        self.assertFalse(s.is_session_process(other.pid))
        self.assertFalse(s.is_session_process(os.getpid()))
        self.assertIn(ours.pid, s.session_processes())
        self.assertNotIn(other.pid, s.session_processes())


# A Vault helper as `spawn_phone_session` starts one: Python, in a session of its own, not dumpable once it runs
# (`no_core_dumps()`); its arguments are this test's (argv[1:]). It says "ready" once it is not dumpable.
HELPER = (
    "import ctypes, signal, sys; ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0);"
    " sys.stdout.write('ready\\n'); sys.stdout.flush(); signal.pause()"
)
# The same helper, which on SIGUSR1 runs another program in its place (exec): the new program is dumpable, so its
# environment, the session's HOME included, becomes readable, under the same PID and start time.
EXECS = (
    "import ctypes, os, signal, sys; ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0);"
    " signal.signal(signal.SIGUSR1, lambda *_: os.execv(sys.executable, [sys.executable, '-I', '-c',"
    " 'import signal; signal.pause()']));"
    " sys.stdout.write('ready\\n'); sys.stdout.flush(); signal.pause()"
)
# Its parent, standing for the session's `vault api` process: it starts the helper, prints the helper's PID, and then
# either stays (argv[1] "stay") or exits, leaving the helper to whoever reaps orphans.
PARENT = (
    "import subprocess, sys; helper = subprocess.Popen([sys.executable, '-I', '-c', sys.argv[2], *sys.argv[3:]],"
    " stdout=subprocess.PIPE, start_new_session=True); helper.stdout.readline(); print(helper.pid, flush=True);"
    " sys.argv[1] == 'stay' and __import__('signal').pause()"
)


class UnreadableProcessTest(unittest.TestCase):
    """#1055: a process of the session that is not dumpable, real and the test's own: its environment cannot be read."""

    def setUp(self):
        tmp = Path(tempfile.mkdtemp(prefix="nulavio-gps-unit-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        s = object.__new__(harness.GeckoProfileSession)
        s.tmp = tmp
        s.env = {"HOME": str(tmp / "home")}
        s.client = None
        s.STOP_WAIT = 10.0
        s.born = harness.boot_ticks()  # as __init__ records it, before anything of the session starts
        self.session = s

    def helper(self, *args: str, parent: str = "stay", env: dict | None = None, code: str = HELPER) -> int:
        """Starts the helper through its parent, with the session's HOME unless `env` says otherwise; returns its PID.
        The test keeps a pidfd on it, so it is stopped at the end and only it."""
        started = subprocess.Popen(
            [sys.executable, "-I", "-c", PARENT, parent, code, *args],
            env=child_env({"PATH": "/usr/bin:/bin", **(env or {"HOME": self.session.env["HOME"]})}),
            stdout=subprocess.PIPE,
        )
        self.addCleanup(lambda: started.poll() is None and (started.kill() or started.wait(10)))
        self.addCleanup(started.stdout.close)
        pid = int(started.stdout.readline())
        handle = os.pidfd_open(pid)
        self.addCleanup(os.close, handle)
        self.addCleanup(self.stop_helper, handle)
        if parent == "exit":
            self.assertEqual(started.wait(10), 0)
        self.parent = started
        with self.assertRaises(PermissionError, msg="the helper's environment is readable: the case is not made"):
            Path(f"/proc/{pid}/environ").read_bytes()
        return pid

    def test_a_look_that_reads_an_empty_environment_counts_the_process_as_unreadable(self):
        """A look that lands while a helper is inside execve() opens its environ and reads nothing (the new image is
        dumpable before its environment is set). Such a look must not count the helper as neither the session's nor
        possibly the session's, or a clean-up whose last look hits it removes the folder under it."""
        pid = self.helper(parent="exit")
        self.assertEqual(self.session.attribution(pid), harness.GeckoProfileSession.MAYBE)
        read_bytes = Path.read_bytes

        def mid_exec(path: Path) -> bytes:
            return b"" if str(path) == f"/proc/{pid}/environ" else read_bytes(path)

        with mock.patch.object(Path, "read_bytes", mid_exec):
            self.assertEqual(self.session.attribution(pid), harness.GeckoProfileSession.MAYBE)
            self.assertIn(pid, self.session.processes_left())

    @staticmethod
    def stop_helper(handle: int) -> None:
        try:
            signal.pidfd_send_signal(handle, signal.SIGKILL)
        except ProcessLookupError:
            pass

    @staticmethod
    def ended(pid: int) -> bool:
        stat = harness.proc_stat(pid)
        return stat is None or stat[0] in ("Z", "X")

    def test_a_helper_whose_parent_is_the_session_s_is_the_session_s_and_is_stopped(self):
        pid = self.helper()
        self.assertTrue(self.session.is_session_process(pid))
        self.assertIn(pid, self.session.session_processes())
        self.assertIn(self.parent.pid, self.session.session_processes())
        left = self.session.stop_processes()
        self.assertNotIn(pid, left)
        self.assertTrue(harness.wait_until(lambda: self.ended(pid), timeout=10), "the helper was not stopped")

    def test_a_helper_stays_the_session_s_once_its_parent_is_killed(self):
        """Seen while its parent was there, it is still the session's once it is reparented, so the kill of the
        parent before it in the same look does not leave it out."""
        pid = self.helper()
        self.assertTrue(self.session.is_session_process(pid))
        self.parent.kill()
        self.parent.wait(10)
        self.assertTrue(harness.wait_until(lambda: harness.proc_stat(pid)[1] != self.parent.pid, timeout=10))
        self.assertTrue(self.session.is_session_process(pid))
        self.session.stop_processes()
        self.assertTrue(harness.wait_until(lambda: self.ended(pid), timeout=10), "the helper was not stopped")

    def test_a_helper_whose_arguments_name_the_session_s_folder_is_the_session_s(self):
        """`vault autolock --path P`, its parent gone: the path names the session's folder."""
        pid = self.helper("vault", "autolock", "--path", str(self.session.tmp / "home" / "profiles" / "Banco"), parent="exit")
        self.assertTrue(self.session.is_session_process(pid))
        self.session.stop_processes()
        self.assertTrue(harness.wait_until(lambda: self.ended(pid), timeout=10), "the helper was not stopped")

    def test_a_helper_whose_parent_has_gone_might_be_the_session_s_and_is_left_but_not_signalled(self):
        """`vault phone-session`, its parent gone and its profile read from stdin: nothing shows whose it is."""
        pid = self.helper("vault", "phone-session", parent="exit")
        self.assertFalse(self.session.is_session_process(pid))
        self.assertIn(pid, self.session.unattributed_processes())
        self.assertIn(pid, self.session.processes_left())
        self.session.STOP_WAIT = 0.5
        self.assertIn(pid, self.session.stop_processes())
        self.assertFalse(self.ended(pid), "a process that might not be the session's was signalled")

    def test_a_tracked_engine_s_helper_is_the_session_s_though_it_is_reparented_before_the_first_look(self):
        """#1055: a helper whose only link to the session is its parent, an engine the test handed over (`track`), is
        seen as the session's before that engine is killed, so it is stopped once reparented, not left as one that
        might be the session's to hold the folder and the volumes."""
        pid = self.helper("vault", "phone-session")
        engine = self.session.track(self.parent)
        kill = engine.kill

        def kill_and_reparent():
            kill()
            self.assertTrue(harness.wait_until(lambda: harness.proc_stat(pid)[1] != engine.pid, timeout=10))

        engine.kill = kill_and_reparent  # the helper is reparented before the stop's first look
        self.session.STOP_WAIT = 0.5
        left = self.session.stop_processes()
        self.assertNotIn(pid, left)
        self.assertTrue(harness.wait_until(lambda: self.ended(pid), timeout=10), "the helper was not stopped")
        self.assertEqual(self.session.tracked, (), "the engine is reaped")

    def test_the_error_says_what_each_process_left_is(self):
        """#1559: a bare PID in the error said nothing once the run was over. Each one left is named with what the
        clean-up took it for (one that might be the session's is never signalled), its state, parent and name."""
        pid = self.helper("vault", "phone-session", parent="exit")
        self.session.STOP_WAIT = 0.5
        self.session.stop = lambda: None
        self.session.unmount_volumes = list
        with self.assertRaises(RuntimeError) as raised:
            self.session.cleanup()
        name = Path(f"/proc/{pid}/comm").read_text().strip()
        message = str(raised.exception)
        self.assertRegex(message, rf"left processes \[[\d, ]*\b{pid}\b[\d, ]*\] and still mounted \[\], so its folder is kept: ")
        self.assertRegex(
            message,
            rf"\b{pid} {re.escape(repr(name))} \(might be the session's, never signalled;"
            rf" state S, parent \d+ '[^']*', started \+",
        )
        self.assertFalse(self.ended(pid), "it was signalled")
        self.assertTrue(self.session.tmp.exists())
        self.assertEqual(self.session.describe_processes([2**22 + 1]), f"{2**22 + 1} gone")  # above any PID the kernel gives

    def test_a_helper_that_runs_a_readable_program_between_two_looks_still_keeps_the_folder(self):
        """#1064: one that might be the session's and, while the processes are read after the unmount, runs a program
        whose environment shows the session's HOME, is counted once, as one or the other, never as neither: with no
        volume, the folder is kept while it runs."""
        pid = self.helper("vault", "phone-session", parent="exit", code=EXECS)
        self.session.STOP_WAIT = 0.5
        self.session.stop = lambda: None
        unmounted = []
        self.session.unmount_volumes = lambda: unmounted.append(True) or []
        attribution = self.session.attribution

        def readable() -> bool:
            try:
                return f"HOME={self.session.env['HOME']}".encode() in Path(f"/proc/{pid}/environ").read_bytes()
            except OSError:
                return False

        def execs_after_the_first_look(seen: int):
            verdict = attribution(seen)
            if seen == pid and unmounted and not readable():
                os.kill(pid, signal.SIGUSR1)
                self.assertTrue(harness.wait_until(readable, timeout=10), "the helper did not run the other program")
            return verdict

        self.session.attribution = execs_after_the_first_look
        with self.assertRaisesRegex(RuntimeError, r"left processes \[[\d, ]*\] and still mounted \[\]") as raised:
            self.session.cleanup()
        # The helper is among those left, not the only one: a process of this user that is not dumpable and started
        # after the session, another test run's helper on the same machine, is one that might be the session's too
        # (#1399). Any other one left is not the session's.
        left = [int(each) for each in re.findall(r"\d+", re.search(r"left processes \[([\d, ]*)\]", str(raised.exception))[1])]
        self.assertIn(pid, left)
        self.assertEqual([each for each in left if each != pid and self.session.is_session_process(each)], [])
        self.assertTrue(readable(), "the case is not made: the helper still runs the first program")
        self.assertTrue(self.session.tmp.exists(), "the folder was removed while one of the session's processes ran")
        self.assertFalse(self.ended(pid))

    def test_a_process_not_dumpable_that_started_before_the_session_is_not_the_session_s(self):
        pid = self.helper("vault", "phone-session", parent="exit", env={"HOME": "/nonexistent/nulavio-gps-unit/other"})
        started = harness.proc_stat(pid)[2]
        self.assertTrue(harness.wait_until(lambda: harness.boot_ticks() > started, timeout=10))
        self.session.born = harness.boot_ticks()
        self.assertIsNone(self.session.attribution(pid))
        self.assertNotIn(pid, self.session.processes_left())


if __name__ == "__main__":
    unittest.main()
