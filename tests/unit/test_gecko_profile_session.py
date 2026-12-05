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
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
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
        with mock.patch.object(harness.subprocess, "Popen") as popen:
            self.assertEqual(s.start(*urls, **kwargs), "client")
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
        s.session_processes = lambda: list(self.live)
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
        s.env = {"HOME": "/nonexistent/nulavio-gps-unit/home"}
        ours = self.child(HOME="/nonexistent/nulavio-gps-unit/home")
        other = self.child(HOME="/nonexistent/nulavio-gps-unit/home2", XDG_CONFIG_HOME="/nonexistent/nulavio-gps-unit/home")
        self.assertTrue(harness.wait_until(lambda: s.is_session_process(ours.pid), timeout=10))
        self.assertFalse(s.is_session_process(other.pid))
        self.assertFalse(s.is_session_process(os.getpid()))
        self.assertIn(ours.pid, s.session_processes())
        self.assertNotIn(other.pid, s.session_processes())


if __name__ == "__main__":
    unittest.main()
