"""Encrypted profiles with the real engine (S5, ADR 0006). Needs gocryptfs and FUSE.

Track A: a launcher profile is created encrypted, unlocked, used by the engine
(a unique address is visited), locked again; then nothing readable is left on
disk, and an engine started directly on the locked profile writes nothing.
Track B (Nulavio build): a profile of the browser's own group is encrypted; the
profile selector shows it locked, switching refuses, and a typed address that
routing would send there stops with an explanation instead of starting it.
Artificial passwords only.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from typing import NamedTuple
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import harness
from marionette import Marionette, MarionetteError
from staged_mount import StagedMount
from vault_interrupt import INTERRUPTED_MIGRATION

from nulavio_launcher import profile
from nulavio_launcher.vault import sodium, storage
from nulavio_launcher.vault.core import Vault

ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "artificial password 7"
READY = sodium.available() and storage.tools_available()


def contains(directory: Path, needle: bytes) -> bool:
    return any(needle in p.read_bytes() for p in directory.rglob("*") if p.is_file())


class LockRow(NamedTuple):
    """One lock in /proc/locks. A lease's breaker (a process whose open waits for the lease to be given up) is listed
    under the lease's row number, marked waiting, with no inode."""

    row: str
    waiting: bool
    kind: str  # FLOCK, POSIX, OFDLCK, LEASE...
    state: str  # ADVISORY for a lock; ACTIVE, BREAKING or BREAKER for a lease
    pid: int
    inode: int | None


def lock_rows() -> list[LockRow]:
    """The kernel's locks, read once. Matched by inode and PID, never by device: on Btrfs the device shown there is the
    file system's, not the st_dev of a file in a subvolume."""
    rows = []
    for line in Path("/proc/locks").read_text().splitlines():
        fields = line.split()
        waiting = fields[1] == "->"
        kind, state, _type, pid, where = fields[2 if waiting else 1 :][:5]
        place = where.split(":")
        rows.append(LockRow(fields[0], waiting, kind, state, int(pid), int(place[2]) if len(place) == 3 else None))
    return rows


def flock_by(pid: int, path: Path, *, waiting: bool = False) -> bool:
    """Whether `pid` holds (or, `waiting`, waits for) a flock on the file now named `path`."""
    try:
        inode = os.stat(path, follow_symlinks=False).st_ino
    except FileNotFoundError:
        return False
    return any(r.kind == "FLOCK" and r.waiting == waiting and r.pid == pid and r.inode == inode for r in lock_rows())


def listing(folder: Path) -> tuple[int, list[str]]:
    return os.lstat(folder).st_ino, sorted(p.name for p in folder.iterdir())


def force_cleanup(tmp: Path) -> None:
    for mountpoint in sorted(storage.mounted_paths()):
        if mountpoint.startswith(str(tmp)):
            subprocess.run(["fusermount3", "-u", "-z", mountpoint], check=False, capture_output=True)
    for dirpath, _dirs, _files in os.walk(tmp):
        os.chmod(dirpath, 0o700)
    shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipUnless(READY and harness.engine_available(), "needs gocryptfs, FUSE, libsodium and a Gecko engine")
class EncryptedLauncherProfileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nv-vault-itest-"))
        self.addCleanup(force_cleanup, self.tmp)
        self.env = {**os.environ, "NULAVIO_HOME": str(self.tmp / "home")}
        self.profile_dir = self.tmp / "home" / "data" / "profiles" / "work"
        self.box = storage.Container(self.profile_dir)

    def nulavio(self, *args, stdin: str = "") -> subprocess.CompletedProcess:
        # As bytes, not text=True, so a carriage return in the engine's path from the dry run comes back whole (#1006).
        return harness.run_captured([str(ROOT / "bin" / "nulavio"), *args], env=self.env, input=stdin, timeout=300)

    def test_profile_data_is_unreadable_when_locked(self):
        created = self.nulavio("vault", "create", "work", "--password-stdin", stdin=f"{PASSWORD}\n{PASSWORD}\n")
        self.assertEqual(created.returncode, 0, created.stderr)
        self.assertEqual(self.nulavio("vault", "unlock", "work", "--password-stdin", stdin=PASSWORD + "\n").returncode, 0)
        command = harness.engine_command(self.nulavio("run", "--dry-run", "--profile", "work").stdout)
        prefs = dict(harness.TEST_PREFS)
        with open(self.profile_dir / "user.js", "a", encoding="utf-8") as handle:
            handle.write("".join(f"user_pref({k!r}, {harness.Session._js(v)});\n".replace("'", '"') for k, v in prefs.items()))
        token = f"vault-{uuid.uuid4().hex[:12]}"
        with harness.FixtureServer() as fx:
            engine = subprocess.Popen(
                [*command, "--marionette", "--headless", "--new-instance"],
                env={**self.env, "MOZ_HEADLESS": "1"},
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            port_file = self.profile_dir / "MarionetteActivePort"
            self.assertTrue(harness.wait_until(lambda: port_file.exists() and port_file.read_text().strip(), timeout=90))
            client = Marionette(int(port_file.read_text().strip())).connect()
            client.new_session()
            client.navigate(fx.url(f"/page/{token}"))
            self.assertEqual(client.execute("return document.title;"), token)
            client.quit()
            engine.wait(60)
        self.assertTrue(contains(self.profile_dir, token.encode()))  # history is in the profile while unlocked
        locked = self.nulavio("vault", "lock", "work")
        self.assertEqual(locked.returncode, 0, locked.stderr)
        self.assertEqual(list(self.profile_dir.iterdir()), [])
        self.assertFalse(contains(self.box.root, token.encode()), "the visited address is readable on disk")

        # An engine started directly on the locked profile cannot write plaintext there.
        direct = subprocess.Popen(
            [command[0], "--profile", str(self.profile_dir), "--headless", "--no-remote", "about:blank"],
            env={**self.env, "MOZ_HEADLESS": "1"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            direct.wait(20)
        except subprocess.TimeoutExpired:
            direct.kill()
            direct.wait()
        self.assertEqual(list(self.profile_dir.iterdir()), [])
        self.assertFalse(self.box.mounted())

    def test_a_link_where_a_protection_sets_files_aside_is_named_and_moving_it_away_opens_the_profile(self):
        """#1069: a plain profile with a link that leads nowhere at `P.plaintext-migrating` (left by a restore or a sync
        tool) is refused since #1032, and `nulavio run` and `nulavio vault status` said only that the encrypted storage
        could not be opened or checked. They say, in one line, which entry was not recognized as a protection's files and
        that it is moved away when no protection was interrupted; once it is moved, the profile runs."""
        with mock.patch.dict(os.environ, {"NULAVIO_HOME": self.env["NULAVIO_HOME"]}):
            profile.create("work")  # plain, as `nulavio setup` makes it, without its plan and add-ons
        (self.profile_dir / "kept.txt").write_text("the profile's own file")
        staging = self.profile_dir.with_name("work.plaintext-migrating")
        staging.symlink_to(self.tmp / "gone")
        quoted = profile.shell_quoted(staging)  # as bash reads it back
        for args in (("run", "--dry-run", "--profile", "work"), ("vault", "status", "work")):
            with self.subTest(args[0]):
                done = self.nulavio(*args)
                self.assertEqual(done.returncode, 1, done.stdout)
                lines = done.stderr.splitlines()
                self.assertEqual(len(lines), 1, lines)
                # The words of #1131 (round 2, round 3): nothing was deleted, and the entry is moved away only when no
                # protection of this profile was interrupted; otherwise, or when the person does not know, nothing is.
                self.assertTrue(lines[0].startswith(f"nulavio: nothing was deleted: {quoted} is a link, "), lines)
                self.assertIn(f"If no protection of this profile was interrupted, move {quoted} away, keep it", lines[0])
                self.assertIn("If one was, or you do not know, move nothing", lines[0])
                self.assertTrue(staging.is_symlink())
                self.assertEqual((self.profile_dir / "kept.txt").read_text(), "the profile's own file")
        listed = self.nulavio("vault", "status")
        self.assertEqual(listed.returncode, 1, listed.stderr)
        self.assertIn(f"{quoted} is a link, ", listed.stdout)
        staging.unlink()
        done = self.nulavio("run", "--dry-run", "--profile", "work")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((self.profile_dir / "kept.txt").read_text(), "the profile's own file")


SHELL = "resource://builtin-addons/nulavio-shell/modules"
PRELUDE = (
    f'const R = ChromeUtils.importESModule("{SHELL}/NulavioRouting.sys.mjs").NulavioRouting;'
    f'const P = ChromeUtils.importESModule("{SHELL}/NulavioProfiles.sys.mjs").NulavioProfiles;'
    'const SPS = ChromeUtils.importESModule("resource:///modules/profiles/SelectableProfileService.sys.mjs")'
    ".SelectableProfileService;"
)
TYPE_JS = """
const [text] = arguments;
gURLBar.focus();
gURLBar.select();
const tip = Cc["@mozilla.org/text-input-processor;1"].createInstance(Ci.nsITextInputProcessor);
if (!tip.beginInputTransactionForTests(window)) {
  throw new Error("could not start an input transaction");
}
for (const ch of text) {
  const event = ch === "\\n"
    ? new KeyboardEvent("", {key: "Enter", code: "Enter", keyCode: 13})
    : new KeyboardEvent("", {key: ch});
  tip.keydown(event);
  tip.keyup(event);
}
"""


@unittest.skipUnless(READY and harness.nulavio_engine(), "needs gocryptfs, FUSE, libsodium and the Nulavio build")
class LockedGroupProfileTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = harness.FixtureServer().__enter__()
        cls.session = harness.GeckoProfileSession(name="Pessoal")
        cls.m = cls.session.start()
        cls.vault_id = cls.call("return P.create({templateId: 'banking', name: 'Cofre'});")["ok"]
        cls.path = Path(cls.call("return (await SPS.getProfile(args[0])).path;", cls.vault_id)["ok"])
        box = storage.Container(cls.path)
        box.root.mkdir(mode=0o700)
        vault = Vault.create(box.vault_path)
        vault.add_password(PASSWORD, {"ops": 1, "mem": 8 * 1024 * 1024})
        storage.encrypt_existing(cls.path, vault)  # saves the key file itself (#411)
        vault.lock()
        cls.box = box

    @classmethod
    def tearDownClass(cls):
        try:
            # The engines first, those on a volume too, then each volume, then the folder (harness, #1038).
            cls.session.cleanup()
        finally:
            cls.server.__exit__(None, None, None)

    @classmethod
    def call(cls, body: str, *args):
        script = (
            "const done = arguments[arguments.length - 1]; const args = Array.from(arguments).slice(0, -1);"
            f"(async () => {{ {PRELUDE} {body} }})()"
            ".then(v => done({ok: v ?? null}), e => done({error: e?.code ?? String(e)}));"
        )
        cls.m.set_context("chrome")
        try:
            result = cls.m.execute_async(script, list(args))
        finally:
            cls.m.set_context("content")
        return result

    def engines(self, path: Path) -> list[int]:
        """Engine instances on a profile folder: the session's processes that name it and are the engine under test."""
        engine = str(self.session.engine.path)
        found = []
        for pid in self.session.processes_for(path):
            try:
                command = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[0].decode()
            except OSError:
                continue  # it exited since it was listed
            if command == engine:
                found.append(pid)
        return found

    def staged_mount(self, name: str, tag: str) -> tuple[int, StagedMount]:
        """A new plain profile `name` with a file system mounted inside its staged folder, as test_vault_ui's test_16e
        sets it up (tests/lib/staged_mount.py): a protection stopped after its rename, another container's volume
        mounted at a folder inside the staged one. Cleaned up after the test: no engine left on P, nothing mounted."""
        profile_id = self.call("return P.create({templateId: 'banking', name: args[0]});", name)["ok"]
        path = Path(self.call("return (await SPS.getProfile(args[0])).path;", profile_id)["ok"])
        staged = StagedMount(self, path, tmp=self.session.tmp, password=PASSWORD, engines=lambda: self.engines(path), tag=tag)
        staged.interrupt()
        staged.mount()
        return profile_id, staged

    def settle_staged(self, profile_id: int, staged: StagedMount) -> None:
        """Once the mount alone is gone, the next read of the profile (the Vault helper's `status`, as the Shell asks it)
        settles the protection (undone), and the profile, plain again with its files, is removed for the tests after
        this one."""
        staged.release()
        read = self.call(
            "const { helper } = ChromeUtils.importESModule(args[0] + '/NulavioVault.sys.mjs');"
            "return (await helper({op: 'status', path: args[1]})).encrypted;",
            SHELL,
            str(staged.path),
        )
        self.assertEqual(read, {"ok": False})
        self.assertFalse(staged.staging.exists())
        names = sorted(p.name for p in staged.path.iterdir())
        self.assertTrue(set(staged.files) <= set(names), names)
        self.assertEqual(self.call("await P.remove(args[0]); return true;", profile_id), {"ok": True})

    def unlock_tabs(self) -> list[str]:
        return [
            u
            for u in self.m.chrome("return gBrowser.browsers.map(b => b.currentURI.spec);")
            if "/vault/unlock.html" in u and f"p={self.vault_id}" in u
        ]

    def test_engine_profile_menus_ask_to_unlock_instead_of_starting_it(self):
        """The engine's own Profiles lists (app menu, menu bar) and "Move tab to profile" start a profile through
        SelectableProfileService.launchInstance. For a locked protected profile they open the unlock page here and
        start no engine on its folder, also when that folder is writable (as a profile mounted by an earlier version
        leaves it after a crash)."""
        url = self.server.url("/page/moved-to-the-vault")
        os.chmod(self.path, 0o700)
        try:
            self.m.chrome("gProfiles.launchProfile({target: {getAttribute: () => String(arguments[0])}});", [self.vault_id])
            self.assertTrue(harness.wait_until(lambda: len(self.unlock_tabs()) == 1, timeout=20), self.unlock_tabs())
            self.m.chrome(
                "gProfiles.openTabsInProfile({target: {getAttribute: () => String(arguments[0])}},"
                " [{linkedBrowser: {currentURI: {spec: arguments[1]}}}]);",
                [self.vault_id, url],
            )
            self.assertTrue(harness.wait_until(lambda: len(self.unlock_tabs()) == 2, timeout=20), self.unlock_tabs())
            # The page's address names the profile and the id of the held link; the link is read from the routing module.
            held = [u.split("h=", 1)[1] for u in self.unlock_tabs() if "h=" in u]
            links = [self.call("return R.held(args[0], 'vault/unlock.html').u;", h).get("ok") or "" for h in held]
            self.assertTrue(any("moved-to-the-vault" in link for link in links), (self.unlock_tabs(), links))
            time.sleep(2)  # an engine started anyway would have its process and first files by now
            self.assertEqual(self.session.processes_for(self.path), [])
            self.assertEqual(list(self.path.iterdir()), [])
            self.assertEqual(self.server.requests_to("/page/moved-to-the-vault"), [])
        finally:
            for pid in self.session.processes_for(self.path):
                os.kill(pid, 9)
            harness.wait_until(lambda: not self.session.processes_for(self.path), timeout=10)
            for item in list(self.path.iterdir()):
                shutil.rmtree(item) if item.is_dir() and not item.is_symlink() else item.unlink()
            os.chmod(self.path, 0o500)
            self.m.chrome(
                "for (const tab of [...gBrowser.tabs]) {"
                " if (tab.linkedBrowser.currentURI.spec.includes('/vault/unlock.html')) { gBrowser.removeTab(tab); } }"
            )

    def test_direct_start_observes_the_migration_lock(self):
        """A direct --profile launch goes through patch 0018 even without the chooser or launcher (#1037)."""
        folder = self.session.tmp / "direct"
        folder.mkdir(mode=0o700)
        staging = folder.with_name("direct.plaintext-migrating")
        marker = folder / "kept.txt"
        marker.write_text("keep")
        image = self.session.tmp / "direct.png"

        def launch():
            # --screenshot makes a successful direct start exit by itself.
            return self.session._run("--no-remote", "--profile", str(folder), "--screenshot", str(image), "about:blank")

        def refused(reason):
            done = launch()
            self.assertNotEqual(done.returncode, 0, done.stderr)
            self.assertIn(reason, done.stderr)
            self.assertFalse(image.exists())

        # A development package can still have the older engine. The from-tree build must carry patch 0018.
        if harness.built_from_this_tree():
            active = "Nulavio: profile protection or recovery is in progress"
            fd = storage._migration_lock(folder, wait=False)
            self.assertIsNotNone(fd)
            try:
                refused(active)
                self.assertEqual(list(folder.iterdir()), [marker])
                folder.rename(staging)
                refused(active)
                self.assertFalse(folder.exists())
            finally:
                storage._release(folder, fd)
            refused("Nulavio: profile has an unsettled or unreadable protection state")
            self.assertFalse(folder.exists())
            self.assertEqual(list(staging.iterdir()), [staging / marker.name])
            self.assertEqual((staging / marker.name).read_text(), "keep")
            staging.rename(folder)

        done = launch()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertGreater(image.stat().st_size, 0)
        self.assertEqual(marker.read_text(), "keep")

    def start_engine(self, folder: Path) -> subprocess.Popen:
        """An engine started directly on the plain folder `folder` (--profile, as test_direct_start's) and kept running,
        with Marionette on so that a test can see it opened the folder. Its process group, which this test started, is
        killed after the test, the engine stopped or not."""
        self.session.enable_marionette(folder)
        process = self.session.track(
            subprocess.Popen(
                [str(self.session.engine.path), "--no-remote", "--profile", str(folder), "about:blank"],
                env=self.session.env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                umask=0o077,  # not preexec_fn: this process runs the fixture server's thread
                start_new_session=True,
            )
        )

        def end() -> None:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=30)

        self.addCleanup(end)
        return process

    def engine_in_init(self, name: str):
        """An engine started on a new plain folder P and stopped inside nsToolkitProfileLock::Init: it holds
        P.migrating.lock (patch 0018) and has not taken its profile lock yet. Not timed: this process holds a read lease
        on P/.parentlock (F_SETLEASE), so the engine's open of that file for writing, the first step of its profile lock
        (nsProfileLock::LockWithFcntl), waits in the kernel until the lease is given up. /proc/locks names the engine as
        the lease's breaker, and it is sent SIGSTOP there, long before the kernel's lease-break-time would let it go on.
        Returns P, the engine's process and PID, and `go_on`, which checks that the engine still holds the migration
        lock, gives the lease up and sends SIGCONT."""
        folder = self.session.tmp / name
        folder.mkdir(mode=0o700)
        (folder / "kept.txt").write_text("keep")
        parentlock = folder / ".parentlock"
        parentlock.touch(mode=0o600)
        migration_lock = folder.with_name(name + ".migrating.lock")
        # The kernel tells a lease's holder that an open waits for it with SIGIO, which would end this process.
        self.addCleanup(signal.signal, signal.SIGIO, signal.signal(signal.SIGIO, signal.SIG_IGN))
        lease = [os.open(parentlock, os.O_RDONLY | os.O_CLOEXEC)]

        def give_up() -> None:
            if lease:
                os.close(lease.pop())

        self.addCleanup(give_up)
        fcntl.fcntl(lease[0], fcntl.F_SETLEASE, fcntl.F_RDLCK)  # raises when it cannot be had: never a silent pass
        leased = os.fstat(lease[0]).st_ino
        process = self.start_engine(folder)

        def ours(pid: int) -> bool:
            return pid == process.pid or pid in harness.descendants(process.pid)

        def breaker() -> int | None:
            if process.poll() is not None:
                return -1
            rows = lock_rows()
            held = {r.row for r in rows if r.kind == "LEASE" and not r.waiting and r.pid == os.getpid() and r.inode == leased}
            return next((r.pid for r in rows if r.kind == "LEASE" and r.waiting and r.row in held), None)

        pid = harness.wait_until(breaker, timeout=90, interval=0.05)
        self.assertTrue(pid and pid > 0, f"the engine never opened P/.parentlock (exit status {process.poll()})")
        self.assertTrue(ours(pid), pid)
        self.assertEqual(harness.signal_checked([pid], signal.SIGSTOP, ours), [pid])
        self.assertTrue(harness.wait_until(lambda: (harness.proc_stat(pid) or ("gone",))[0] == "T", timeout=10, interval=0.05))
        # Inside Init: the migration lock is the engine's, its profile lock (.parentlock, the lock link) not yet.
        self.assertTrue(flock_by(pid, migration_lock), "the engine is at its profile lock without holding P.migrating.lock")
        self.assertIsNone(profile.Profile(name=name, path=folder).running_pid(strict=True))

        def go_on() -> None:
            self.assertTrue(flock_by(pid, migration_lock), "the engine let P.migrating.lock go while it was stopped")
            give_up()
            self.assertEqual(harness.signal_checked([pid], signal.SIGCONT, ours), [pid])

        return folder, process, pid, go_on

    def test_engine_first_a_protection_waits_for_an_engine_taking_its_profile_lock(self):
        """Engine first (#1037), the order test_direct_start's does not take: an engine on P inside
        nsToolkitProfileLock::Init holds P.migrating.lock until it holds its profile lock (patch 0018). A protection
        started then (storage.encrypt_existing, in a process of its own, as `nulavio vault encrypt` runs it) waits for
        that lock and moves nothing. Once the engine has its profile lock and lets the migration lock go, the protection
        reads P's engine under that lock and refuses (ProfileInUse), and the engine opens P as usual."""
        if not harness.built_from_this_tree():
            self.skipTest("needs an engine with patch 0018 (a build of this tree: NULAVIO_BUILT_FROM_TREE=1)")
        folder, process, pid, go_on = self.engine_in_init("engine-first-protect")
        staging = folder.with_name(folder.name + ".plaintext-migrating")
        migration_lock = folder.with_name(folder.name + ".migrating.lock")
        before = listing(folder)
        script = self.session.tmp / "protect-engine-first.py"
        script.write_text(INTERRUPTED_MIGRATION)  # "none": the whole protection, stopped nowhere
        launcher = Path(storage.__file__).resolve().parents[2]
        protection = subprocess.Popen(  # nosemgrep: nulavio-py-secret-in-argv -- artificial password of a throwaway test vault
            [sys.executable, "-I", str(script), str(launcher), str(folder), "none", PASSWORD],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        def end() -> None:
            if protection.poll() is None:
                protection.kill()
            protection.communicate(timeout=30)

        self.addCleanup(end)
        # It waits in the kernel for the engine's flock: /proc/locks lists it as that lock's waiter.
        waits = harness.wait_until(
            lambda: flock_by(protection.pid, migration_lock, waiting=True) or protection.poll() is not None,
            timeout=60,
            interval=0.05,
        )
        self.assertTrue(waits)
        self.assertIsNone(protection.poll(), "the protection ended while the engine held the migration lock")
        self.assertEqual(listing(folder), before)
        self.assertFalse(staging.exists())
        self.assertFalse(storage.Container(folder).root.exists())

        go_on()
        _out, err = protection.communicate(timeout=120)
        self.assertEqual(protection.returncode, 1, err)
        self.assertIn(f"ProfileInUse: profile '{folder.name}' is open (pid {pid})", err)
        self.assertFalse(staging.exists())
        self.assertFalse(storage.Container(folder).root.exists())
        self.assertEqual(os.lstat(folder).st_ino, before[0])
        self.assertEqual((folder / "kept.txt").read_text(), "keep")
        client = self.session.connect(folder, process)
        try:
            self.assertEqual(client.chrome("return Services.dirsvc.get('ProfD', Ci.nsIFile).path;"), str(folder))
            self.assertEqual(profile.Profile(name=folder.name, path=folder).running_pid(strict=True), pid)
        finally:
            client.quit()
        self.assertEqual(process.wait(timeout=60), 0)

    def test_engine_first_an_undo_refuses_while_an_engine_takes_its_profile_lock(self):
        """Engine first (#1037), an interrupted protection's undo (storage.recover_interrupted): while an engine on P is
        inside nsToolkitProfileLock::Init with P.migrating.lock held (patch 0018), the undo refuses as with a protection
        running ("migrating", MigrationRunning) and settles nothing; once the engine holds its profile lock, it refuses
        as "in-use" (EngineOnProfile). The staged folder is made by hand after the engine has looked for it, as
        test_profile_chooser's test_02i makes one beside its engine: with patch 0018 no protection can leave one while
        the engine holds that lock, and an engine that finds one does not start (test_direct_start)."""
        if not harness.built_from_this_tree():
            self.skipTest("needs an engine with patch 0018 (a build of this tree: NULAVIO_BUILT_FROM_TREE=1)")
        folder, _process, pid, go_on = self.engine_in_init("engine-first-undo")
        staging = folder.with_name(folder.name + ".plaintext-migrating")
        migration_lock = folder.with_name(folder.name + ".migrating.lock")
        staging.mkdir(mode=0o700)
        (staging / "staged.txt").write_text("staged")
        self.addCleanup(shutil.rmtree, staging, ignore_errors=True)
        before = listing(folder)
        staged = listing(staging)
        with mock.patch.object(storage, "_undo", side_effect=AssertionError("undone under the engine")):
            with self.assertRaises(storage.MigrationRunning):
                storage.recover_interrupted(folder)
            self.assertEqual(listing(folder), before)
            self.assertEqual(listing(staging), staged)
            self.assertEqual((staging / "staged.txt").read_bytes(), b"staged")
            self.assertFalse(storage.Container(folder).root.exists())
            go_on()
            started = harness.wait_until(
                lambda: profile.Profile(name=folder.name, path=folder).running_pid(strict=True) == pid, timeout=60, interval=0.05
            )
            self.assertTrue(started, "the engine did not take its profile lock")
            self.assertTrue(harness.wait_until(lambda: not flock_by(pid, migration_lock), timeout=30, interval=0.05))
            with self.assertRaises(storage.EngineOnProfile) as refused:
                storage.recover_interrupted(folder)
        self.assertEqual(refused.exception.code, "in-use")
        self.assertIn(f"(pid {pid})", str(refused.exception))
        self.assertEqual(os.lstat(folder).st_ino, before[0])
        self.assertEqual((folder / "kept.txt").read_text(), "keep")
        self.assertEqual(listing(staging), staged)
        self.assertEqual((staging / "staged.txt").read_bytes(), b"staged")
        self.assertFalse(storage.Container(folder).root.exists())

    def test_engine_first_a_protection_and_an_undo_refuse_an_engine_on_the_profile(self):
        """Engine first (#1037), once the engine has started on P and holds its profile lock: a protection
        (storage.encrypt_existing, which reads P's engine again under the migration lock, #1478) refuses
        (ProfileInUse), and so does an interrupted protection's undo (storage.recover_interrupted: "in-use",
        EngineOnProfile, with a staged folder made by hand as in the test above). P stays where it is, the engine on it.
        The launcher's reading of the engine's lock, not a patch's: so on any engine."""
        folder = self.session.tmp / "engine-first-running"
        folder.mkdir(mode=0o700)
        (folder / "kept.txt").write_text("keep")
        staging = folder.with_name(folder.name + ".plaintext-migrating")
        process = self.start_engine(folder)
        client = self.session.connect(folder, process)
        try:
            self.assertEqual(profile.Profile(name=folder.name, path=folder).running_pid(strict=True), process.pid)
            inode = os.lstat(folder).st_ino
            vault = Vault.create(storage.Container(folder).vault_path)
            vault.add_password(PASSWORD, {"ops": 1, "mem": 8 * 1024 * 1024})
            with self.assertRaises(profile.ProfileInUse) as in_use:
                storage.encrypt_existing(folder, vault)
            self.assertIn(f"is open (pid {process.pid})", str(in_use.exception))
            self.assertFalse(staging.exists())
            self.assertFalse(storage.Container(folder).root.exists())

            staging.mkdir(mode=0o700)
            (staging / "staged.txt").write_text("staged")
            self.addCleanup(shutil.rmtree, staging, ignore_errors=True)
            with (
                mock.patch.object(storage, "_undo", side_effect=AssertionError("undone under the engine")),
                self.assertRaises(storage.EngineOnProfile) as refused,
            ):
                storage.recover_interrupted(folder)
            self.assertEqual(refused.exception.code, "in-use")
            self.assertIn(f"(pid {process.pid})", str(refused.exception))
            self.assertEqual(os.lstat(folder).st_ino, inode)
            self.assertEqual((folder / "kept.txt").read_text(), "keep")
            self.assertEqual(sorted(p.name for p in staging.iterdir()), ["staged.txt"])
            self.assertEqual((staging / "staged.txt").read_bytes(), b"staged")
            self.assertFalse(storage.Container(folder).root.exists())
            self.assertEqual(client.chrome("return Services.dirsvc.get('ProfD', Ci.nsIFile).path;"), str(folder))
        finally:
            client.quit()
        self.assertEqual(process.wait(timeout=60), 0)

    def test_engine_profile_menus_still_start_a_profile_without_a_password(self):
        """The lock check in front of launchInstance lets every other profile start as the engine meant."""
        plain = self.call("return P.create({templateId: 'banking', name: 'Livre'});")["ok"]
        path = Path(self.call("return (await SPS.getProfile(args[0])).path;", plain)["ok"])
        try:
            self.m.chrome("gProfiles.launchProfile({target: {getAttribute: () => String(arguments[0])}});", [plain])
            self.assertTrue(harness.wait_until(lambda: self.session.processes_for(path), timeout=30))
            self.assertEqual(
                [u for u in self.m.chrome("return gBrowser.browsers.map(b => b.currentURI.spec);") if "/vault/unlock.html" in u],
                [],
            )
        finally:
            for pid in self.session.processes_for(path):
                os.kill(pid, 15)
            harness.wait_until(lambda: not self.session.processes_for(path), timeout=30)
            self.call("await P.remove(args[0]);", plain)

    def test_engine_profile_menus_name_a_staged_folder_with_a_file_system_mounted_inside_it(self):
        """#1493: the engine's own Profiles lists and "Move tab to profile" start a profile through
        SelectableProfileService.launchInstance, in front of which the Shell settles a staged folder first. With a file
        system mounted inside it, the helper refuses it ("staging-mounted-inside"), and the window says why in a bar
        (#1464) with the Shell's err_staging_mounted_inside, which names the staged folder: the words the profile panel
        and Settings show. Nothing starts, the moved tab's address is not requested, and the staged files, the mount and
        its file are kept."""
        profile_id, staged = self.staged_mount("Menus", "menus")
        bar = "gNotificationBox.getNotificationWithValue('nulavio-launch-refused')"
        self.addCleanup(self.m.chrome, f"{bar}?.close();")
        said = self.m.chrome(
            "return WebExtensionPolicy.getByID('shell@nulavio.net').extension.localizeMessage('err_staging_mounted_inside');"
        )
        self.assertIn(".plaintext-migrating", said)
        url = self.server.url("/page/moved-beside-the-mount")
        launches = (
            ("the Profiles list", "gProfiles.launchProfile({target: {getAttribute: () => String(arguments[0])}});", [profile_id]),
            (
                "Move tab to profile",
                "gProfiles.openTabsInProfile({target: {getAttribute: () => String(arguments[0])}},"
                " [{linkedBrowser: {currentURI: {spec: arguments[1]}}}]);",
                [profile_id, url],
            ),
        )
        shown = f"const n = {bar}; return n ? n.messageText.textContent.trim() : null;"
        for name, script, args in launches:
            with self.subTest(name):
                self.m.chrome(f"{bar}?.close();")
                self.assertTrue(harness.wait_until(lambda: self.m.chrome(shown) is None, timeout=5))
                self.m.chrome(script, args)
                label = harness.wait_until(lambda: self.m.chrome(shown), timeout=60)
                self.assertEqual(label, said, "the window does not say why nothing started")
                self.assertEqual(self.m.chrome(f"return {bar}.getAttribute('type');"), "warning")
                # Said once the launch was refused: nothing was started or sent for it.
                self.assertEqual(self.engines(staged.path), [], "started beside the staged folder")
                self.assertEqual(self.server.requests_to("/page/moved-beside-the-mount"), [])
                unlock = f"/vault/unlock.html?p={profile_id}"
                self.assertFalse(
                    [u for u in self.m.chrome("return gBrowser.browsers.map(b => b.currentURI.spec);") if unlock in u]
                )
                staged.assert_kept()
        self.settle_staged(profile_id, staged)

    def test_routing_names_a_staged_folder_with_a_file_system_mounted_inside_it(self):
        """#1493: a link sent to a profile with a file system mounted inside its staged folder. The link menu's "Open
        link in profile" (routing's openIn, which fails with "staging-mounted-inside") says why in a bar of the window
        (#1067) with the Shell's err_staging_mounted_inside, which names the staged folder. A rule's link, typed in the
        address bar, is held on the blocked page with that code (#1389), which says the rule's lead and those words,
        from the page's own messages. Neither link is requested, nothing starts, and the staged files, the mount and its
        file are kept."""
        profile_id, staged = self.staged_mount("Rotas", "routing")
        bar = "gNotificationBox.getNotificationWithValue('nulavio-open-in-refused')"
        self.addCleanup(self.m.chrome, f"{bar}?.close();")
        said = self.m.chrome(
            "return WebExtensionPolicy.getByID('shell@nulavio.net').extension.localizeMessage('err_staging_mounted_inside');"
        )
        self.assertIn(".plaintext-migrating", said)
        self.assertEqual(
            self.call("return R.openIn(args[0], args[1]);", profile_id, self.server.url("/page/x")),
            {"error": "staging-mounted-inside"},
        )

        # The link menu, on the fixture's link (to /page/from-menu), before any rule names this server.
        self.m.navigate(self.server.url("/links"))
        menu_item = "document.querySelector('[id$=\"nulavio-open-link-in\"]')"

        def listed() -> bool:  # the menu is rebuilt when the group changes; left open once it lists the profile
            self.m.context_click("#go")
            if harness.wait_until(lambda: "Rotas" in (self.m.menu_entries("nulavio-open-link-in") or []), 3):
                return True
            self.m.close_menu()
            return False

        self.assertTrue(harness.wait_until(listed, timeout=30), "the profile is not in the link menu")
        try:
            clicked = self.m.chrome(
                f"const item = {menu_item};"
                "const choice = [...item.querySelectorAll('menuitem')].find(i => i.getAttribute('label') === arguments[0]);"
                "if (!choice) { return false; } choice.click(); return true;",
                ["Rotas"],
            )
            self.assertTrue(clicked)
        finally:
            self.m.close_menu()
        shown = f"const n = {bar}; return n ? n.messageText.textContent.trim() : null;"
        label = harness.wait_until(lambda: self.m.chrome(shown), timeout=60)
        self.assertEqual(label, said, "the window does not say why nothing opened")
        self.assertEqual(self.m.chrome(f"return {bar}.getAttribute('type');"), "warning")
        self.assertEqual(self.server.requests_to("/page/from-menu"), [])
        self.assertEqual(self.engines(staged.path), [], "started beside the staged folder")
        staged.assert_kept()

        # A rule's link, typed in the address bar: held on the blocked page, which says the refusal's words.
        home = self.m.send("WebDriver:GetWindowHandle")["value"]
        rule = self.call(
            "return R.addRule({site: '127.0.0.1', match: 'host', action: 'open-in', profileId: args[0]});", profile_id
        )["ok"]
        try:
            self.m.navigate("about:blank")
            self.m.chrome("if (window.gDialogBox?.isOpen) { window.gDialogBox.dialog?.close(); }")
            typed = self.server.url("/page/ruled-beside-the-mount")
            self.m.chrome(TYPE_JS, [typed])
            held_text = lambda: self.m.chrome("return gURLBar.untrimmedValue ?? gURLBar.value;")  # noqa: E731
            self.assertEqual(harness.wait_until(lambda: held_text() == typed, timeout=10), True, held_text())
            self.m.chrome(TYPE_JS.replace("gURLBar.select();", ""), ["\n"])
            tabs = lambda: self.m.chrome("return gBrowser.browsers.map(b => b.currentURI.spec);")  # noqa: E731
            blocked = harness.wait_until(lambda: [u for u in tabs() if "/routing/blocked.html" in u], timeout=60)
            self.assertTrue(blocked, tabs())
            held = self.call("return R.held(args[0], 'routing/blocked.html');", blocked[0].split("h=", 1)[1])["ok"]
            self.assertEqual((held["why"], held["code"], held["p"]), ("launch", "staging-mounted-inside", profile_id), held)
            page = None
            for handle in self.m.window_handles():
                self.m.switch_to(handle)
                try:
                    if "/routing/blocked.html" in self.m.current_url():
                        page = handle
                        break
                except MarionetteError:
                    continue
            self.assertIsNotNone(page, tabs())
            self.assertTrue(
                harness.wait_until(
                    lambda: self.m.execute("return document.documentElement?.dataset.ready === 'true';"), timeout=30
                ),
                page,
            )
            word = "return browser.i18n.getMessage(arguments[0], arguments[1]);"
            lead = self.m.execute(word, ["routingBlockedRefused", ["127.0.0.1", "Rotas"]])
            refusal = self.m.execute(word, ["err_staging_mounted_inside", []])
            self.assertEqual(refusal, said)
            self.assertEqual(self.m.execute("return document.getElementById('explain').textContent;"), f"{lead} {refusal}")
            self.assertEqual(self.server.requests_to("/page/ruled-beside-the-mount"), [])
            self.assertEqual(self.engines(staged.path), [], "started beside the staged folder")
            staged.assert_kept()
        finally:
            self.m.switch_to(home)
            self.call("await R.removeRule(args[0]);", rule)
            self.m.chrome(
                "for (const tab of [...gBrowser.tabs]) {"
                " if (tab.linkedBrowser.currentURI.spec.includes('/routing/blocked.html')) { gBrowser.removeTab(tab); } }"
            )
        self.settle_staged(profile_id, staged)

    def test_routing_default_destination_names_a_staged_folder_with_a_file_system_mounted_inside_it(self):
        """#1544: a link from another app that no rule names, for a default destination with a file system mounted
        inside its staged folder. Routing reads the destination through the helper's `status`, which refuses it
        ("staging-mounted-inside"), and holds the link on the blocked page as one the default destination could not
        take (`by` "default", #1389): the page says routingBlockedRefusedDefault and the Shell's
        err_staging_mounted_inside after it, which names the staged folder, from the page's own messages, and why the
        link was going there (routingWhyDefault). The link is not requested, nothing starts, and the staged files, the
        mount and its file are kept. Delivered as test_routing_default_destination_locked_asks_to_unlock_instead_of_
        starting_it delivers its link: this instance is the group's default profile, and the command line goes through
        the routing handler as a remote one does (an instance cannot send one to itself)."""
        profile_id, staged = self.staged_mount("Destino", "default")
        self.addCleanup(self.call, "await R.setFallback(0);")
        self.assertEqual(self.call("await R.setFallback(args[0]); return R.fallback();", profile_id), {"ok": profile_id})
        said = self.m.chrome(
            "return WebExtensionPolicy.getByID('shell@nulavio.net').extension.localizeMessage('err_staging_mounted_inside');"
        )
        self.assertIn(".plaintext-migrating", said)
        self.assertEqual(self.call("await SPS.setDefaultProfileForGroup(); return true;"), {"ok": True})
        home = self.m.send("WebDriver:GetWindowHandle")["value"]
        url = self.server.url("/page/default-beside-the-mount")
        try:
            left = self.call(
                "const line = Cu.createCommandLine([args[0]], null, Ci.nsICommandLine.STATE_REMOTE_AUTO);"
                "R.handleCommandLine(line); return line.length;",
                url,
            )
            self.assertEqual(left, {"ok": 0}, "the link was left to the browser")
            tabs = lambda: self.m.chrome("return gBrowser.browsers.map(b => b.currentURI.spec);")  # noqa: E731
            blocked = harness.wait_until(lambda: [u for u in tabs() if "/routing/blocked.html" in u], timeout=60)
            self.assertTrue(blocked, tabs())
            held = self.call("return R.held(args[0], 'routing/blocked.html');", blocked[0].split("h=", 1)[1])["ok"]
            self.assertEqual(
                (held["u"], held["why"], held["by"], held["code"], held["p"], held["src"]),
                (url, "launch", "default", "staging-mounted-inside", profile_id, "app"),
                held,
            )
            page = None
            for handle in self.m.window_handles():
                self.m.switch_to(handle)
                try:
                    if "/routing/blocked.html" in self.m.current_url():
                        page = handle
                        break
                except MarionetteError:
                    continue
            self.assertIsNotNone(page, tabs())
            self.assertTrue(
                harness.wait_until(
                    lambda: self.m.execute("return document.documentElement?.dataset.ready === 'true';"), timeout=30
                ),
                page,
            )
            word = "return browser.i18n.getMessage(arguments[0], arguments[1]);"
            lead = self.m.execute(word, ["routingBlockedRefusedDefault", ["127.0.0.1", "Destino"]])
            refusal = self.m.execute(word, ["err_staging_mounted_inside", []])
            self.assertEqual(refusal, said)
            shown = self.m.execute(
                "const why = document.getElementById('why');"
                "return {explain: document.getElementById('explain').textContent,"
                " why: why.hidden ? null : document.getElementById('why-text').textContent};"
            )
            self.assertEqual(
                shown, {"explain": f"{lead} {refusal}", "why": self.m.execute(word, ["routingWhyDefault", ["Destino"]])}
            )
            # Said once the link was held: it was not requested, and nothing was started for it.
            self.assertEqual(self.server.requests_to("/page/default-beside-the-mount"), [])
            self.assertEqual(self.engines(staged.path), [], "started beside the staged folder")
            staged.assert_kept()
        finally:
            self.m.switch_to(home)
            self.m.chrome(
                "for (const tab of [...gBrowser.tabs]) {"
                " if (tab.linkedBrowser.currentURI.spec.includes('/routing/blocked.html')) { gBrowser.removeTab(tab); } }"
            )
        self.settle_staged(profile_id, staged)

    def test_selector_shows_locked_switching_refuses_and_delete_drops_the_keys(self):
        profiles = self.call("return (await P.list()).profiles;")["ok"]
        cofre = next(p for p in profiles if p["id"] == self.vault_id)
        self.assertEqual((cofre["encrypted"], cofre["locked"]), (True, True))
        self.assertEqual(self.call("return P.switchTo(args[0]);", self.vault_id), {"error": "locked"})
        self.assertEqual(
            self.call("return R.openIn(args[0], args[1]);", self.vault_id, self.server.url("/page/x")), {"error": "locked"}
        )
        time.sleep(2)
        self.assertEqual(self.session.processes_for(self.path), [])
        self.assertEqual(list(self.path.iterdir()), [])
        # Deleting a locked protected profile drops its keys first, then the profile. It was not the last profile
        # without a password, which is what remove() answers since #289.
        self.assertEqual(self.call("return P.remove(args[0]);", self.vault_id), {"ok": {"lastUnprotected": False}})
        self.assertFalse(self.box.root.exists())
        self.assertFalse(any(p["id"] == self.vault_id for p in self.call("return (await P.list()).profiles;")["ok"]))

    def test_routing_default_destination_locked_asks_to_unlock_instead_of_starting_it(self):
        """UX6: a locked profile as the default destination for links from other apps asks to unlock it here."""
        self.assertEqual(self.call("await R.setFallback(args[0]); return R.fallback();", self.vault_id), {"ok": self.vault_id})
        try:
            # This instance receives links from other apps: the group's default profile. The link arrives as
            # a remote command line does (an instance cannot send one to itself), through the same handler.
            self.call(
                "const S = ChromeUtils.importESModule('resource:///modules/profiles/SelectableProfileService.sys.mjs')"
                ".SelectableProfileService; await S.setDefaultProfileForGroup(); return true;"
            )
            url = self.server.url("/page/default-to-the-vault")
            self.call(
                "const line = Cu.createCommandLine([args[0]], null, Ci.nsICommandLine.STATE_REMOTE_EXPLICIT);"
                "R.handleCommandLine(line); return line.length;",
                url,
            )
            tabs = lambda: self.m.chrome("return gBrowser.browsers.map(b => b.currentURI.spec);")  # noqa: E731
            self.assertTrue(
                harness.wait_until(
                    lambda: any("/vault/unlock.html" in u and f"p={self.vault_id}" in u for u in tabs()), timeout=20
                ),
                tabs(),
            )
            time.sleep(1)
            self.assertEqual(self.server.requests_to("/page/default-to-the-vault"), [])
            self.assertEqual(self.session.processes_for(self.path), [])
            self.assertEqual(list(self.path.iterdir()), [])
        finally:
            self.call("await R.setFallback(0);")

    def test_routing_to_a_locked_profile_asks_to_unlock_instead_of_starting_it(self):
        rule = self.call(
            "return R.addRule({site: '127.0.0.1', match: 'host', action: 'open-in', profileId: args[0]});", self.vault_id
        )["ok"]
        try:
            self.m.navigate("about:blank")
            self.m.chrome("if (window.gDialogBox?.isOpen) { window.gDialogBox.dialog?.close(); }")
            self.m.chrome(TYPE_JS, [self.server.url("/page/to-the-vault")])
            time.sleep(0.3)
            self.m.chrome(TYPE_JS.replace("gURLBar.select();", ""), ["\n"])
            tabs = lambda: self.m.chrome("return gBrowser.browsers.map(b => b.currentURI.spec);")  # noqa: E731
            self.assertTrue(
                harness.wait_until(
                    lambda: any("/vault/unlock.html" in u and f"p={self.vault_id}" in u for u in tabs()), timeout=20
                ),
                tabs(),
            )
            time.sleep(1)
            self.assertEqual(self.server.requests_to("/page/to-the-vault"), [])
            self.assertEqual(self.session.processes_for(self.path), [])
            self.assertEqual(list(self.path.iterdir()), [])
        finally:
            self.call("await R.removeRule(args[0]);", rule)


if __name__ == "__main__":
    unittest.main()
