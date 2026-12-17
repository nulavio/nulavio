"""`nulavio run --confined`: the real engine inside bubblewrap (docs/security/phase5-spikes.md).

Checked from inside the browser (chrome code): files outside the profile and
Downloads are not there, the profile is writable, /dev is bubblewrap's own,
and the engine's own content sandbox is as strong as without confinement; from outside: every content
process runs under seccomp, and a running profile is not reopened "confined"
through the running instance. With the Downloads and data folders reached
through symlinks, the confined browser uses the real profile and a download
lands in the real folder (#711); so it does with the home folder itself a
symlink in a hidden folder, which also keeps the desktop's settings (#722).
A confined start is coordinated with a Vault protection and the undo of an
interrupted one, in both orders, by the launcher's hold of the host's
migration lock (#1561, ConfinedMigrationLockTest).

The profile chooser's check of a protected profile's folder (#1495: a handle on it through js-ctypes, its mount read
from /proc/self/fdinfo) cannot run here as test_profile_chooser.py runs it (#1514): `nulavio run --confined` starts a
launcher profile with `--profile`, which is not in the engine's profile group, so the Shell does not open the chooser
there (NulavioProfiles.availability: "unregistered", whose words, err_unregistered, are "Switching profiles is not
available in a window started with --profile."); the group's profiles are started by the engine, never confined
(docs/security/phase5-spikes.md); and inside, only the profile and Downloads are put back (confine.wrap), so `P.vault`,
the other profiles' folders and the Vault's helper are not there, and the chooser would read any folder it could see
as a plain profile, before it takes a handle. What test_05 checks instead is the part confinement could change: the
engine's parent process takes such a handle on its own profile folder and reads its mount, as the chooser does.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "launcher"))
import harness
from vault_interrupt import INTERRUPTED_MIGRATION

from nulavio_launcher import confine, profile
from nulavio_launcher.vault import cli as vault_cli
from nulavio_launcher.vault import profiles, sodium, storage

ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "artificial password 8"


def bwrap_works() -> bool:
    try:
        confine.check()
        return True
    except confine.ConfineError:
        return False


def descendants(pid: int) -> list[int]:
    children: dict[int, list[int]] = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                parent = int((entry / "stat").read_text().rsplit(")", 1)[1].split()[1])
            except (OSError, IndexError, ValueError):
                continue
            children.setdefault(parent, []).append(int(entry.name))
    found, todo = [], [pid]
    while todo:
        current = todo.pop()
        found.append(current)
        todo += children.get(current, [])
    return found


@unittest.skipUnless(harness.engine_available() and bwrap_works(), "needs a Gecko engine and a working bubblewrap")
class ConfinedRunTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.session = harness.Session(profile="confined", run_args=("--confined",))
        cls.secret = cls.session.tmp / "outside-the-profile.txt"
        cls.secret.write_text("artificial, never a real secret\n")
        cls.m = cls.session.start()

    @classmethod
    def tearDownClass(cls):
        cls.session.cleanup()

    def chrome_async(self, body: str, args=()):
        script = "const done = arguments[arguments.length - 1];"
        script += "(async () => {" + body + "})().then(done, e => done({error: String(e)}));"
        self.m.set_context("chrome")
        try:
            return self.m.execute_async(script, list(args))
        finally:
            self.m.set_context("content")

    def test_01_started_inside_bubblewrap(self):
        command = Path(f"/proc/{self.session.process.pid}/cmdline").read_bytes().split(b"\0")
        self.assertTrue(command[0].decode().endswith("bwrap"), command[:2])

    def test_02_the_browser_sees_only_its_profile_and_downloads(self):
        # The session bus and the user's service manager, where the host has them, are not there inside.
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        session = [str(Path(runtime) / n) for n in ("bus", "systemd") if runtime and (Path(runtime) / n).exists()]
        seen = self.chrome_async(
            "const [secret, repo, profile, downloads, session] = arguments;"
            "const reachable = [];"
            "for (const path of session) { if (await IOUtils.exists(path)) reachable.push(path); }"
            "return {secret: await IOUtils.exists(secret), repo: await IOUtils.exists(repo),"
            " profileWritable: await IOUtils.writeUTF8(profile, 'x').then(() => true, () => false),"
            " downloads: await IOUtils.exists(downloads), session: reachable};",
            [str(self.secret), str(ROOT / "README.md"), str(self.session.profile_dir / "confined-probe.txt"),
             str(confine.download_dir()), session],
        )  # fmt: skip
        repo_in_home = ROOT.resolve().is_relative_to(Path.home().resolve())
        expected = {"secret": False, "repo": not repo_in_home, "profileWritable": True, "downloads": True, "session": []}
        self.assertEqual(seen, expected)

    def test_02b_dev_is_bubblewraps_own_with_the_gpu_and_cameras(self):
        # No input devices, terminals of the session or other hardware inside; the GPU and cameras when present.
        seen = self.chrome_async(
            "return {dev: (await IOUtils.getChildren('/dev')).map(p => PathUtils.filename(p)),"
            " pts: (await IOUtils.getChildren('/dev/pts')).map(p => PathUtils.filename(p))};"
        )
        own = {"console", "core", "fd", "full", "null", "ptmx", "pts", "random", "shm", "stderr", "stdin", "stdout",
               "tty", "urandom", "zero"}  # fmt: skip
        self.assertLessEqual(set(seen["dev"]), own | {p.name for p in confine.device_nodes()}, seen["dev"])
        self.assertEqual(seen["pts"], ["ptmx"])

    def test_03_the_engine_sandbox_is_unchanged(self):
        sandbox = self.chrome_async(
            'const {Troubleshoot} = ChromeUtils.importESModule("resource://gre/modules/Troubleshoot.sys.mjs");'
            "const s = (await Troubleshoot.snapshot()).sandbox;"
            "return {level: s.contentSandboxLevel, effective: s.effectiveContentSandboxLevel,"
            " userns: s.hasUserNamespaces, seccomp: s.hasSeccompBPF};"
        )
        self.assertEqual(sandbox["effective"], sandbox["level"], sandbox)
        self.assertTrue(sandbox["seccomp"])
        self.m.navigate("data:text/html,<p id=x>ok</p>")
        self.assertEqual(self.m.execute("return document.getElementById('x').textContent;"), "ok")

        def seccomp_of_content_processes() -> list[str]:
            found = []
            for pid in descendants(self.session.process.pid):
                try:
                    status = Path(f"/proc/{pid}/status").read_text()
                    argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
                except OSError:
                    continue
                # Web content processes; with the engine's fork server their arguments become one string ending in "tab".
                line = b" ".join(a for a in argv if a)
                if b"-contentproc" in line and line.endswith(b" tab"):
                    found.append(re.search(r"Seccomp:\s+(\d)", status).group(1))
            return found

        # A process the engine has just started applies its filter while it starts up, so one snapshot
        # in which every web content process is filtered is required; one running unfiltered never passes.
        samples: list[list[str]] = []

        def all_filtered() -> bool:
            samples.append(seccomp_of_content_processes())
            return bool(samples[-1]) and set(samples[-1]) == {"2"}

        self.assertTrue(harness.wait_until(all_filtered, timeout=30), f"seccomp modes seen: {samples[-3:]}")

    def test_04_an_open_profile_is_not_reopened_confined(self):
        # (--allow-weakened: the test's own Marionette prefs are a Guard finding, checked before this.)
        result = self.session.nulavio("run", "--confined", "--dry-run", "--allow-weakened", "--profile", "confined", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("already open", result.stderr)

    def test_05_the_engine_reads_the_mount_a_handle_on_its_profile_folder_is_on(self):
        """#1514: what the chooser's check of a folder does (browser/shell/chooser/chooser.mjs, `mounted` and `mountOf`,
        #1495), from the confined engine's parent process: open(2) through js-ctypes with O_PATH | O_CLOEXEC on the
        profile's folder, its links followed as nsIFile's normalize() follows them, `mnt_id` read from
        /proc/self/fdinfo, and that id found among the rows of /proc/self/mountinfo at that folder (here the profile's
        own bind mount), the paths compared byte for byte after the table's escapes are undone."""
        seen = self.chrome_async(
            "const [given] = arguments;"
            "const file = Cc['@mozilla.org/file/local;1'].createInstance(Ci.nsIFile); file.initWithPath(given);"
            "file.normalize(); const where = file.path;"
            'const { ctypes } = ChromeUtils.importESModule("resource://gre/modules/ctypes.sys.mjs");'
            "const lib = ctypes.open('a.out');"
            "try {"
            " const open = lib.declare('open', ctypes.default_abi, ctypes.int, ctypes.char.ptr, ctypes.int, ctypes.int);"
            " const close = lib.declare('close', ctypes.default_abi, ctypes.int, ctypes.int);"
            " const fd = open(where, 0o10000000 | 0o2000000, 0);"  # O_PATH | O_CLOEXEC, as the chooser's
            " if (fd < 0) { return {handle: false, errno: ctypes.errno}; }"
            " let info, table;"
            " try {"
            "  info = new TextDecoder().decode(await IOUtils.read(`/proc/self/fdinfo/${fd}`, {maxBytes: 4096}));"
            "  table = await IOUtils.read('/proc/self/mountinfo', {maxBytes: 4 * 1024 * 1024});"
            " } finally { close(fd); }"
            " const bytewise = new TextDecoder('windows-1252');"
            " const unescape = f => f.replace(/\\\\([0-7]{3})/g, (_m, o) => String.fromCharCode(parseInt(o, 8)));"
            " const wanted = bytewise.decode(new TextEncoder().encode(where));"
            " const rows = bytewise.decode(table).split('\\n').map(line => line.split(' '))"
            "  .filter(fields => unescape(fields[4] ?? '') === wanted).map(fields => fields[0]);"
            " return {handle: true, mount: /^mnt_id:\\s*(\\d+)\\s*$/m.exec(info)?.[1] ?? null, rows, where};"
            "} finally { lib.close(); }",
            [str(self.session.profile_dir)],
        )
        self.assertTrue(seen.get("handle"), seen)
        self.assertIsNotNone(seen["mount"], seen)
        self.assertIn(seen["mount"], seen["rows"], seen)


@unittest.skipUnless(harness.engine_available() and bwrap_works(), "needs a Gecko engine and a working bubblewrap")
class ConfinedThroughLinksTest(unittest.TestCase):
    """~/Downloads and ~/.local/share as links to another disk (#711): both links are in the hidden home folder."""

    @classmethod
    def setUpClass(cls):
        cls.session = session = harness.Session(profile="confined-links", run_args=("--confined",))
        cls.disk, cls.user = session.tmp / "disk", session.tmp / "user"
        (cls.disk / "share").mkdir(parents=True)
        (cls.disk / "Downloads").mkdir()
        (cls.user / ".local").mkdir(parents=True)
        (cls.user / ".config").mkdir()
        # The desktop's own setting, which both the engine and the launcher read.
        (cls.user / ".config/user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/Downloads"\n')
        (cls.user / "Downloads").symlink_to(cls.disk / "Downloads")
        (cls.user / ".local/share").symlink_to(cls.disk / "share")
        if session.home.exists():  # the harness's seeded cache
            shutil.move(session.home, cls.disk / "share/nulavio")
        session.home = cls.user / ".local/share/nulavio"  # the data folder, reached through the link
        session.env.update(HOME=str(cls.user), NULAVIO_HOME=str(session.home))
        for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
            session.env.pop(name, None)  # the engine finds the Downloads folder from this home's settings
        cls.m = session.start()  # the Marionette port file is read from the real profile

    @classmethod
    def tearDownClass(cls):
        cls.session.cleanup()

    def test_01_the_real_profile_is_used(self):
        self.m.set_context("chrome")
        try:
            seen = self.m.execute(
                "const profile = Services.dirsvc.get('ProfD', Ci.nsIFile).path;"
                "return IOUtils.writeUTF8(PathUtils.join(profile, 'linked-probe.txt'), 'x').then(() => profile);"
            )
        finally:
            self.m.set_context("content")
        self.assertEqual(seen, str(self.session.profile_dir))
        self.assertTrue((self.disk / "share/nulavio/data/profiles/confined-links/linked-probe.txt").is_file())

    def test_02_a_download_lands_in_the_real_downloads_folder(self):
        script = (
            "const done = arguments[arguments.length - 1];"
            "(async () => {"
            'const {Downloads} = ChromeUtils.importESModule("resource://gre/modules/Downloads.sys.mjs");'
            "const dir = await Downloads.getSystemDownloadsDirectory();"
            "const target = PathUtils.join(dir, 'confined-download.txt');"
            "const download = await Downloads.createDownload({source: 'data:text/plain,confined', target});"
            "await download.start();"
            "return dir;"
            "})().then(done, e => done({error: String(e)}));"
        )
        self.m.set_context("chrome")
        try:
            folder = self.m.execute_async(script, [])
        finally:
            self.m.set_context("content")
        self.assertEqual(folder, str(self.user / "Downloads"))
        self.assertEqual((self.disk / "Downloads/confined-download.txt").read_text(), "confined")


@unittest.skipUnless(harness.engine_available() and bwrap_works(), "needs a Gecko engine and a working bubblewrap")
class ConfinedLinkedHomeTest(unittest.TestCase):
    """$HOME itself a link in a folder hidden inside (/home/u linked to another disk, #722).

    The link is made in /tmp, which confined mode always hides, whatever $TMPDIR is. The desktop's setting names a
    Downloads folder that is not the default one, so it is only found if the settings are there at $HOME.
    """

    @classmethod
    def setUpClass(cls):
        # Class cleanups, not tearDownClass: they also run when the start fails (the engine stopped, both folders gone).
        cls.session = session = harness.Session(profile="confined-home", run_args=("--confined",))
        cls.addClassCleanup(session.cleanup)
        cls.user = session.tmp / "user"
        (cls.user / ".config").mkdir(parents=True)
        (cls.user / ".config/user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/Transfers"\n')
        # In /tmp, which confined mode hides, as /home with the users in it would be.
        cls.users = Path(tempfile.mkdtemp(prefix="nulavio-itest-users-", dir="/tmp"))
        cls.addClassCleanup(shutil.rmtree, cls.users, True)
        cls.home = cls.users / "u"
        cls.home.symlink_to(cls.user)
        (cls.user / ".local/share").mkdir(parents=True)
        if session.home.exists():  # the harness's seeded cache
            shutil.move(session.home, cls.user / ".local/share/nulavio")
        session.home = cls.home / ".local/share/nulavio"  # the data folder, reached through the home link
        session.env.update(HOME=str(cls.home), NULAVIO_HOME=str(session.home))
        for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
            session.env.pop(name, None)  # the engine finds the Downloads folder from this home's settings
        cls.m = session.start()

    def test_01_the_settings_are_read_at_home(self):
        self.m.set_context("chrome")
        try:
            seen = self.m.execute(
                "return IOUtils.readUTF8(PathUtils.join(Services.dirsvc.get('Home', Ci.nsIFile).path,"
                " '.config', 'user-dirs.dirs')).catch(e => 'missing: ' + e);"
            )
        finally:
            self.m.set_context("content")
        self.assertIn("Transfers", seen)

    def test_02_a_download_lands_in_the_real_downloads_folder(self):
        script = (
            "const done = arguments[arguments.length - 1];"
            "(async () => {"
            'const {Downloads} = ChromeUtils.importESModule("resource://gre/modules/Downloads.sys.mjs");'
            "const dir = await Downloads.getSystemDownloadsDirectory();"
            "const target = PathUtils.join(dir, 'confined-download.txt');"
            "const download = await Downloads.createDownload({source: 'data:text/plain,confined', target});"
            "await download.start();"
            "return dir;"
            "})().then(done, e => done({error: String(e)}));"
        )
        self.m.set_context("chrome")
        try:
            folder = self.m.execute_async(script, [])
        finally:
            self.m.set_context("content")
        self.assertEqual(folder, str(self.home / "Transfers"))
        self.assertEqual((self.user / "Transfers/confined-download.txt").read_text(), "confined")


def started_at(pid: int) -> int | None:
    """A process's start time (clock ticks since boot), None when it is gone: with its PID, what names it."""
    return (harness.proc_stat(pid) or (None, None, None))[2]


def tree(root: int) -> dict[int, int]:
    """`root` and the processes under it now, each by its start time. One whose parent is no longer in that tree when
    its start time is read (it exited, and its PID went to another process meanwhile) is left out."""
    under = set(harness.descendants(root))
    found = {}
    for pid in (root, *under):
        stat = harness.proc_stat(pid)
        if stat and (pid == root or stat[1] in under or stat[1] == root):
            found[pid] = stat[2]
    return found


def kill_tree(found: dict[int, int]) -> None:
    """SIGKILL to each process of `tree()` that is still the one seen there (its start time, read once a handle on it
    is held): a PID that another process got since is never signalled."""
    harness.signal_checked(list(found), signal.SIGKILL, lambda pid: started_at(pid) == found[pid])


def end_sandbox(process: subprocess.Popen) -> None:
    """Ends a started `nulavio run` or bubblewrap and every process under it: the engine is in a session of its own
    inside bubblewrap (--new-session), so the process group alone would leave it running. `process` is this test's own
    child, not reaped yet, so its PID is still its own."""
    if process.poll() is None:
        kill_tree(tree(process.pid))
    process.wait(timeout=30)


def parent_of(pid: int) -> int:
    return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])


def open_files(pid: int) -> list[str]:
    found = []
    for fd in os.listdir(f"/proc/{pid}/fd"):
        with contextlib.suppress(OSError):
            found.append(os.readlink(f"/proc/{pid}/fd/{fd}"))
    return found


@unittest.skipUnless(harness.engine_available() and bwrap_works(), "needs a Gecko engine and a working bubblewrap")
class ConfinedMigrationLockTest(unittest.TestCase):
    """#1561: a confined start is coordinated with a Vault protection and the undo of an interrupted one. Inside
    bubblewrap the profile's parent is an in-memory folder, so the engine (engine patch 0018 or not) sees neither the
    host's `<profile>.migrating.lock` nor its `<profile>.plaintext-migrating`; the launcher holds that lock on the host
    from before it looks inside the profile until the engine holds the profile's lock (storage.hold_for_start), and
    gives bubblewrap a copy (`--sync-fd`). The launcher coordinates, so this runs on any engine.

    A refusal is checked through the real command, its --dry-run form first. On main, `nulavio run` took no lock with
    nothing staged, so that form printed the command (0) while the lock was held: test_01 fails there without starting
    a browser. A staged folder was already handled on main (recover_interrupted): it waited for a held lock and then
    refused ("migrating"), and refused one with no holder ("staging-refused"), so the refusals of test_02 and test_03
    pass there, and those tests fail on main only for the start that follows. The profile is then opened as the
    harness opens one, by the command the dry run printed, started the way the launcher starts it (`coordinated`: hold,
    confine.start, hand-over); test_05 and test_06 start it through the whole command."""

    NAME = "confined-lock"

    def setUp(self):
        self.session = harness.Session(profile=self.NAME, run_args=("--confined",))
        self.addCleanup(self.session.cleanup)
        # Confined mode refuses an X11-only session (any X client reads the others), as the integration machine's
        # Xvfb is: these tests run the engine headless, with no display at all.
        for name in ("WAYLAND_DISPLAY", "DISPLAY"):
            self.session.env.pop(name, None)
        self.session.env["MOZ_HEADLESS"] = "1"
        self.path = self.session.profile_dir
        self.lock = self.path.with_name(self.NAME + ".migrating.lock")
        self.staging = self.path.with_name(self.NAME + ".plaintext-migrating")
        self.prof = profile.Profile(name=self.NAME, path=self.path)

    def run_confined(self, *, dry_run: bool) -> tuple[subprocess.CompletedProcess, float]:
        """`nulavio run --confined` on the profile, as a person runs it (--allow-weakened: the harness's Marionette
        prefs are a Guard finding). Its own session, ended with everything under it after the test."""
        argv = [str(ROOT / "bin" / "nulavio"), "run", "--confined", "--allow-weakened", "--profile", self.NAME]
        argv += ["--dry-run"] if dry_run else []
        started = time.monotonic()
        process = subprocess.Popen(
            argv, env=self.session.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True
        )
        self.addCleanup(end_sandbox, process)
        try:
            out, err = process.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            end_sandbox(process)
            out, err = process.communicate()
        took = time.monotonic() - started
        return subprocess.CompletedProcess(argv, process.returncode, os.fsdecode(out), os.fsdecode(err)), took

    def coordinated(self, command: list[str], **popen) -> subprocess.Popen:
        """Started as `nulavio run --confined` starts it: the hold, bubblewrap with its copy, the hand-over."""
        hold = storage.hold_for_start(self.path, protected=False)
        try:
            child = confine.start(command, hold, **popen)
            self.addCleanup(end_sandbox, child)
            hold.hand_over()
        finally:
            hold.release()
        return child

    def protect(self, how: str) -> subprocess.Popen:
        """A protection of the profile (storage.encrypt_existing, in a process of its own), stopped as `how` says
        (tests/lib/vault_interrupt.py). Killed after the test if it still runs."""
        script = self.session.tmp / f"protect-{how}.py"
        script.write_text(INTERRUPTED_MIGRATION)
        launcher = Path(storage.__file__).resolve().parents[2]
        process = subprocess.Popen(  # nosemgrep: nulavio-py-secret-in-argv -- artificial password of a throwaway test vault
            [sys.executable, "-I", str(script), str(launcher), str(self.path), how, PASSWORD],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        def end() -> None:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=30)

        self.addCleanup(end)
        return process

    def free(self) -> bool:
        fd = storage._migration_lock(self.path, wait=False)
        if fd is None:
            return False
        storage._release(self.path, fd)
        return True

    def assert_refused(self, words: str, *, waited: bool) -> None:
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                result, took = self.run_confined(dry_run=dry_run)
                self.assertEqual(result.returncode, 1, result)
                self.assertIn(words, result.stderr)
                if waited:
                    self.assertGreaterEqual(took, 4, "refused before the wait for the lock")

    def assert_opened(self, client) -> int:
        """The profile opened confined, by the coordinated start: the hold is gone, the engine holds P (real PIDs),
        reads P as its profile with its files, holds no handle on the lock, which bubblewrap's process inside keeps
        without a name, and still sees nothing beside P."""
        self.assertFalse(os.path.lexists(self.lock))
        self.assertTrue(self.free())
        engine = self.prof.running_pid(strict=True)
        self.assertIn(engine, harness.descendants(self.session.process.pid))
        seen = client.chrome(
            "const f = Services.dirsvc.get('ProfD', Ci.nsIFile); const kept = f.clone(); kept.append('kept.txt');"
            "return [f.path, kept.exists()];"
        )
        self.assertEqual(seen, [str(self.path), True])
        self.assertEqual([f for f in open_files(engine) if "migrating.lock" in f], [])
        inner = open_files(parent_of(engine))
        self.assertIn(f"{self.lock} (deleted)", inner)
        self.assertEqual(os.listdir(f"/proc/{engine}/root{self.path.parent}"), [self.NAME])
        return engine

    def test_01_a_held_lock_refuses_the_start_then_the_profile_opens(self):
        self.session.prepare()
        self.assertFalse(os.path.lexists(self.lock), "the dry run left the lock's name")
        (self.path / "kept.txt").write_text("keep")
        before = harness.snapshot(self.path)
        files = {name: (self.path / name).read_bytes() for name in ("user.js", "prefs.js")}
        fd = storage._migration_lock(self.path, wait=False)  # as a protection or an undo holds it
        try:
            self.assert_refused(vault_cli.MESSAGES["migration-busy"], waited=True)
            self.assertEqual(harness.snapshot(self.path), before)
            self.assertEqual({name: (self.path / name).read_bytes() for name in files}, files)
            # The launcher adds no file of the engine's: neither is there, so no engine opened P.
            self.assertFalse(os.path.lexists(self.path / ".parentlock"))
            self.assertFalse(os.path.lexists(self.path / "lock"))
            self.assertIsNone(self.prof.running_pid(strict=True))
            self.assertTrue(harness.flock_by(os.getpid(), self.lock))
            self.assertEqual(os.stat(self.lock).st_ino, os.fstat(fd).st_ino)
        finally:
            storage._release(self.path, fd)
        self.assert_opened(self.session.start(spawn=self.coordinated))

    def test_02_a_staged_folder_refuses_the_start_then_the_profile_opens(self):
        self.session.prepare()
        (self.path / "kept.txt").write_text("keep")
        self.staging.mkdir(mode=0o700)
        (self.staging / "staged.txt").write_text("staged")
        before, staged = harness.snapshot(self.path), harness.snapshot(self.staging)
        fd = storage._migration_lock(self.path, wait=False)
        try:
            self.assert_refused(vault_cli.MESSAGES["migrating"], waited=True)
        finally:
            storage._release(self.path, fd)
        self.assertEqual((harness.snapshot(self.path), harness.snapshot(self.staging)), (before, staged))
        # No holder: a folder with no protection's records is no protection's (staging-refused), and is kept.
        self.assert_refused("so it was not recognized as this profile's files set aside", waited=False)
        self.assertEqual((harness.snapshot(self.path), harness.snapshot(self.staging)), (before, staged))
        self.assertFalse(os.path.lexists(self.path / ".parentlock"))
        shutil.rmtree(self.staging)
        self.assert_opened(self.session.start(spawn=self.coordinated))

    @unittest.skipUnless(sodium.available(), "needs libsodium (the protection's key file)")
    def test_03_an_interrupted_protection_is_settled_then_the_profile_opens(self):
        self.session.prepare()
        (self.path / "kept.txt").write_text("keep")
        process = self.protect("kill-after-rename")
        _out, err = process.communicate(timeout=120)
        stopped = subprocess.CompletedProcess(process.args, process.returncode, "", err)
        if "attributes-unsupported" in stopped.stderr:
            self.skipTest("the file system has no user extended attributes: a protection cannot run here")
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
        self.assertFalse(os.path.lexists(self.path))
        root = storage.Container(self.path).root
        staged, kept = harness.snapshot(self.staging), harness.snapshot(root)
        fd = storage._migration_lock(self.path, wait=False)
        try:
            self.assert_refused(vault_cli.MESSAGES["migrating"], waited=True)
        finally:
            storage._release(self.path, fd)
        self.assertFalse(os.path.lexists(self.path), "the profile's folder was made again")
        self.assertEqual((harness.snapshot(self.staging), harness.snapshot(root)), (staged, kept))
        settled = self.session.nulavio("run", "--confined", "--dry-run", "--allow-weakened", "--profile", self.NAME)
        self.assertIn(profiles.RECOVERED["undone"].format(name=self.NAME), settled.stderr)
        self.assertEqual((self.path / "kept.txt").read_text(), "keep")
        self.assertFalse(os.path.lexists(self.staging))
        self.assertFalse(os.path.lexists(self.lock))
        self.assert_opened(self.session.start(spawn=self.coordinated))

    def test_04_a_protection_and_an_undo_wait_for_a_confined_engine_then_refuse_it(self):
        """Confined engine first. The engine is stopped on its way to P's lock: this process holds a read lease on
        P/.parentlock (F_SETLEASE), so the engine's open of it for writing (nsProfileLock::LockWithFcntl) waits in the
        kernel, where /proc/locks names it as the lease's breaker, and it is sent SIGSTOP (as test_vault_profiles'
        engine_in_init). Meanwhile the host's lock is the launcher's (here, this process's): an undo refuses as for a
        running protection, and a protection waits for it. Once the engine holds P's lock, the hold is let go, and
        both refuse an engine on P."""
        state: dict = {}
        lease: list[int] = []

        def give_up() -> None:
            if lease:
                os.close(lease.pop())

        self.addCleanup(give_up)
        self.addCleanup(signal.signal, signal.SIGIO, signal.signal(signal.SIGIO, signal.SIG_IGN))
        handing = threading.Thread(target=lambda: state["hold"].hand_over(), daemon=True)
        connected: list = []

        def spawn(argv, **popen) -> subprocess.Popen:
            # After prepare(): its dry run takes the lock and opens .parentlock for writing (engine_lock), which would
            # break the lease.
            (self.path / "kept.txt").write_text("keep")
            parentlock = self.path / ".parentlock"
            parentlock.touch(mode=0o600)
            lease.append(os.open(parentlock, os.O_RDONLY | os.O_CLOEXEC))
            fcntl.fcntl(lease[0], fcntl.F_SETLEASE, fcntl.F_RDLCK)
            state["leased"] = os.fstat(lease[0]).st_ino
            state["before"] = harness.snapshot(self.path)
            hold = state["hold"] = storage.hold_for_start(self.path, protected=False)
            self.addCleanup(hold.release)
            child = confine.start(argv, hold, **popen)
            self.addCleanup(end_sandbox, child)
            handing.start()
            return child

        def start() -> None:
            try:
                connected.append(self.session.start(spawn=spawn))
            except Exception as exc:  # reported by the assertion below
                connected.append(exc)

        starting = threading.Thread(target=start, daemon=True)
        starting.start()
        spawned = harness.wait_until(lambda: getattr(state.get("hold"), "child", None) is not None or connected, timeout=120)
        self.assertTrue(spawned)
        self.assertIn("hold", state, connected)
        hold, leased, before = state["hold"], state["leased"], state["before"]
        child = hold.child
        self.assertIsNotNone(child, connected)

        def breaker() -> int | None:
            if child.poll() is not None:
                return -1
            rows = harness.lock_rows()
            held = {r.row for r in rows if r.kind == "LEASE" and not r.waiting and r.pid == os.getpid() and r.inode == leased}
            return next((r.pid for r in rows if r.kind == "LEASE" and r.waiting and r.row in held), None)

        def ours(pid: int) -> bool:
            return pid in harness.descendants(child.pid)

        pid = harness.wait_until(breaker, timeout=90, interval=0.05)
        under = {}  # what the sandbox runs, for a failure's message
        for each in harness.descendants(child.pid):
            with contextlib.suppress(OSError):
                under[each] = Path(f"/proc/{each}/cmdline").read_bytes()[:120]
        self.assertTrue(pid and pid > 0, f"the engine never opened P/.parentlock (exit status {child.poll()}): {under}")
        self.assertTrue(ours(pid), f"breaker {pid} is not in the sandbox: {under}")
        self.assertEqual(harness.signal_checked([pid], signal.SIGSTOP, ours), [pid])
        self.assertTrue(harness.wait_until(lambda: (harness.proc_stat(pid) or ("gone",))[0] == "T", timeout=10, interval=0.05))
        protection = None
        try:
            self.assertTrue(harness.flock_by(os.getpid(), self.lock), "the hold is not the launcher's")
            self.assertTrue(handing.is_alive())
            self.assertIsNone(self.prof.running_pid(strict=True))
            self.staging.mkdir(mode=0o700)
            try:
                undo = mock.patch.object(storage, "_undo", side_effect=AssertionError("undone under the engine"))
                with undo, self.assertRaises(storage.MigrationRunning):
                    storage.recover_interrupted(self.path)
            finally:
                self.staging.rmdir()
            # Reported on its own: without libsodium the undo is still checked, and this part is a skipped subtest.
            with self.subTest("a protection waits for the start"):
                if not sodium.available():
                    self.skipTest("needs libsodium (the protection's key file)")
                protection = self.protect("none")  # the whole protection, stopped nowhere
                waits = harness.wait_until(
                    lambda: harness.flock_by(protection.pid, self.lock, waiting=True) or protection.poll() is not None,
                    timeout=60,
                    interval=0.05,
                )
                self.assertTrue(waits)
                self.assertIsNone(protection.poll(), "the protection ended while the start held the lock")
                self.assertEqual(harness.snapshot(self.path), before)
                self.assertFalse(os.path.lexists(self.staging))
                self.assertFalse(os.path.lexists(storage.Container(self.path).root))
        finally:
            give_up()
            harness.signal_checked([pid], signal.SIGCONT, ours)
        handing.join(90)
        self.assertFalse(handing.is_alive(), "the hold was not handed over")
        self.assertTrue(hold._handed, "the hold was let go without our engine holding P")
        self.assertEqual(self.prof.running_pid(strict=True), pid)
        if protection is not None:
            with self.subTest("a protection waits for the start"):
                _out, err = protection.communicate(timeout=120)
                self.assertEqual(protection.returncode, 1, err)
                self.assertIn(f"ProfileInUse: profile '{self.NAME}' is open (pid {pid})", err)
        # Only now: the protection that waited wakes on the file the hold removed, makes the name again to lock it
        # (storage._migration_lock), sees the engine and removes it as it refuses.
        self.assertFalse(os.path.lexists(self.lock))
        self.staging.mkdir(mode=0o700)
        try:
            with self.assertRaises(storage.EngineOnProfile) as refused:
                storage.recover_interrupted(self.path)
        finally:
            self.staging.rmdir()
        self.assertEqual(refused.exception.code, "in-use")
        self.assertEqual(os.lstat(self.path).st_ino, before[0])
        self.assertFalse(os.path.lexists(storage.Container(self.path).root))
        starting.join(120)
        self.assertFalse(starting.is_alive())
        self.assertNotIsInstance(connected[0], Exception)
        self.assertEqual(self.assert_opened(connected[0]), pid)

    @unittest.skipUnless(
        os.environ.get("NULAVIO_TEST_HEADFUL") == "1" and os.environ.get("WAYLAND_DISPLAY"), "needs a Wayland session (headful)"
    )
    def test_05_the_real_command_hands_over_and_stays_the_browsers_parent(self):
        """The whole command: the launcher stays itself (Python) and bubblewrap's parent, gives bubblewrap a copy of the
        lock (`--sync-fd`), and lets the lock go once the engine holds the profile. On main the launcher replaced
        itself with bubblewrap (exec) and took no lock, so the browser was its descendant and the lock free there too:
        the checks of the launcher's own process and of `--sync-fd` are the ones that fail there."""
        self.session.env["WAYLAND_DISPLAY"] = os.environ["WAYLAND_DISPLAY"]
        self.session.env.pop("MOZ_HEADLESS", None)
        self.session.prepare()
        launcher = subprocess.Popen(
            [str(ROOT / "bin" / "nulavio"), "run", "--confined", "--allow-weakened", "--profile", self.NAME],
            env=self.session.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.addCleanup(end_sandbox, launcher)

        def started() -> bool:
            with contextlib.suppress(OSError):
                return self.prof.running_pid(strict=True) in harness.descendants(launcher.pid)
            return False

        self.assertTrue(harness.wait_until(started, timeout=90, interval=0.1))
        self.assertIsNone(launcher.poll(), "the launcher did not stay the browser's parent")
        exe = os.path.basename(os.readlink(f"/proc/{launcher.pid}/exe"))
        self.assertTrue(exe.startswith("python"), f"the launcher's process is {exe}, not the launcher")
        sandboxes = []
        for pid in harness.descendants(launcher.pid):
            with contextlib.suppress(OSError):
                if parent_of(pid) == launcher.pid and b"--sync-fd" in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0"):
                    sandboxes.append(pid)
        self.assertEqual(len(sandboxes), 1, "the launcher's bubblewrap was not given a copy of the lock")
        self.assertIn(self.prof.running_pid(strict=True), harness.descendants(sandboxes[0]))
        self.assertTrue(harness.wait_until(lambda: not os.path.lexists(self.lock), timeout=30, interval=0.05))
        self.assertTrue(self.free())
        engine = self.prof.running_pid(strict=True)
        harness.signal_checked([engine], signal.SIGTERM, lambda pid: pid in harness.descendants(launcher.pid))
        # The launcher ends with the browser, with bubblewrap's status, which this test has not seen yet on a run: only
        # that it ends is asserted.
        launcher.wait(timeout=60)

    @unittest.skipUnless(
        os.environ.get("NULAVIO_TEST_HEADFUL") == "1" and os.environ.get("WAYLAND_DISPLAY"), "needs a Wayland session (headful)"
    )
    def test_06_a_ctrl_c_while_it_starts_waits_for_the_hand_over_then_leaves_the_browser(self):
        """A Ctrl+C (SIGINT to the launcher's process group, as a terminal sends it) once bubblewrap runs and before the
        engine holds P: the launcher waits for the hand-over, lets the lock go with its name, and returns 130; the
        browser goes on. Before, it returned at once and left the lock, and its name, with bubblewrap until the
        browser closed (R97).

        The engine is held before it takes P's lock, as in test_04: this process holds a read lease on P/.parentlock
        from before the launcher starts, so the engine's open of it for writing waits in the kernel (the launcher's own
        open of it, non-blocking, only fails and starts the lease's break, which the kernel ends after
        /proc/sys/fs/lease-break-time), and the engine is sent SIGSTOP there. The Ctrl+C is sent then, and the engine
        let go only once the launcher has taken it and is still waiting."""
        self.session.env["WAYLAND_DISPLAY"] = os.environ["WAYLAND_DISPLAY"]
        self.session.env.pop("MOZ_HEADLESS", None)
        self.session.prepare()
        self.addCleanup(signal.signal, signal.SIGIO, signal.signal(signal.SIGIO, signal.SIG_IGN))
        parentlock = self.path / ".parentlock"
        parentlock.touch(mode=0o600)
        lease = [os.open(parentlock, os.O_RDONLY | os.O_CLOEXEC)]

        def give_up() -> None:
            if lease:
                os.close(lease.pop())

        self.addCleanup(give_up)
        fcntl.fcntl(lease[0], fcntl.F_SETLEASE, fcntl.F_RDLCK)
        leased = os.fstat(lease[0]).st_ino
        launcher = subprocess.Popen(
            [str(ROOT / "bin" / "nulavio"), "run", "--confined", "--allow-weakened", "--profile", self.NAME],
            env=self.session.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.addCleanup(end_sandbox, launcher)
        found: list[int] = []

        def bubblewrap() -> bool:
            # The start's bubblewrap, not the namespace probe's: only the start's is given the lock (--sync-fd).
            for pid in harness.descendants(launcher.pid):
                with contextlib.suppress(OSError):
                    if b"--sync-fd" in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0"):
                        found.append(pid)
                        return True
            return launcher.poll() is not None

        self.assertTrue(harness.wait_until(bubblewrap, timeout=60, interval=0.01))
        self.assertTrue(found, f"the launcher ended before it started bubblewrap (status {launcher.poll()})")
        outer = found[0]
        # Named by its start time while the launcher, its parent, still runs: once the launcher has ended, bubblewrap
        # is no child of this test, and its PID could go to another process after it exits.
        born = started_at(outer)
        self.assertEqual(parent_of(outer), launcher.pid)

        def end_browser() -> None:
            seen = tree(outer)
            if seen.get(outer) != born:
                return  # bubblewrap has exited, and its PID may be another process's now
            kill_tree(seen)
            harness.wait_until(lambda: all(started_at(pid) != when for pid, when in seen.items()), timeout=30)

        self.addCleanup(end_browser)

        def breaker() -> int | None:
            if launcher.poll() is not None:
                return -1
            rows = harness.lock_rows()
            held = {r.row for r in rows if r.kind == "LEASE" and not r.waiting and r.pid == os.getpid() and r.inode == leased}
            return next((r.pid for r in rows if r.kind == "LEASE" and r.waiting and r.row in held), None)

        def ours(pid: int) -> bool:
            return started_at(outer) == born and pid in harness.descendants(outer)

        def interrupt_pending() -> bool:
            status = Path(f"/proc/{launcher.pid}/status").read_text()
            masks = (int(line.split()[1], 16) for line in status.splitlines() if line.startswith(("SigPnd:", "ShdPnd:")))
            return any(mask & (1 << (signal.SIGINT - 1)) for mask in masks)

        pid = harness.wait_until(breaker, timeout=60, interval=0.05)
        self.assertTrue(pid and pid > 0, f"the engine never opened P/.parentlock (launcher status {launcher.poll()})")
        self.assertTrue(ours(pid), f"breaker {pid} is not in the sandbox")
        self.assertEqual(harness.signal_checked([pid], signal.SIGSTOP, ours), [pid])
        try:
            self.assertTrue(
                harness.wait_until(lambda: (harness.proc_stat(pid) or ("gone",))[0] == "T", timeout=10, interval=0.05)
            )
            self.assertIsNone(self.prof.running_pid(strict=True))
            self.assertTrue(harness.flock_by(launcher.pid, self.lock), "the launcher does not hold the lock")
            os.killpg(launcher.pid, signal.SIGINT)
            self.assertTrue(harness.wait_until(lambda: not interrupt_pending(), timeout=10, interval=0.01))
            with self.assertRaises(subprocess.TimeoutExpired, msg="the launcher did not wait for the hand-over"):
                launcher.wait(timeout=2)
            self.assertTrue(harness.flock_by(launcher.pid, self.lock), "the lock was let go before the hand-over")
        finally:
            give_up()
            harness.signal_checked([pid], signal.SIGCONT, ours)
        self.assertEqual(launcher.wait(timeout=90), 130)
        self.assertFalse(os.path.lexists(self.lock), "the lock was left with bubblewrap")
        self.assertTrue(self.free())
        engine = self.prof.running_pid(strict=True)
        self.assertEqual(engine, pid)
        self.assertIn(engine, harness.descendants(outer), "the browser did not go on")


if __name__ == "__main__":
    unittest.main()
