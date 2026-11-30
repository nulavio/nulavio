"""`GeckoProfileSession.start()` keeps working for the subclasses that override `enable_marionette` (#875).

The site tools (`scripts/site/capture_site.py`, `scripts/site/record_site.py`) override `enable_marionette(profile_dir)`
with one argument and call the inherited `start()` with none. Since #884 `start()` can also leave the first-run sequence
on; its default path must still make the one-argument call. No engine is started: the launch steps are replaced.

`cleanup()` stops the session's processes, then unmounts each volume under its folder, and only then removes the
folder (#1038); its pieces (the processes, the mount table, the unmount) are faked, apart from a real child process for
the signal sent through a pidfd.
"""

from __future__ import annotations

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
        self.mounts = {str(self.volume.resolve())}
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
                test.mounts.discard(str(mountpoint))

        return Container()

    def cleanup(self):
        real_rmtree = harness.shutil.rmtree

        def rmtree(path, *args, **kwargs):
            self.events.append(("rmtree", Path(path)))
            return real_rmtree(path, *args, **kwargs)

        with (
            mock.patch.object(harness, "signal_checked", side_effect=self.signal_checked, create=True),
            mock.patch.object(self.storage, "mounted_paths", side_effect=lambda: set(self.mounts)),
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
        with self.assertRaisesRegex(RuntimeError, "still mounted"):
            self.cleanup()
        self.assertIn(("unmount", str(self.volume.resolve()), True, True), self.events)
        self.assertNotIn("rmtree", [e if isinstance(e, str) else e[0] for e in self.events])
        self.assertTrue((self.volume / "prefs.js").exists(), "nothing removed through a mounted volume")

    def test_a_session_with_no_volume_still_removes_its_folder(self):
        self.mounts.clear()
        self.cleanup()
        self.assertEqual([e if isinstance(e, str) else e[0] for e in self.events], ["stop", "signal", "rmtree"])
        self.assertFalse(self.session.tmp.exists())


class SignalCheckedTest(unittest.TestCase):
    """The signal goes through a pidfd, and only to a process still checked to be the one meant once it is held."""

    def child(self, **env) -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", "import signal; signal.pause()"], env={"PATH": "/usr/bin:/bin", **env}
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
