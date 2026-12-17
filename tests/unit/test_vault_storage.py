"""Encrypted profile storage (S5): gocryptfs containers, encrypted launcher profiles, supervised runs.

Real FUSE mounts in a temporary NULAVIO_HOME, artificial passwords. `nulavio run`
is exercised with a stand-in engine (a shell script that writes into the
profile and holds the engine lock) so the test can see the volume mounted
while "the engine" runs and locked after it exits; the real engine on an
encrypted profile is in tests/integration/test_vault_profiles.py.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import io
import itertools
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from nulavio_launcher.vault import sodium, storage

REQUIRED = os.environ.get("NULAVIO_REQUIRE_GOCRYPTFS") == "1"
if not (sodium.available() and storage.tools_available()):  # pragma: no cover - CI installs both
    if REQUIRED:
        raise RuntimeError("gocryptfs, FUSE and libsodium are required for the storage tests")
    raise unittest.SkipTest("needs gocryptfs, FUSE (/dev/fuse) and libsodium")

from nulavio_launcher import log, paths, profile  # noqa: E402
from nulavio_launcher.vault import cli as vault_cli  # noqa: E402
from nulavio_launcher.vault import core, phone_session, profiles  # noqa: E402
from nulavio_launcher.vault.core import Vault, VaultError  # noqa: E402
from nulavio_launcher.vault.providers import Keyring  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))  # run directly too, not only by tests/run.py
from fuse_cleanup import unmount_under  # noqa: E402
from mount_reach import faked_reach  # noqa: E402
from vault_interrupt import INTERRUPTED_MIGRATION  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
FAST = {"ops": 1, "mem": 8 * 1024 * 1024}
PASSWORD = "artificial password 5"
MARKER = "FAKE-ENGINE-PLAINTEXT-MARKER"
FAKE_ENGINE = f"""#!/bin/sh
# Stand-in engine: answers --version, otherwise writes into its profile, holds the lock, waits.
if [ "$1" = "--version" ]; then echo "Nulavio Nulavio 158.0.1"; exit 0; fi
profile=""
while [ $# -gt 0 ]; do [ "$1" = "--profile" ] && profile="$2"; shift; done
echo "{MARKER}" > "$profile/session-data.txt"
ln -s "127.0.0.1:+$$" "$profile/lock"
trap 'rm -f "$profile/lock"; exit 0' TERM INT
while [ ! -e "$STOP_FILE" ]; do sleep 0.1; done
rm -f "$profile/lock"
"""
FAKE_SECRET_TOOL = """#!{python} -I
import json, os, sys
store = os.environ["NV_FAKE_KEYRING"]
items = json.load(open(store)) if os.path.exists(store) else []
cmd, rest = sys.argv[1], sys.argv[2:]
if cmd == "store":
    rest = rest[1:]
attrs = dict(zip(rest[::2], rest[1::2]))
if cmd == "store":
    items = [i for i in items if i["attrs"] != attrs] + [{{"attrs": attrs, "secret": sys.stdin.read()}}]
elif cmd == "lookup":
    match = [i for i in items if i["attrs"] == attrs]
    if not match:
        sys.exit(1)
    sys.stdout.write(match[0]["secret"])
elif cmd == "clear":
    kept = [i for i in items if i["attrs"] != attrs]
    removed, items = len(kept) < len(items), kept
open(store, "w").write(json.dumps(items))
if cmd == "clear" and not removed:
    sys.exit(1)  # as libsecret's secret-tool (0.20.5 to 0.21.8.2): nothing removed, nothing said
"""


def refusing_secret_tool(folder: Path) -> tuple[Path, Path]:
    """FAKE_SECRET_TOOL, and a secret-tool in front of it whose every removal fails with an error from the Secret
    Service, which secret-tool writes out (#968)."""
    tool = folder / "secret-tool"
    tool.write_text(FAKE_SECRET_TOOL.format(python=sys.executable))
    tool.chmod(0o700)
    refusing = folder / "secret-tool-refusing"
    refusing.write_text(
        f"#!{sys.executable} -I\n"
        "import os, sys\n"
        "if sys.argv[1] == 'clear':\n"
        "    sys.stderr.write('secret-tool: Cannot delete the item\\n')\n"
        "    sys.exit(1)\n"
        f"os.execv({str(tool)!r}, [{str(tool)!r}, *sys.argv[1:]])\n"
    )
    refusing.chmod(0o700)
    return tool, refusing


def keyring_left(store: Path, code: str = "keyring-clear-failed") -> list:
    """The vault.keyring-left event expected for each item left in the fake keyring `store`: its code and the
    nulavio-envelope that finds it, which is all the user has to go by once no key file holds it (#1323 review)."""
    items = json.loads(store.read_text()) if store.exists() else []
    return [("vault.keyring-left", {"code": code, "envelope": item["attrs"]["nulavio-envelope"]}) for item in items]


def wait_for(predicate, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("condition not reached")


def contains(directory: Path, needle: bytes) -> bool:
    return any(needle in p.read_bytes() for p in directory.rglob("*") if p.is_file())


_HOLD_PARENTLOCK = """import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.lockf(fd, fcntl.LOCK_EX)
print("held", flush=True)
sys.stdin.read()
"""


def hold_parentlock(case: unittest.TestCase, folder: Path) -> tuple[int, object]:
    """A stand-in engine's hold on the profile in `folder`: a child process that takes the fcntl lock of its
    `.parentlock`, as an engine holds it for its whole session (#1076 review, round 3). A child, not this process:
    F_GETLK does not report the asking process's own lock. Returns its PID and a function that ends it (the engine is
    gone); the test's end does too."""
    child = subprocess.Popen(
        [sys.executable, "-I", "-c", _HOLD_PARENTLOCK, str(folder / ".parentlock")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )

    def end() -> None:
        if child.stdin and not child.stdin.closed:
            child.stdin.close()
        child.wait(10)
        if child.stdout and not child.stdout.closed:
            child.stdout.close()

    case.addCleanup(end)
    case.assertEqual(child.stdout.readline(), "held\n")
    return child.pid, end


def names_lock(target, kwargs: dict, lock: Path) -> bool:
    """Whether a readlink() call reads the engine's lock link `lock`: by its path, or as "lock" through a handle on its
    folder (dir_fd), as Profile.running_pid reads it since #1142 review, round 3."""
    folder = kwargs.get("dir_fd")
    if folder is None:
        return Path(target) == lock
    try:
        return str(target) == "lock" and os.path.samestat(os.fstat(folder), os.stat(lock.parent))
    except OSError:
        return False


def escape_mount_field(field: bytes) -> bytes:
    """A name as the kernel writes it in a field of the mount table: a backslash, space, tab or newline as an octal
    escape, any other byte as it is. A fixture row built from a path under the host's TMPDIR goes through this, or a
    TMPDIR with a space in it cuts the row's field there (#996 review; #959)."""
    for byte, escape in ((b"\\", b"\\134"), (b" ", b"\\040"), (b"\t", b"\\011"), (b"\n", b"\\012")):
        field = field.replace(byte, escape)
    return field


def mount_field(path: Path) -> bytes:
    """A mount point's field in the mount table: the resolved path, escaped as the kernel does."""
    return escape_mount_field(os.fsencode(str(path.resolve())))


# `nulavio vault encrypt --keyring`'s protection (vault.cli._protect) of <profile folder>, with the fake secret-tool
# <tool>, stopped as <how> says: "wait-lock" says "waiting" just before it asks for the migration lock, then waits for
# it; "kill-mid-copy" is a SIGKILL once its key file is saved and the copy into the volume has begun (#974).
_PROTECT_WITH_KEYRING = """import os, shutil, signal, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from nulavio_launcher import profile
from nulavio_launcher.vault import cli, core, storage
from nulavio_launcher.vault.providers import Keyring
path, tool, how = Path(sys.argv[2]), sys.argv[3], sys.argv[4]
cli.keyring = lambda: Keyring(tool)
real_code = core.Vault.add_recovery_code
core.Vault.add_recovery_code = lambda self, params=None: real_code(self, {"ops": 1, "mem": 8 * 1024 * 1024})
real_lock = storage._migration_lock
def waiting(*args, **kwargs):
    if how == "wait-lock":
        print("waiting", flush=True)
    return real_lock(*args, **kwargs)
storage._migration_lock = waiting
real_copy = shutil.copy2
def copy(*args, **kwargs):
    if how == "kill-mid-copy":
        os.kill(os.getpid(), signal.SIGKILL)
    return real_copy(*args, **kwargs)
shutil.copy2 = copy
cli._protect(profile.Profile(name=path.name, path=path), None, with_keyring=True)
"""


def waits_for_flock(pid: int) -> bool:
    """Whether process `pid` is blocked waiting for a flock() (a "->" line of /proc/locks)."""
    try:
        lines = Path("/proc/locks").read_text().splitlines()
    except OSError:
        return False
    return any("->" in line.split() and "FLOCK" in line.split() and str(pid) in line.split() for line in lines)


class StorageCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nv-store-"))
        self.home = self.tmp / "home"
        patcher = mock.patch.dict(os.environ, {"NULAVIO_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        reach = faked_reach(storage)  # a faked mount table's visible row is what a handle on P reaches (#992)
        reach.start()
        self.addCleanup(reach.stop)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        unmount_under(self.tmp, storage.mounted_paths())
        for dirpath, _dirs, _files in os.walk(self.tmp):
            os.chmod(dirpath, 0o700)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def new_container(self, name: str = "work") -> tuple[storage.Container, Vault]:
        box = storage.Container(self.tmp / name)
        box.root.mkdir(mode=0o700)
        vault = Vault.create(box.vault_path)
        vault.add_password(PASSWORD, FAST)
        vault.save()
        box.init(vault)
        return box, vault

    def mount_other(self, at: Path, name: str = "other", *, nonempty: bool = False) -> Path:
        """A real file system mounted at the folder `at` (made if it is not there): another container's gocryptfs volume,
        as a process of the user's could mount there (TB6), with a file of its own in it, whose path is returned (#991).
        `nonempty`: over the files already in `at` (gocryptfs -nonempty), which the mount then hides."""
        other, vault = self.new_container(name)
        at.mkdir(exist_ok=True)
        over = ["-nonempty"] if nonempty else []
        other._gocryptfs(["-q", "-nosyslog", *over, str(other.cipher), str(at)], storage.storage_password(vault))
        (at / "kept.txt").write_text(MARKER)
        return at / "kept.txt"

    def encrypted_profile(self, name: str = "work", keyring: Keyring | None = None) -> tuple[profile.Profile, str]:
        return profiles.create(name, password=PASSWORD, keyring=keyring, kdf=FAST, recovery_kdf=FAST)

    def _interrupted_protection(self, name: str, *, key_file: bool) -> tuple[profile.Profile, Path]:
        """A protection stopped after the profile's files moved to P.plaintext-migrating: with no key file yet, or
        with its key file and no volume (a stop between the two, #411). P is there again, as the folder the user
        mounts another file system on."""
        prof = profile.create(name)
        (prof.path / "bookmarks.txt").write_text(MARKER)
        staging = prof.path.with_name(prof.path.name + ".plaintext-migrating")
        box = storage.Container(prof.path)
        storage._start_migration(prof.path, box.root)
        os.rename(prof.path, staging)
        prof.path.mkdir(mode=0o700)
        if key_file:
            vault = Vault.create(box.vault_path)
            vault.add_password(PASSWORD, FAST)
            vault.save()
        return prof, staging

    def fake_engine(self) -> dict:
        engine = self.tmp / "engine.sh"
        engine.write_text(FAKE_ENGINE)
        engine.chmod(0o700)
        self.stop_file = self.tmp / "stop-engine"
        return {**os.environ, "NULAVIO_ENGINE": str(engine), "STOP_FILE": str(self.stop_file)}

    def nulavio(self, *args, env=None, stdin: str = "", wait: bool = True):
        command = [str(ROOT / "bin" / "nulavio"), *args]
        if not wait:
            proc = subprocess.Popen(
                command,
                env=env or os.environ.copy(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            proc.stdin.write(stdin)
            proc.stdin.close()
            return proc
        return subprocess.run(command, env=env or os.environ.copy(), input=stdin, capture_output=True, text=True, timeout=120)


class ContainerTest(StorageCase):
    def test_locked_volume_hides_files_and_names(self):
        box, vault = self.new_container()
        self.assertEqual(os.stat(box.mountpoint).st_mode & 0o777, 0o500)
        box.mount(vault)
        self.assertTrue(box.mounted())
        (box.mountpoint / "bank-statement.txt").write_text(MARKER)
        box.unmount()
        self.assertFalse(box.mounted())
        self.assertEqual(list(box.mountpoint.iterdir()), [])
        self.assertEqual(os.stat(box.mountpoint).st_mode & 0o777, 0o500)
        self.assertFalse(contains(box.root, MARKER.encode()))
        self.assertFalse(any("bank" in p.name for p in box.cipher.rglob("*")))  # names are encrypted too

    def test_the_bare_folder_is_not_made_read_only_through_a_mount_on_the_same_disk(self):
        # #991, point 3: _lock_bare_mountpoint() took a handle on P and compared only its device with the parent's. A
        # bind mount at P from the same disk (left at P once a volume over it was unmounted, or one whose detach raced
        # the look) has the parent's device, and its source folder was made 0500. The handle's mount id (from
        # /proc/self/fdinfo) is compared with a handle on the parent now: another mount is left as it is, and so is a
        # folder whose mount id cannot be read. The mount is faked by the handle's fdinfo alone.
        box, _vault = self.new_container()
        target = os.fsencode(str(box.mountpoint.resolve()))
        real_read, real_readlink = Path.read_bytes, os.readlink

        def fdinfo(how):
            def read_bytes(path):
                text = real_read(path)
                handle = path.parent == Path("/proc/self/fdinfo") and real_readlink(f"/proc/self/fd/{path.name}")
                if handle and os.fsencode(handle) == target:
                    if how == "unreadable":
                        raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), str(path))
                    text = re.sub(rb"(?m)^mnt_id:\s*\d+$", b"mnt_id:\t999999", text)  # another mount at P
                return text

            return mock.patch.object(Path, "read_bytes", autospec=True, side_effect=read_bytes)

        events: list = []
        for how in ("another mount", "unreadable"):
            with self.subTest(how):
                os.chmod(box.mountpoint, 0o700)
                events.clear()
                with fdinfo(how), mock.patch.object(log, "event", lambda name, **fields: events.append((name, fields))):
                    box._lock_bare_mountpoint()
                self.assertEqual(stat.S_IMODE(os.stat(box.mountpoint).st_mode), 0o700)
                self.assertEqual([name for name, _ in events], [] if how == "another mount" else ["vault.bare-folder-unchecked"])
        box._lock_bare_mountpoint()  # its own folder, on the parent's mount: made read-only, as before
        self.assertEqual(stat.S_IMODE(os.stat(box.mountpoint).st_mode), storage.LOCKED_MODE)

    def test_two_unreadable_mount_ids_are_not_the_same_mount(self):
        # #1502: the bare folder's repair (#991) and the mount P reaches (#992) read a handle's mnt_id through one
        # helper, which answers None for an id it cannot read. Two Nones are not one mount: with the ids of both the
        # handle on P and the one on its parent unreadable (the fdinfo cannot be read, or has no mnt_id), the folder is
        # left as it is and `vault.bare-folder-unchecked` is logged once; the mount P reaches is not known either.
        box, _vault = self.new_container()
        real_read = Path.read_bytes

        def fdinfo(how):
            def read_bytes(path):
                if path.parent != Path("/proc/self/fdinfo"):
                    return real_read(path)
                if how == "unreadable":
                    raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), str(path))
                return re.sub(rb"(?m)^mnt_id:.*\n?", b"", real_read(path))  # no mnt_id line

            return mock.patch.object(Path, "read_bytes", autospec=True, side_effect=read_bytes)

        events: list = []
        for how in ("unreadable", "no mnt_id"):
            with self.subTest(how):
                os.chmod(box.mountpoint, 0o700)
                events.clear()
                with fdinfo(how), mock.patch.object(log, "event", lambda name, **fields: events.append((name, fields))):
                    box._lock_bare_mountpoint()
                    handle = os.open(box.mountpoint, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        reached = storage.reached_mount_id(handle)
                    finally:
                        os.close(handle)
                self.assertEqual(stat.S_IMODE(os.stat(box.mountpoint).st_mode), 0o700)
                self.assertEqual([name for name, _ in events], ["vault.bare-folder-unchecked"])
                self.assertIsNone(reached)
        box._lock_bare_mountpoint()  # read again: its own folder, on the parent's mount, made read-only as before
        self.assertEqual(stat.S_IMODE(os.stat(box.mountpoint).st_mode), storage.LOCKED_MODE)

    def test_locked_mount_point_takes_no_writes(self):
        box, _ = self.new_container()
        with self.assertRaises(PermissionError):
            (box.mountpoint / "prefs.js").write_text("plaintext")

    def test_a_volume_gone_without_a_lock_leaves_a_read_only_folder(self):
        """The bare mount point is read-only underneath the open volume: a volume that goes away without Nulavio's
        lock (a crash, a reboot, a killed gocryptfs, its -idle timer) leaves a folder no engine can write to, before
        any launcher call has looked at the profile again."""
        box, vault = self.new_container()
        box.mount(vault)
        (box.mountpoint / "inside.txt").write_text(MARKER)
        subprocess.run(["fusermount3", "-u", str(box.mountpoint)], check=True, capture_output=True)  # not box.unmount()
        self.assertFalse(box.mounted())
        self.assertEqual(os.stat(box.mountpoint).st_mode & 0o777, 0o500)
        with self.assertRaises(PermissionError):
            (box.mountpoint / "prefs.js").write_text("plaintext")
        # The volume's own root keeps its mode: unlocked again, the profile takes writes as before.
        self.assertEqual(os.stat(box.cipher).st_mode & 0o777, 0o700)
        box.mount(vault)
        (box.mountpoint / "prefs.js").write_text("inside")
        self.assertEqual((box.mountpoint / "inside.txt").read_text(), MARKER)
        box.unmount()
        self.assertEqual(os.stat(box.mountpoint).st_mode & 0o777, 0o500)

    def test_wrong_key_and_wrong_container(self):
        box, _vault = self.new_container("a")
        _other, other_vault = self.new_container("b")
        stranger = Vault.load(box.vault_path)
        stranger.dek = bytearray(os.urandom(32))
        with self.assertRaises(storage.StorageError) as ctx:
            box.mount(stranger)
        self.assertEqual(ctx.exception.code, "wrong-key")
        with self.assertRaises(storage.StorageError):
            box.mount(other_vault)  # another profile's key
        self.assertFalse(box.mounted())
        self.assertEqual(os.stat(box.mountpoint).st_mode & 0o777, 0o500)

    def test_plaintext_in_a_locked_profile_blocks_unlock(self):
        box, vault = self.new_container()
        os.chmod(box.mountpoint, 0o700)
        (box.mountpoint / "planted.js").write_text("x")
        with self.assertRaises(storage.StorageError) as ctx:
            box.mount(vault)
        self.assertEqual(ctx.exception.code, "mountpoint-not-empty")

    def test_rolled_back_key_file_is_refused(self):
        box, vault = self.new_container()
        old = box.vault_path.read_bytes()  # generation 1
        box.mount(vault)
        vault.add_recovery_code(FAST)
        vault.save()
        box.record_generation(vault)  # generation 2 inside the volume
        box.unmount()
        box.vault_path.write_bytes(old)
        restored = Vault.load(box.vault_path)
        restored.unlock_password(PASSWORD)
        with self.assertRaises(storage.StorageError) as ctx:
            box.mount(restored)
        self.assertEqual(ctx.exception.code, "rollback")
        self.assertFalse(box.mounted())

    def test_a_backup_of_the_whole_folder_restored_whole_opens_as_it_was(self):
        # vault-and-unlock.md, "Backing up a protected profile" (#413): the .vault folder copied with the
        # profile locked, then put back whole over a profile that went on changing, opens with the
        # secrets of then and holds the files of then. Nothing outside the folder says it is older.
        box, vault = self.new_container()
        box.mount(vault)
        (box.mountpoint / "prefs.js").write_text("then")
        box.record_generation(vault)
        box.unmount()
        backup = self.tmp / "backup.vault"
        shutil.copytree(box.root, backup, symlinks=True)
        later = Vault.load(box.vault_path)
        later.unlock_password(PASSWORD)
        box.mount(later)
        code = later.add_recovery_code(FAST)
        later.save()
        box.record_generation(later)  # a later generation, in the key file and in the volume
        (box.mountpoint / "prefs.js").write_text("later")
        box.unmount()
        shutil.rmtree(box.root)
        shutil.copytree(backup, box.root, symlinks=True)
        restored = Vault.load(box.vault_path)
        with self.assertRaises(VaultError):
            restored.unlock_recovery_code(code)  # the backup was made before this code existed
        restored.unlock_password(PASSWORD)
        box.mount(restored)
        self.assertEqual((box.mountpoint / "prefs.js").read_text(), "then")
        box.unmount()

    def test_a_key_file_is_refused_when_its_record_is_missing(self):
        # U-T21: a password removed, then the key file from before put back and the record in the volume
        # removed (writing the volume's files needs no key). Refused, as a rollback is.
        box, vault = self.new_container()
        box.mount(vault)
        (box.mountpoint / "prefs.js").write_text("user_pref('x', 1);")  # a profile in use
        bob = vault.add_password("bob's password", FAST)
        vault.save()
        box.record_generation(vault)
        before = box.vault_path.read_bytes()  # Bob's password still in it
        self.assertIs(json.loads(before)["recorded"], True)
        vault.remove(bob.id)
        vault.save()
        box.record_generation(vault)
        (box.mountpoint / storage.STATE_DIR / "state.json").unlink()
        box.unmount()
        for path in (box.vault_path, box.vault_path.with_suffix(".json.bak")):
            path.write_bytes(before)
        restored = Vault.load(box.vault_path)
        restored.unlock_password("bob's password")
        with self.assertRaises(storage.StorageError) as ctx:
            storage.Container(box.mountpoint).mount(restored)
        self.assertEqual(ctx.exception.code, "record-missing")
        self.assertIn("record-missing", vault_cli.MESSAGES)
        for lang in ("en", "pt_BR"):  # the pages look the code up with "-" as "_" (browser/shell/lib/ui.js errorText)
            messages = json.loads((ROOT / "browser" / "shell" / "_locales" / lang / "messages.json").read_text(encoding="utf-8"))
            self.assertIn("err_record_missing", messages, lang)
        self.assertFalse(box.mounted())

    def test_a_refused_unlock_writes_nothing_into_the_volume(self):
        # #412: the record's directory was made before the record was read, so a mount refused for a
        # missing record left an empty directory in a volume it was about to refuse.
        box, vault = self.new_container()
        box.mount(vault)
        (box.mountpoint / "prefs.js").write_text("user_pref('x', 1);")
        box.record_generation(vault)
        shutil.rmtree(box.mountpoint / storage.STATE_DIR)  # the record and its directory are gone
        box.unmount()

        def listing() -> list[tuple[str, int]]:
            return sorted((str(path.relative_to(box.cipher)), path.stat().st_size) for path in box.cipher.rglob("*"))

        before = listing()
        again = Vault.load(box.vault_path)
        again.unlock_password(PASSWORD)
        for _ in range(2):  # the refusal holds at the next try, and that try writes nothing either
            with self.assertRaises(storage.StorageError) as ctx:
                storage.Container(box.mountpoint).mount(again)
            self.assertEqual(ctx.exception.code, "record-missing")
            self.assertFalse(box.mounted())
            self.assertEqual(listing(), before)

    def test_the_first_mount_of_a_new_volume_still_makes_its_record(self):
        box, vault = self.new_container()  # init() makes the volume; nothing is mounted yet
        box.mount(vault)
        self.assertEqual(json.loads(box.state_path.read_text())["generation"], int(vault.meta["generation"]))
        self.assertEqual(os.stat(box.mountpoint / storage.STATE_DIR).st_mode & 0o777, 0o700)
        box.unmount()

    def test_a_key_file_saved_before_the_record_was_required_still_opens(self):
        # Key files saved by 160.0-0.5 and earlier have no `recorded`: their volumes stay usable, and
        # their next save adds it.
        box, vault = self.new_container()
        box.mount(vault)
        (box.mountpoint / storage.STATE_DIR / "state.json").unlink()
        box.unmount()
        del vault.meta["recorded"]
        vault.meta["mac"] = core.b64e(vault._mac())
        box.vault_path.write_text(json.dumps(vault.meta))
        old = Vault.load(box.vault_path)
        old.unlock_password(PASSWORD)
        self.assertFalse(old.tampered)
        again = storage.Container(box.mountpoint)
        again.mount(old)
        old.save()
        again.record_generation(old)
        again.unmount()
        self.assertIs(json.loads(box.vault_path.read_text())["recorded"], True)

    def test_only_the_first_mount_of_a_new_volume_has_no_record_to_read(self):
        box, vault = self.new_container()
        box.mount(vault)
        (box.mountpoint / storage.STATE_DIR / "state.json").unlink()
        box.unmount()
        with self.assertRaises(storage.StorageError) as ctx:
            box.mount(vault)  # the same object, a second time
        self.assertEqual(ctx.exception.code, "record-missing")

    def test_hiding_the_encrypted_files_does_not_make_the_volume_new(self):
        # Delta review: gocryptfs leaves out of a listing the names it cannot decrypt, so whoever can write the
        # encrypted files can make a used volume look empty. That is not a volume just made: still refused.
        box, vault = self.new_container()
        box.mount(vault)
        (box.mountpoint / "prefs.js").write_text("user_pref('x', 1);")
        box.unmount()
        aside = self.tmp / "aside"
        aside.mkdir()
        for entry in box.cipher.iterdir():
            if entry.name not in ("gocryptfs.conf", "gocryptfs.diriv"):
                entry.rename(aside / entry.name)
        with self.assertRaises(storage.StorageError) as ctx:
            storage.Container(box.mountpoint).mount(vault)
        self.assertEqual(ctx.exception.code, "record-missing")
        self.assertFalse(box.mounted())

    def test_encrypt_existing_profile(self):
        plain = self.tmp / "old"
        plain.mkdir()
        (plain / "places.sqlite").write_text(MARKER)
        (plain / "sub").mkdir()
        (plain / "sub" / "x.json").write_text("{}")
        box = storage.Container(plain)
        box.root.mkdir(mode=0o700)
        vault = Vault.create(box.vault_path)
        vault.add_password(PASSWORD, FAST)
        storage.encrypt_existing(plain, vault)  # saves the key file itself (#411)
        self.assertEqual(list(plain.iterdir()), [])
        self.assertFalse((self.tmp / "old.plaintext-migrating").exists())
        self.assertFalse(contains(box.root, MARKER.encode()))
        box.mount(vault)
        self.assertEqual((plain / "places.sqlite").read_text(), MARKER)
        self.assertTrue((plain / "sub" / "x.json").exists())
        box.unmount()

    def test_failed_migration_restores_the_original(self):
        plain = self.tmp / "keep"
        plain.mkdir()
        (plain / "places.sqlite").write_text("data")
        box = storage.Container(plain)
        box.root.mkdir(mode=0o700)
        vault = Vault.create(box.vault_path)
        vault.add_password(PASSWORD, FAST)
        with mock.patch.object(storage.shutil, "copy2", side_effect=OSError("disk full")), self.assertRaises(OSError):
            storage.encrypt_existing(plain, vault)
        self.assertEqual((plain / "places.sqlite").read_text(), "data")
        self.assertFalse(box.root.exists())
        self.assertEqual(storage.mounted_paths() & {str(plain)}, set())

    def test_a_profile_with_a_file_system_mounted_inside_it_is_not_protected(self):
        # #991: encrypt_existing() refused a mount at P or P.vault itself, not one at a folder inside P. Its rename moved
        # that mount along to P.plaintext-migrating, the copy read the mount's files into the volume, and the staged
        # folder's deletion removed them through it, before it failed on the mount point. Refused now from the same
        # strict read, before anything is made: P, its files and the mount's are as they were, nothing is staged and no
        # record or key file is written.
        plain = self.tmp / "mounted-inside"
        plain.mkdir()
        (plain / "places.sqlite").write_text(MARKER)
        kept = self.mount_other(plain / "sub")
        box = storage.Container(plain)
        vault = Vault.create(box.vault_path)
        vault.add_password(PASSWORD, FAST)
        with self.assertRaises(storage.StorageError) as ctx:
            storage.encrypt_existing(plain, vault)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertIn("inside the profile's folder", str(ctx.exception))
        self.assertEqual(kept.read_text(), MARKER)
        self.assertEqual((plain / "places.sqlite").read_text(), MARKER)
        self.assertFalse((self.tmp / "mounted-inside.plaintext-migrating").exists())
        self.assertFalse(box.root.exists())
        self.assertIsNone(storage._migration_id(plain))

    def test_a_protection_copies_nothing_through_a_file_system_mounted_in_the_staged_folder_after_its_look(self):
        # #991: the strict look before the rename refuses a file system mounted inside P, but one mounted in the staged
        # folder after it (here as soon as the volume is mounted, before the copy) was read by path: its files went
        # into the volume in place of the ones it covers, the receipt was published, and once it was unmounted the
        # next use finished the protection and deleted the covered originals, which the volume never had. The copy
        # goes through handles now and refuses that mount before the receipt: the protection is undone, the mount and
        # the files it covers are kept, and nothing of the mount is in the profile.
        # Twice: with a file on that mount, and with a link alone there, which only the folder's own mount id refuses.
        real_mount = storage.Container.mount
        for number, link_alone in enumerate((False, True)):
            with self.subTest(link_alone=link_alone):
                plain = self.tmp / f"mounted-later-{number}"
                plain.mkdir()
                (plain / "places.sqlite").write_text(MARKER)
                (plain / "sub").mkdir()
                (plain / "sub" / "under.txt").write_text("the only copy")
                staging = plain.with_name(plain.name + ".plaintext-migrating")
                box = storage.Container(plain)
                vault = Vault.create(box.vault_path)
                vault.add_password(PASSWORD, FAST)
                late: list = []

                def mount(container, *args, _late=late, _staging=staging, _number=number, _alone=link_alone, **kwargs):
                    done = real_mount(container, *args, **kwargs)
                    if not _late:
                        _late.append(self.mount_other(_staging / "sub", f"mounted-later-other-{_number}", nonempty=True))
                        if _alone:
                            _late[0].unlink()
                            os.symlink("elsewhere", _staging / "sub" / "link")
                    return done

                with mock.patch.object(storage.Container, "mount", mount), self.assertRaises(storage.StorageError) as ctx:
                    storage.encrypt_existing(plain, vault)
                self.assertEqual(ctx.exception.code, "storage-failed", str(ctx.exception))
                self.assertFalse((box.root / storage.MIGRATED).exists())  # refused before the receipt: undone, not finished
                self.assertIn("nothing on it is copied", str(ctx.exception))
                self.assertFalse(staging.exists())
                self.assertFalse(box.root.exists())
                on_mount = plain / "sub" / ("link" if link_alone else "kept.txt")  # moved back along with its folder
                self.assertTrue(os.path.lexists(on_mount))
                unmount_under(plain / "sub", storage.mounted_paths())
                self.assertEqual(storage.recover_interrupted(plain), None)
                self.assertEqual((plain / "sub" / "under.txt").read_text(), "the only copy")
                self.assertEqual((plain / "places.sqlite").read_text(), MARKER)
                self.assertFalse(os.path.lexists(on_mount))

    def test_a_protection_copies_links_modes_times_and_attributes_as_before(self):
        # #991: the copy into the volume goes through handles now, not shutil.copytree and shutil.copy2 by path. What
        # they kept is still kept: a link as a link (not followed), a folder's and a file's mode and modification time,
        # and a file's extended attribute.
        plain = self.tmp / "kept-as-is"
        plain.mkdir()
        (plain / "places.sqlite").write_text(MARKER)
        (plain / "storage" / "default").mkdir(parents=True)
        (plain / "storage" / "default" / "site.txt").write_text("site")
        os.symlink("places.sqlite", plain / "lock")
        os.symlink("../../places.sqlite", plain / "storage" / "default" / "link")
        os.chmod(plain / "places.sqlite", 0o640)
        os.utime(plain / "places.sqlite", ns=(1_000_000_000, 2_000_000_000))
        os.utime(plain / "storage", ns=(3_000_000_000, 4_000_000_000))
        attribute = True
        try:
            os.setxattr(plain / "places.sqlite", "user.nulavio.test", b"kept")
        except OSError:
            attribute = False  # a temporary folder on a file system without user attributes (tmpfs before Linux 6.6)
        os.chmod(plain / "storage" / "default", 0o500)
        box = storage.Container(plain)
        vault = Vault.create(box.vault_path)
        vault.add_password(PASSWORD, FAST)
        storage.encrypt_existing(plain, vault)
        box.mount(vault)
        self.addCleanup(lambda: box.mounted() and box.unmount())
        self.assertEqual(os.readlink(plain / "lock"), "places.sqlite")
        self.assertEqual(os.readlink(plain / "storage" / "default" / "link"), "../../places.sqlite")
        self.assertEqual((plain / "storage" / "default" / "site.txt").read_text(), "site")
        self.assertEqual(mode(plain / "places.sqlite"), 0o640)
        self.assertEqual(mode(plain / "storage" / "default"), 0o500)
        self.assertEqual(os.stat(plain / "places.sqlite").st_mtime_ns, 2_000_000_000)
        self.assertEqual(os.stat(plain / "storage").st_mtime_ns, 4_000_000_000)
        if attribute:
            self.assertEqual(os.getxattr(plain / "places.sqlite", "user.nulavio.test"), b"kept")
        os.chmod(plain / "storage" / "default", 0o700)

    def test_nulavio_vault_encrypt_names_the_file_system_mounted_inside_the_profile(self):
        # #991 review: the refusal above reached `nulavio vault encrypt` as "storage-failed" alone, whose words ("the
        # profile's encrypted storage could not be opened or checked") are about storage a plain profile does not have
        # yet and named neither the mount nor its folder. They name the mount point now, in one line, with the step
        # that is safe before anything is moved: unmount it, then try again. The code stays "storage-failed".
        prof = profile.create("mounted-words")
        (prof.path / "places.sqlite").write_text(MARKER)
        kept = self.mount_other(prof.path / "sub")
        mount = os.path.realpath(kept.parent)
        real_code = Vault.add_recovery_code
        stderr, stdout = io.StringIO(), io.StringIO()
        args = argparse.Namespace(
            vault_cmd="encrypt", name=prof.name, path=None, no_password=True, password_stdin=False, keyring=True
        )
        with (
            mock.patch.object(vault_cli, "keyring", return_value=MemoryKeyring()),
            mock.patch.object(Vault, "add_recovery_code", autospec=True, side_effect=lambda v, p=None: real_code(v, FAST)),
            mock.patch.object(vault_cli, "no_core_dumps"),  # this test process, not a `nulavio vault` one
            contextlib.redirect_stderr(stderr),
            contextlib.redirect_stdout(stdout),
        ):
            code = vault_cli.cmd(args)
        quoted = profile.shell_quoted(Path(mount))  # as bash reads it back, in one line (#1140)
        said = vault_cli.MOUNTED_IN_PROFILE_WORDS.format(mount=quoted)
        self.assertEqual((code, stdout.getvalue()), (1, ""))
        self.assertEqual(stderr.getvalue(), f"nulavio: {said}\n")
        self.assertIn(f"is mounted at {quoted}, a folder inside the profile's folder", said)
        self.assertIn(f"unmount {quoted} first, then try again", said)
        self.assertNotIn(vault_cli.MESSAGES["storage-failed"], stderr.getvalue())
        self.assertEqual(kept.read_text(), MARKER)
        self.assertEqual((prof.path / "places.sqlite").read_text(), MARKER)
        self.assertFalse(prof.path.with_name(prof.path.name + ".plaintext-migrating").exists())
        self.assertFalse(storage.Container(prof.path).vault_path.exists())
        with self.assertRaises(storage.MountedInProfile) as ctx:
            storage._start_migration(prof.path, storage.Container(prof.path).root)
        self.assertEqual((ctx.exception.code, ctx.exception.mount), ("storage-failed", mount))


def mode(path: Path) -> int:
    return os.stat(path).st_mode & 0o777


class VaultFolderTest(StorageCase):
    """P.vault is checked before anything in it is read, locked, mounted or written: a folder of this user's, not a
    link, at most 0700; and the state lock is a private regular file with no other name (#841, I9)."""

    def assert_refused(self, call):
        with self.assertRaises(storage.StorageError) as ctx:
            call()
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertIsInstance(ctx.exception, paths.UnsafePathError)  # what `nulavio` and the phone request refuse

    def test_a_vault_folder_that_is_a_link_to_another_profiles_is_refused(self):
        # Both profiles take the same password: before the check, an unlock of a opened b's volume at a's folder.
        prof_a, _ = self.encrypted_profile("a")
        prof_b, _ = self.encrypted_profile("b")
        box_a, box_b = storage.Container(prof_a.path), storage.Container(prof_b.path)
        os.rename(box_a.root, self.tmp / "a.vault-aside")
        os.symlink(box_b.root, box_a.root)
        lock_b = os.stat(box_b.root / "state.lock")
        self.assert_refused(box_a.load_vault)
        self.assert_refused(lambda: profiles.unlock(prof_a, password=PASSWORD))
        self.assertFalse(box_a.mounted())
        self.assertFalse(box_b.mounted())
        self.assertEqual(os.stat(prof_a.path).st_mode & 0o777, 0o500)

        def take_state_lock():
            with box_a._state_lock(wait=0):
                self.fail("the state lock was had through the link")

        self.assert_refused(take_state_lock)
        # The phone request's record and its lock are not written through the link either.
        names_b = sorted(p.name for p in box_b.root.iterdir())
        with self.assertRaises(paths.UnsafePathError):
            phone_session.claim_request(box_a, "a-session")
        self.assertFalse(phone_session.is_replaced(box_a, "a-session"))
        self.assertFalse(phone_session.is_current_request(box_a, "a-session"))
        record_b = phone_session.request_record(box_b)
        self.assertFalse(record_b.exists())
        self.assertFalse(record_b.with_name(record_b.name + ".lock").exists())
        self.assertEqual(sorted(p.name for p in box_b.root.iterdir()), names_b)
        self.assertEqual(os.stat(box_b.root / "state.lock"), lock_b)  # b's own files as they were
        # The helper's answer and `nulavio vault` say so, with nothing opened.
        answer = self.nulavio("vault", "api", stdin=json.dumps({"op": "unlock", "path": str(prof_a.path),
                                                               "method": "password", "secret": PASSWORD}))  # fmt: skip
        self.assertEqual(json.loads(answer.stdout), {"error": "storage-failed"}, answer.stderr)
        self.assertNotEqual(self.nulavio("vault", "status", "a").returncode, 0)
        self.assertFalse(box_b.mounted())
        profiles.unlock(prof_b, password=PASSWORD).lock()  # b itself opens as before
        profiles.lock(prof_b)

    def test_a_vault_folder_that_is_not_a_folder_is_refused(self):
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        os.rename(box.root, self.tmp / "work.vault-aside")
        for kind in ("dangling link", "file"):
            with self.subTest(kind):
                if kind == "file":
                    box.root.unlink()
                    box.root.write_text("{}")
                else:
                    os.symlink(self.tmp / "nowhere", box.root)
                self.assert_refused(box.load_vault)

                def take_state_lock():
                    with box._state_lock(wait=0):
                        self.fail("the state lock was had")

                self.assert_refused(take_state_lock)
                self.assertFalse((self.tmp / "nowhere").exists())  # nothing made through the link

    def test_a_vault_folder_of_another_user_is_refused(self):
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        with mock.patch("os.getuid", return_value=os.getuid() + 1):
            self.assert_refused(box.load_vault)

    def test_a_vault_folder_with_a_broader_mode_is_made_private_before_use(self):
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        os.chmod(box.root, 0o755)  # a backup put back by hand
        box.load_vault()
        self.assertEqual(os.stat(box.root).st_mode & 0o7777, 0o700)
        os.chmod(box.root, 0o2750)
        profiles.unlock(prof, password=PASSWORD).lock()
        self.assertEqual(os.stat(box.root).st_mode & 0o7777, 0o700)
        profiles.lock(prof)

    def test_the_state_lock_is_made_private_and_one_shared_with_another_file_is_refused(self):
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        lock = box.root / "state.lock"
        os.chmod(lock, 0o644)  # put back from a backup with a broader mode
        profiles.unlock(prof, password=PASSWORD).lock()
        self.assertEqual(os.stat(lock).st_mode & 0o7777, 0o600)
        profiles.lock(prof)
        # One with another name (a hard link) is refused, and the other file keeps its mode.
        outside = self.tmp / "outside"
        outside.write_text("someone else's file")
        os.chmod(outside, 0o644)
        lock.unlink()
        os.link(outside, lock)
        self.assert_refused(lambda: profiles.unlock(prof, password=PASSWORD))
        self.assertFalse(box.mounted())
        self.assertEqual(os.stat(outside).st_mode & 0o7777, 0o644)
        # Nor a FIFO.
        lock.unlink()
        os.mkfifo(lock, 0o600)
        self.assert_refused(lambda: profiles.unlock(prof, password=PASSWORD))
        self.assertFalse(box.mounted())
        lock.unlink()
        profiles.unlock(prof, password=PASSWORD).lock()  # a new one is made, private
        self.assertEqual(os.stat(lock).st_mode & 0o7777, 0o600)
        profiles.lock(prof)

    # -- the #952 review, round 1 --------------------------------------------------------------------------------

    def test_an_interrupted_migration_is_not_settled_through_a_link(self):
        # A profile whose protection stopped before its copy was whole, with its P.vault a link to another
        # profile's folder where a finished copy's marker sits: that marker is not this profile's.
        prof_b, _ = self.encrypted_profile("b")
        box_b = storage.Container(prof_b.path)
        (box_b.root / storage.MIGRATED).write_text("")
        path_a = prof_b.path.with_name("a")
        staging = path_a.with_name("a.plaintext-migrating")
        staging.mkdir(mode=0o700)
        (staging / "prefs.js").write_text("the only copy of a's files")
        os.symlink(box_b.root, storage.Container(path_a).root)
        self.assert_refused(lambda: storage.recover_interrupted(path_a))
        self.assertEqual((staging / "prefs.js").read_text(), "the only copy of a's files")
        self.assertTrue((box_b.root / storage.MIGRATED).exists())

    def _failing_repair(self, name: str):
        """os.chmod and os.fchmod that refuse to change `name` (a file system or a policy that does), and only it."""
        real_chmod, real_fchmod = os.chmod, os.fchmod

        def target(handle) -> str:
            return os.readlink(f"/proc/self/fd/{handle}") if isinstance(handle, int) else os.path.realpath(handle)

        def chmod(where, *args, **kwargs):
            if target(where).endswith(name):
                raise PermissionError("not here")
            return real_chmod(where, *args, **kwargs)

        def fchmod(fd, *args, **kwargs):
            if target(fd).endswith(name):
                raise PermissionError("not here")
            return real_fchmod(fd, *args, **kwargs)

        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(storage.os, "chmod", chmod))
        stack.enter_context(mock.patch.object(storage.os, "fchmod", fchmod))
        return stack

    def test_a_state_lock_that_cannot_be_made_private_still_lets_the_profile_lock(self):
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        os.chmod(box.root / "state.lock", 0o644)
        with self._failing_repair("state.lock"):

            def take_state_lock():
                with box._state_lock(wait=0):
                    self.fail("the state lock was had")

            with self.assertRaises(storage.StorageError) as ctx:
                take_state_lock()
            self.assertEqual(ctx.exception.code, "storage-failed")
            # A bare folder left writable is made read-only again without the lock.
            os.chmod(prof.path, 0o700)
            box._lock_bare_unless_busy()
            self.assertEqual(mode(prof.path), 0o500)
        # An open profile whose engine has gone is locked without the lock, not left open.
        profiles.unlock(prof, password=PASSWORD).lock()
        self.assertTrue(box.mounted())
        engine = profiles._Engine(prof, box, grace=5.0)
        with self._failing_repair("state.lock"):
            self.assertEqual(profiles._unmount_unless_taken(box, prof, engine, wait=5.0)[0], "locked")
        self.assertFalse(box.mounted())
        self.assertEqual(mode(prof.path), 0o500)

    @unittest.skipIf(os.geteuid() == 0, "root reads every folder")
    def test_a_vault_folder_the_user_cannot_list_is_repaired_not_refused(self):
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        os.chmod(box.root, 0o350)  # put back by hand: its files reached by name, not listed
        box.load_vault()
        self.assertEqual(os.stat(box.root).st_mode & 0o7777, 0o700)

    @unittest.skipIf(os.geteuid() == 0, "root writes every file")
    def test_a_read_only_state_lock_is_made_private_not_refused(self):
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        lock = box.root / "state.lock"
        os.chmod(lock, 0o444)
        profiles.unlock(prof, password=PASSWORD).lock()
        self.assertEqual(os.stat(lock).st_mode & 0o7777, 0o600)
        profiles.lock(prof)

    def test_a_refused_log_folder_does_not_undo_a_repair(self):
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        state = paths.state_home()
        aside = self.tmp / "state-aside"
        os.rename(state, aside)
        os.symlink(aside, state)  # the launcher's own state folder a link: logging refuses it
        before = sorted(os.listdir(aside))
        os.chmod(box.root, 0o755)
        box.load_vault()
        self.assertEqual(os.stat(box.root).st_mode & 0o7777, 0o700)
        self.assertEqual(sorted(os.listdir(aside)), before)  # nothing logged through the link

    # -- the #952 review, round 2 --------------------------------------------------------------------------------

    def test_a_refused_state_lock_still_lets_a_profile_with_new_key_leftovers_lock(self):
        # What an undone new key could not remove yet sits in rekey/, and the state lock cannot be had (a hard link
        # put back from a backup): the lock request and the watcher still close the open profile.
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        left = box.root / storage.REKEY / "new"
        left.mkdir(parents=True)
        (left / "left-behind").write_text("x")
        lock = box.root / "state.lock"
        outside = self.tmp / "outside"
        outside.write_text("someone else's file")
        for after_exit in (False, True):
            with self.subTest(after_exit=after_exit):
                lock.unlink(missing_ok=True)
                profiles.unlock(prof, password=PASSWORD).lock()
                self.assertTrue(box.mounted())
                lock.unlink()
                os.link(outside, lock)
                profiles.lock(prof, after_exit=after_exit)
                self.assertFalse(box.mounted())
                self.assertEqual(mode(prof.path), 0o500)
                self.assertTrue((left / "left-behind").exists())  # left for a recovery under a lock that can be had
        lock.unlink()
        (left / "left-behind").unlink()
        self.assertEqual(storage.recover_rekey(prof.path), "undone")

    @unittest.skipIf(os.geteuid() == 0, "root looks into every folder")
    def test_a_vault_folder_put_back_without_search_permission_is_repaired_before_its_files_are_looked_up(self):
        # 0644 on a folder: nothing in it can be reached by name until it is made 0700. Python 3.14 reports such
        # files as missing (the profile as not protected), earlier versions raise PermissionError.
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        os.chmod(box.root, 0o644)
        self.assertTrue(profiles.status(prof)["encrypted"])
        self.assertEqual(os.stat(box.root).st_mode & 0o7777, 0o700)
        # Protecting an existing profile whose empty P.vault was put back so.
        plain = self.tmp / "old"
        plain.mkdir()
        (plain / "prefs.js").write_text(MARKER)
        fresh = storage.Container(plain)
        fresh.root.mkdir()
        vault = Vault.create(fresh.vault_path)
        vault.add_password(PASSWORD, FAST)
        os.chmod(fresh.root, 0o644)  # after Vault.create, whose own look for the key file would meet it first
        storage.encrypt_existing(plain, vault)
        self.assertEqual(os.stat(fresh.root).st_mode & 0o7777, 0o700)
        self.assertTrue(fresh.exists())

    def test_the_new_key_check_is_refused_through_a_link(self):
        # Through a link to another profile's folder, "what a new key needs" would be that profile's.
        prof_a, _ = self.encrypted_profile("a")
        prof_b, _ = self.encrypted_profile("b")
        box_a = storage.Container(prof_a.path)
        os.rename(box_a.root, self.tmp / "a.vault-aside")
        os.symlink(storage.Container(prof_b.path).root, box_a.root)
        self.assert_refused(lambda: vault_cli.api_request({"op": "rekey-check", "path": str(prof_a.path)}))
        self.assert_refused(lambda: storage.rekey_space(box_a))

    # -- the #952 review, round 3 --------------------------------------------------------------------------------

    def _unusable_state_lock(self, box: storage.Container) -> None:
        lock = box.root / "state.lock"
        lock.unlink(missing_ok=True)
        lock.mkdir()  # a folder put back where the lock file goes: the state lock cannot be had

    def test_forget_deletes_nothing_while_an_interrupted_new_key_is_not_settled(self):
        # What a new key left in rekey/ (a copy may still be mounted there), and the state lock refused: on main the
        # recovery's refusal stopped the deletion; it still stops before anything is removed.
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        left = box.root / storage.REKEY / "new"
        left.mkdir(parents=True)
        (left / "left-behind").write_text("x")
        self._unusable_state_lock(box)
        with self.assertRaises(VaultError) as ctx:
            vault_cli.api_request({"op": "forget", "path": str(prof.path)})
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertTrue(box.vault_path.exists())
        self.assertTrue(box.exists())
        self.assertTrue((left / "left-behind").exists())

    def _mounted_with_a_locked_folder(self, at: Path, name: str) -> tuple[Path, Path]:
        """A real file system mounted at `at` (mount_other), with a file and a 0500 folder of its own: what a deletion
        by path walked, made writable and deleted through (#991)."""
        kept = self.mount_other(at, name)
        locked = kept.parent / "locked"
        locked.mkdir()
        (locked / "inside.txt").write_text(MARKER)
        os.chmod(locked, 0o500)
        return kept, locked

    def _still_mounted(self, at: Path, kept: Path, locked: Path) -> None:
        self.assertIn(os.path.realpath(at), storage.mounted_paths())
        self.assertEqual(kept.read_text(), MARKER)
        self.assertEqual(mode(locked), 0o500)
        self.assertEqual((locked / "inside.txt").read_text(), MARKER)

    def test_forget_deletes_nothing_through_a_file_system_mounted_in_the_vault_folder(self):
        # #991: the helper's `forget` made every folder in P.vault writable by path and deleted it with shutil.rmtree,
        # through a file system mounted there (another of the user's, a maintenance mount left behind). It is refused
        # now before anything is deleted: the key file, the volume and the mount are as they were. With a code of its
        # own, "vault-folder-mounted", which the helper answers as it is and Settings says as err_vault_folder_mounted
        # (unmount it, then delete again); "busy" was said as "try again in a moment", which no wait fixes.
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        kept, locked = self._mounted_with_a_locked_folder(box.root / "extra", "forget-other")
        with self.assertRaises(VaultError) as ctx:
            vault_cli.api_request({"op": "forget", "path": str(prof.path)})
        self.assertEqual(ctx.exception.code, "vault-folder-mounted", str(ctx.exception))
        self.assertEqual(self._helper_answer({"op": "forget", "path": str(prof.path)}), {"error": "vault-folder-mounted"})
        self._still_mounted(box.root / "extra", kept, locked)
        self.assertTrue(box.vault_path.exists())
        self.assertTrue(box.exists())
        unmount_under(box.root / "extra", storage.mounted_paths())  # as the words say: unmounted, and deleted again
        self.assertEqual(self._helper_answer({"op": "forget", "path": str(prof.path)}), {"forgotten": True})
        self.assertFalse(box.root.exists())

    def _helper_answer(self, request: dict) -> dict:
        """The helper's answer to `request` (`vault api`, _api), as the Shell reads it: JSON on standard output."""
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(request))), contextlib.redirect_stdout(out):
            self.assertEqual(vault_cli._api(argparse.Namespace()), 0)
        return json.loads(out.getvalue())

    def test_forget_answers_another_busy_as_busy_not_the_vault_folders_code(self):
        # "vault-folder-mounted" is for a mount at or in P.vault only: a "busy" from the profile's own look before it
        # (profiles.container(), which settles what was interrupted under the state lock; stood in for here) is still
        # "busy", and still said as err_busy.
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        with mock.patch.object(vault_cli.profiles, "container", side_effect=storage.StorageError("busy", "held")):
            self.assertEqual(self._helper_answer({"op": "forget", "path": str(prof.path)}), {"error": "busy"})
        self.assertTrue(box.vault_path.exists())

    def test_forget_deletes_nothing_through_a_file_system_mounted_in_the_vault_folder_after_its_look(self):
        # #991: one mounted in P.vault after forget's look is not deleted through either: the deletion goes through
        # handles, each folder on the mount of P.vault's parent (_remove_tree), and stops with "busy", the mount kept.
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        late: list = []

        def mounted_paths(**kwargs):
            seen = storage.mounted_paths(**kwargs)
            if not late:
                late.append(self._mounted_with_a_locked_folder(box.root / "extra", "forget-late"))
            return seen

        with mock.patch.object(vault_cli, "mounted_paths", mounted_paths), self.assertRaises(VaultError) as ctx:
            vault_cli.api_request({"op": "forget", "path": str(prof.path)})
        self.assertEqual(ctx.exception.code, "busy", str(ctx.exception))
        self.assertIn("it is kept", str(ctx.exception))
        self._still_mounted(box.root / "extra", *late[0])
        # Asked again with it still there, forget meets it at its look and names it ("vault-folder-mounted").
        self.assertEqual(self._helper_answer({"op": "forget", "path": str(prof.path)}), {"error": "vault-folder-mounted"})
        self._still_mounted(box.root / "extra", *late[0])
        unmount_under(box.root / "extra", storage.mounted_paths())  # once it is gone, forget is asked again and done
        self.assertEqual(vault_cli.api_request({"op": "forget", "path": str(prof.path)}), {"forgotten": True})
        self.assertFalse(box.root.exists())

    def test_an_open_profile_with_a_protection_left_is_still_locked_when_its_vault_folder_is_refused(self):
        # A protection stopped after its volume was mounted for the copy, and P.vault refused (put back 0755 on a
        # file system that refuses the repair): the lock request and the watcher still close the volume, and the
        # copy in staging stays as it is.
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        staging = prof.path.with_name(prof.path.name + ".plaintext-migrating")
        for after_exit in (False, True):
            with self.subTest(after_exit=after_exit):
                profiles.unlock(prof, password=PASSWORD).lock()
                self.assertTrue(box.mounted())
                staging.mkdir(mode=0o700, exist_ok=True)
                (staging / "prefs.js").write_text("the only copy")
                os.chmod(box.root, 0o755)
                with self._failing_repair(box.root.name):
                    profiles.lock(prof, after_exit=after_exit)
                self.assertFalse(box.mounted())
                self.assertEqual(mode(prof.path), 0o500)
                self.assertEqual((staging / "prefs.js").read_text(), "the only copy")
                os.chmod(box.root, 0o700)
                shutil.rmtree(staging)

    def test_the_new_key_check_measures_no_volume_that_is_not_in_place(self):
        # A switch stopped after the old volume was moved aside, with the state lock refused so that it is not
        # finished: the check says the new key did not finish, not "0 bytes, enough space".
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        (box.root / storage.REKEY).mkdir()
        (box.root / storage.REKEY / storage.REKEY_COMPLETE).write_text("")
        os.rename(box.cipher, box.root / "cipher.old")
        self._unusable_state_lock(box)
        with self.assertRaises(storage.StorageError) as ctx:
            vault_cli.api_request({"op": "rekey-check", "path": str(prof.path)})
        self.assertEqual(ctx.exception.code, "rekey-unfinished")

    def test_a_log_file_that_is_a_fifo_does_not_hold_up_a_lock(self):
        # The repair of P.vault is logged before the volume is unmounted: a FIFO nobody reads in the log's place
        # must not keep the lock request waiting with the profile open.
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        profiles.unlock(prof, password=PASSWORD).lock()
        os.chmod(box.root, 0o755)
        target = log.log_path()
        target.unlink(missing_ok=True)
        os.mkfifo(target, 0o600)
        locker = threading.Thread(target=profiles.lock, args=(prof,), daemon=True)
        locker.start()
        locker.join(30)
        if locker.is_alive():  # let it go, so that the clean-up can unmount
            os.close(os.open(target, os.O_RDONLY | os.O_NONBLOCK))
            locker.join(30)
            self.fail("the lock waited on the log")
        self.assertFalse(box.mounted())
        # With a reader there, nothing is written into it either.
        reader = os.open(target, os.O_RDONLY | os.O_NONBLOCK)
        try:
            log.event("vault.test")
            self.assertEqual(os.read(reader, 100), b"")  # no writer left, and nothing was written
        finally:
            os.close(reader)

    # -- the #952 review, round 4 --------------------------------------------------------------------------------

    def test_a_protection_left_with_its_vault_folder_refused_is_not_read_as_a_plain_profile(self):
        # A protection stopped with the profile's files in staging, and P.vault put back as a file or a dangling link:
        # `nulavio run` asks is_encrypted() first, and it refuses. It never reads the profile as plain and empty, with
        # the person's files left in staging; only a lock request and the watcher go on (the round-3 test above).
        for kind in ("file", "dangling-link"):
            with self.subTest(kind=kind):
                prof = profile.get(f"plain-{kind}")
                paths.ensure_private_dir(paths.profiles_root())
                prof.path.mkdir(mode=0o700)
                staging = prof.path.with_name(prof.path.name + ".plaintext-migrating")
                staging.mkdir(mode=0o700)
                (staging / "prefs.js").write_text("the only copy")
                root = storage.Container(prof.path).root
                if kind == "file":
                    root.write_text("")
                else:
                    os.symlink(self.tmp / "nowhere", root)
                self.assert_refused(lambda prof=prof: profiles.is_encrypted(prof))
                self.assert_refused(lambda prof=prof: profiles.container(prof))
                self.assertEqual((staging / "prefs.js").read_text(), "the only copy")
                self.assertEqual(list(prof.path.iterdir()), [])

    # -- #954: a P.vault that is a link or not a folder ----------------------------------------------------------

    def _broken_vault_folder(self, prof: profile.Profile, kind: str) -> None:
        root = storage.Container(prof.path).root
        if kind == "file":
            root.write_text("{}")
        else:
            os.symlink(self.tmp / "nowhere", root)

    def test_a_vault_folder_that_is_a_dangling_link_or_a_file_is_refused_not_read_as_a_plain_profile(self):
        # A broken restore, not a profile that is not protected: status, is_encrypted and `nulavio run` refuse it with
        # the Vault's message, and nothing is written into P. A profile with no P.vault at all stays a plain one, and
        # the other profiles are still listed.
        env = self.fake_engine()
        self.stop_file.touch()  # the stand-in engine, were it started, would write into P and exit at once
        other = profile.create("other")
        self.encrypted_profile("locked")
        for kind in ("dangling-link", "file"):
            with self.subTest(kind=kind):
                prof = profile.get(f"broken-{kind}")
                prof.path.mkdir(mode=0o700)
                (prof.path / "prefs.js").write_text("the person's own")
                self._broken_vault_folder(prof, kind)
                before = sorted(p.name for p in prof.path.iterdir())
                self.assert_refused(lambda prof=prof: profiles.status(prof))
                self.assert_refused(lambda prof=prof: profiles.is_encrypted(prof))
                run = self.nulavio("run", "--profile", prof.name, env=env)
                self.assertNotEqual(run.returncode, 0, run.stdout)
                self.assertIn(vault_cli.MESSAGES["storage-failed"], run.stderr)
                self.assertEqual(sorted(p.name for p in prof.path.iterdir()), before)  # no user.js, no engine
                self.assertEqual((prof.path / "prefs.js").read_text(), "the person's own")
                self.assertFalse((self.tmp / "nowhere").exists())
                # The helper's answer says so too.
                answer = self.nulavio("vault", "api", stdin=json.dumps({"op": "status", "path": str(prof.path)}))
                self.assertEqual(json.loads(answer.stdout), {"error": "storage-failed"}, answer.stderr)
        self.assertFalse(profiles.status(other)["encrypted"])
        self.assertFalse(profiles.is_encrypted(other))
        listed = self.nulavio("vault", "status", "--json")
        self.assertEqual(listed.returncode, 1, listed.stderr)
        items = {item["profile"]: item for item in json.loads(listed.stdout)}
        self.assertEqual(items["broken-dangling-link"], {"profile": "broken-dangling-link", "error": "storage-failed"})
        self.assertEqual(items["broken-file"], {"profile": "broken-file", "error": "storage-failed"})
        self.assertFalse(items["other"]["encrypted"])
        self.assertTrue(items["locked"]["encrypted"] and items["locked"]["locked"])
        text = self.nulavio("vault", "status")
        self.assertRegex(text.stdout, r"(?m)^other +not encrypted$")
        self.assertRegex(text.stdout, r"(?m)^locked +locked ")
        self.assertIn(vault_cli.MESSAGES["storage-failed"], text.stdout)
        names = self.nulavio("profile", "list")
        for name in ("other", "locked", "broken-dangling-link", "broken-file"):
            self.assertRegex(names.stdout, rf"(?m)^{name} ")

    @staticmethod
    def _exists_as_on_python_3_12(path: Path, *, follow_symlinks: bool = True) -> bool:
        """Path.exists() before Python 3.14: an error other than "not there" (EACCES) is raised, not read as False."""
        try:
            path.stat(follow_symlinks=follow_symlinks)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP):
                return False
            raise
        except ValueError:
            return False
        return True

    @unittest.skipIf(os.geteuid() == 0, "root looks into every folder")
    def test_a_lock_still_closes_an_open_profile_whose_vault_folder_is_a_link_to_a_folder_it_cannot_search(self):
        # The round-3 point of #952 kept on #954: with P.vault refused, an interrupted new key is not looked for
        # through it (on Python 3.11 to 3.13 the look raised PermissionError there and the lock stopped, the profile
        # left open); the lock request and the watcher unmount it.
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        aside = self.tmp / "work.vault-aside"
        unsearchable = self.tmp / "unsearchable"
        unsearchable.mkdir(mode=0o600)
        for after_exit in (False, True):
            with self.subTest(after_exit=after_exit):
                profiles.unlock(prof, password=PASSWORD).lock()
                self.assertTrue(box.mounted())
                os.rename(box.root, aside)
                os.symlink(unsearchable, box.root)
                try:
                    with mock.patch.object(Path, "exists", self._exists_as_on_python_3_12):
                        with self.assertRaises(PermissionError):  # what main met in recover_rekey()
                            (box.root / storage.REKEY).exists()
                        profiles.lock(prof, after_exit=after_exit)
                    self.assertFalse(box.mounted())
                    self.assertEqual(mode(prof.path), 0o500)
                finally:
                    box.root.unlink()
                    os.rename(aside, box.root)

    # -- #973: P.vault refused only at the settling's own look ----------------------------------------------------

    @staticmethod
    def _exists_as_on_python_3_14(path: Path, *, follow_symlinks: bool = True) -> bool:
        """Path.exists() on Python 3.14: any error of the look (EACCES too) reads as False."""
        try:
            path.stat(follow_symlinks=follow_symlinks)
        except (OSError, ValueError):
            return False
        return True

    @unittest.skipIf(os.geteuid() == 0, "root looks into every folder")
    def test_a_lock_still_closes_an_open_profile_whose_vault_folder_is_refused_at_the_settlings_second_look(self):
        # P.vault passes container()'s own look, and is made a link to a folder this user cannot search before
        # recover_interrupted() looks at it again, with a protection's copy left. That second refusal was only logged:
        # container() went on into recover_rekey(), which looked for an interrupted new key through the link. On
        # Python 3.11 to 3.13 that look raised PermissionError and the lock stopped before the unmount, the profile
        # left open; on 3.14 it read as nothing there. Now nothing is looked at through it, as after the first look.
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        aside = self.tmp / "work.vault-aside"
        unsearchable = self.tmp / "unsearchable"
        unsearchable.mkdir(mode=0o600)
        staging = prof.path.with_name(prof.path.name + ".plaintext-migrating")
        settle = storage.recover_interrupted
        refusals, looks, events, python_exists = [], [], [], []

        def swapped_then_settled(path, **kwargs):
            os.rename(box.root, aside)  # after container()'s own look, which it passed
            os.symlink(unsearchable, box.root)
            try:
                return settle(path, **kwargs)
            except storage.StorageError as exc:
                refusals.append(type(exc))
                raise

        def looked_at(path, *args, **kwargs):
            if refusals and (path == box.root or box.root in path.parents):
                looks.append(path.name)
            return python_exists[0](path, *args, **kwargs)

        for python, exists in (("3.12", self._exists_as_on_python_3_12), ("3.14", self._exists_as_on_python_3_14)):
            for after_exit in (False, True):
                with self.subTest(python=python, after_exit=after_exit):
                    profiles.unlock(prof, password=PASSWORD).lock()
                    self.assertTrue(box.mounted())
                    staging.mkdir(mode=0o700)
                    (staging / "prefs.js").write_text("the only copy")
                    for kept in (refusals, looks, events, python_exists):
                        kept.clear()
                    python_exists.append(exists)
                    try:
                        with (
                            mock.patch.object(profiles, "recover_interrupted", swapped_then_settled),
                            mock.patch.object(Path, "exists", looked_at),
                            mock.patch.object(log, "event", lambda name, **fields: events.append((name, fields))),
                        ):
                            profiles.lock(prof, after_exit=after_exit)
                        self.assertEqual(refusals, [storage.UnsafeVaultPath])  # refused at the second look
                        self.assertNotIn("vault.folder-refused", [name for name, _fields in events])  # not the first
                        self.assertIn(("vault.migration-not-settled", {"profile": "work", "code": "storage-failed"}), events)
                        self.assertEqual(looks, [])  # no new key looked for, nothing repaired, through the refused P.vault
                        self.assertFalse(box.mounted())
                        self.assertEqual(mode(prof.path), 0o500)
                        self.assertEqual((staging / "prefs.js").read_text(), "the only copy")
                    finally:
                        if box.root.is_symlink():
                            box.root.unlink()
                            os.rename(aside, box.root)
                        shutil.rmtree(staging)
                        profiles.lock(prof)  # left open by a lock that stopped

    def test_a_closing_request_still_settles_a_new_key_when_only_the_protections_copy_is_refused(self):
        # #973 stops a closing request only at a refused P.vault. A copy that is not a protection's, or an engine on
        # the profile, refuses the protection's settling and nothing in P.vault: an interrupted new key is still
        # settled and the bare folder still repaired, as before.
        prof, _ = self.encrypted_profile()
        staging = prof.path.with_name(prof.path.name + ".plaintext-migrating")
        refusals = {
            "staging-refused": storage.UnsafeStaging("a file", staging),
            "in-use": storage.EngineOnProfile(4242),
            "storage-failed": storage.UnsafeVaultPath("storage-failed", "work.vault: ELOOP"),
        }
        for code, refusal in refusals.items():
            with self.subTest(code=code):
                with (
                    mock.patch.object(profiles, "recover_interrupted", side_effect=refusal),
                    mock.patch.object(profiles, "recover_rekey", return_value=None) as rekey,
                    mock.patch.object(storage.Container, "secure_if_locked") as secure,
                    mock.patch.object(log, "event"),
                ):
                    profiles.container(prof, closing=True)
                    with self.assertRaises(type(refusal)):
                        profiles.container(prof)  # every other call refuses, as before
                settled = code != "storage-failed"
                self.assertEqual((rekey.called, secure.called), (settled, settled))

    def test_the_lock_on_exit_watcher_is_still_started_for_an_open_profile_whose_vault_folder_is_refused(self):
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        aside = self.tmp / "work.vault-aside"
        os.rename(box.root, aside)
        os.symlink(self.tmp / "nowhere", box.root)
        request = {"op": "lock-on-exit", "path": str(prof.path)}
        with mock.patch.object(vault_cli, "spawn_autolock") as spawn:
            self.assert_refused(lambda: vault_cli.api_request(request))  # closed: refused, nothing watched
            spawn.assert_not_called()
            box.root.unlink()
            os.rename(aside, box.root)
            profiles.unlock(prof, password=PASSWORD).lock()
            os.rename(box.root, aside)
            os.symlink(self.tmp / "nowhere", box.root)
            self.assertEqual(vault_cli.api_request(request), {"watching": True})  # open: closed once its engine exits
            spawn.assert_called_once()
        profiles.lock(prof)
        self.assertFalse(box.mounted())

    def test_a_protection_that_fails_leaves_no_computer_login_entry(self):
        # The round-3 point of #952 kept on #954: the keyring entry was stored before the protection was refused, and
        # stayed there on every try.
        keyring = MemoryKeyring()
        prof = profile.create("work")
        root = storage.Container(prof.path).root
        with mock.patch.object(vault_cli, "keyring", return_value=keyring):
            for kind in ("dangling-link", "file"):
                with self.subTest(kind=kind):
                    self._broken_vault_folder(prof, kind)
                    request = {"op": "encrypt", "path": str(prof.path), "password": PASSWORD, "keyring": True}
                    self.assert_refused(lambda request=request: vault_cli.api_request(request))
                    self.assertEqual(keyring.items, {})
                    root.unlink()
            # Any other failure of the protection takes the entry back too, for the helper and `nulavio vault encrypt`.
            failing = mock.patch.object(vault_cli, "encrypt_existing", side_effect=storage.StorageError("storage-failed"))
            with failing, self.assertRaises(storage.StorageError):
                vault_cli.api_request({"op": "encrypt", "path": str(prof.path), "keyring": True})
            self.assertEqual(keyring.items, {})
            args = argparse.Namespace(name="work", path=None, no_password=True, keyring=True, password_stdin=False)
            with failing, self.assertRaises(storage.StorageError):
                vault_cli._encrypt(args)
            self.assertEqual(keyring.items, {})
            # And one that succeeds keeps it: the profile opens with it.
            vault_cli.api_request({"op": "encrypt", "path": str(prof.path), "keyring": True})
            self.assertEqual(len(keyring.items), 1)
            profiles.unlock(prof, keyring=keyring).lock()
            profiles.lock(prof)

    # -- #964 review, round 1 --------------------------------------------------------------------------------------

    def test_a_lock_with_the_vault_folder_refused_looks_at_nothing_through_it(self):
        # A protection's copy left beside the profile, with its lock file unusable (a folder there): settling it
        # failed with IsADirectoryError and the open profile stayed mounted. And a closed profile whose P.vault leads
        # to another profile's folder had its own folder made read-only through what that link showed.
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        aside = self.tmp / "work.vault-aside"
        staging = prof.path.with_name(prof.path.name + ".plaintext-migrating")
        lock_file = prof.path.with_name(prof.path.name + ".migrating.lock")
        for after_exit in (False, True):
            with self.subTest(after_exit=after_exit):
                profiles.unlock(prof, password=PASSWORD).lock()
                os.rename(box.root, aside)
                os.symlink(self.tmp / "nowhere", box.root)
                staging.mkdir(mode=0o700)
                lock_file.mkdir(mode=0o700)
                try:
                    profiles.lock(prof, after_exit=after_exit)
                    self.assertFalse(box.mounted())
                    self.assertEqual(mode(prof.path), 0o500)
                finally:
                    lock_file.rmdir()
                    staging.rmdir()
                    box.root.unlink()
                    os.rename(aside, box.root)
                    profiles.lock(prof)  # left open by a lock that stopped
        other, _ = self.encrypted_profile("other")
        plain = profile.create("plain")
        plain_box = storage.Container(plain.path)
        os.symlink(storage.Container(other.path).root, plain_box.root)
        before = mode(plain.path)
        profiles.lock(plain)
        self.assertEqual(mode(plain.path), before)

    def test_vault_status_lists_the_others_when_a_key_file_cannot_be_read(self):
        self.encrypted_profile("locked")
        garbled, _ = self.encrypted_profile("garbled")
        key_file = storage.Container(garbled.path).vault_path
        for candidate in (key_file, key_file.with_suffix(key_file.suffix + ".bak")):
            candidate.write_text("{}")
        listed = self.nulavio("vault", "status", "--json")
        self.assertEqual(listed.returncode, 1, listed.stderr)
        items = {item["profile"]: item for item in json.loads(listed.stdout)}
        self.assertEqual(items["garbled"], {"profile": "garbled", "error": "unreadable"})
        self.assertTrue(items["locked"]["encrypted"] and items["locked"]["locked"])
        text = self.nulavio("vault", "status")
        self.assertEqual(text.returncode, 1, text.stderr)
        self.assertRegex(text.stdout, r"(?m)^locked +locked ")
        self.assertRegex(text.stdout, r"(?m)^garbled +unreadable$")
        # #972: a key file whose envelope has an unknown method or an id that is not a string is refused the same
        # way, by name and in the listing, never with a traceback.
        damaged, _ = self.encrypted_profile("damaged")
        damaged_file = storage.Container(damaged.path).vault_path
        good = json.loads(damaged_file.read_text())
        for field, value in (("method", "fingerprint"), ("id", ["a", "b"])):
            with self.subTest(field=field):
                meta = json.loads(json.dumps(good))
                meta["envelopes"][0][field] = value
                for candidate in (damaged_file, damaged_file.with_suffix(damaged_file.suffix + ".bak")):
                    candidate.write_text(json.dumps(meta))
                listed = self.nulavio("vault", "status", "--json")
                self.assertEqual(listed.returncode, 1, listed.stderr)
                self.assertNotIn("Traceback", listed.stderr)
                items = {item["profile"]: item for item in json.loads(listed.stdout)}
                self.assertEqual(items["damaged"], {"profile": "damaged", "error": "unreadable"})
                self.assertTrue(items["locked"]["encrypted"] and items["locked"]["locked"])
                one = self.nulavio("vault", "status", "damaged")
                self.assertNotEqual(one.returncode, 0)
                self.assertNotIn("Traceback", one.stderr)
                self.assertEqual(one.stderr.strip().count("\n"), 0, one.stderr)
                self.assertIn("unreadable", one.stderr)

    def test_a_protection_that_loses_to_another_takes_back_its_own_computer_login_entry(self):
        # Two protections at once: the one that waited for the migration lock finds the other's key file ("exists").
        # Its own entry opens nothing and goes; the other's key file stays.
        keyring = MemoryKeyring()
        prof = profile.create("work")
        box = storage.Container(prof.path)

        def other_wins(path, vault):
            winner = Vault.create(box.vault_path)
            winner.add_password(PASSWORD, FAST)
            winner.save()
            winner.lock()
            raise storage.StorageError("exists", str(box.vault_path))

        with (
            mock.patch.object(vault_cli, "keyring", return_value=keyring),
            mock.patch.object(vault_cli, "encrypt_existing", side_effect=other_wins),
            self.assertRaises(storage.StorageError) as ctx,
        ):
            vault_cli._protect(prof, None, with_keyring=True)
        self.assertEqual(ctx.exception.code, "exists")
        self.assertEqual(keyring.items, {})
        self.assertTrue(box.vault_path.exists())

    def test_a_protection_that_fails_logs_a_computer_login_entry_the_keyring_refuses_to_take_back(self):
        # #968: secret-tool clear's exit status was not read, so a refused removal went unseen and the #964 clean-up
        # logged nothing. It is now vault.keyring-left, and the protection's own error is the one raised.
        prof = profile.create("work")
        _tool, refusing = refusing_secret_tool(self.tmp)
        store = self.tmp / "keyring.json"
        events: list = []
        with (
            mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}),
            mock.patch.object(vault_cli, "keyring", return_value=Keyring(str(refusing))),
            mock.patch.object(vault_cli, "encrypt_existing", side_effect=OSError(errno.ENOSPC, "no space")),
            mock.patch.object(log, "event", lambda name, **fields: events.append((name, fields))),
            self.assertRaises(OSError),
        ):
            vault_cli._protect(prof, None, with_keyring=True)
        # With the envelope that finds the item: no key file holds it any more (#1323 review).
        self.assertEqual(len(json.loads(store.read_text())), 1)
        self.assertEqual(events, keyring_left(store))

    def test_nulavio_run_says_a_vault_folder_refused_at_its_second_look_as_at_its_first(self):
        # P.vault put back between is_encrypted() and the look at whether the profile is open.
        from nulavio_launcher import cli as launcher_cli

        prof, _ = self.encrypted_profile()
        refused = storage.UnsafeVaultPath("storage-failed", "work.vault: not a folder")
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, self.fake_engine()),
            mock.patch.object(profiles, "container", side_effect=refused),
            mock.patch.object(profiles, "is_encrypted", return_value=True),
            contextlib.redirect_stderr(stderr),
        ):
            code = launcher_cli.main(["run", "--profile", prof.name])
        self.assertEqual(code, 1)
        self.assertIn(vault_cli.MESSAGES["storage-failed"], stderr.getvalue())

    # -- #964 review, round 2 --------------------------------------------------------------------------------------

    def test_a_protection_refused_before_its_key_file_takes_back_its_entry_without_looking_through_p_vault(self):
        # P.vault made a link while the keyring was asked: the protection refuses it before any key file is written,
        # and the taking back must not read through it (a FIFO there blocked it before the entry was cleared).
        keyring = MemoryKeyring()
        prof = profile.create("work")
        box = storage.Container(prof.path)
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        os.mkfifo(elsewhere / "vault.json", 0o600)
        real = storage.encrypt_existing

        def swapped_first(path, vault):
            os.symlink(elsewhere, box.root)
            return real(path, vault)

        errors: list[BaseException] = []

        def protect() -> None:
            try:
                vault_cli._protect(prof, None, with_keyring=True)
            except BaseException as exc:  # checked below
                errors.append(exc)

        with (
            mock.patch.object(vault_cli, "keyring", return_value=keyring),
            mock.patch.object(vault_cli, "encrypt_existing", side_effect=swapped_first),
        ):
            worker = threading.Thread(target=protect, daemon=True)
            worker.start()
            worker.join(10)
            blocked = worker.is_alive()
            if blocked:  # let the read through the link end, so the thread does not outlive the test
                os.close(os.open(elsewhere / "vault.json", os.O_WRONLY | os.O_NONBLOCK))
                worker.join(10)
        self.assertFalse(blocked, "the taking back read the key file through the refused P.vault")
        self.assertEqual([getattr(e, "code", None) for e in errors], ["storage-failed"])
        self.assertEqual(keyring.items, {})

    def test_a_protection_that_fails_once_its_key_file_is_saved_keeps_the_entry_its_backup_still_holds(self):
        # The profile is protected and the failure came after (removing the plaintext copy, say). The key file reads
        # as an object without a profile id, its .bak is whole: the profile still opens with the computer login.
        keyring = MemoryKeyring()
        prof = profile.create("work")
        box = storage.Container(prof.path)
        real = storage.encrypt_existing

        def fails_after(path, vault):
            real(path, vault)
            box.vault_path.write_text("{}")
            raise OSError(errno.EIO, "the plaintext copy could not be removed")

        with (
            mock.patch.object(vault_cli, "keyring", return_value=keyring),
            mock.patch.object(vault_cli, "encrypt_existing", side_effect=fails_after),
            self.assertRaises(OSError),
        ):
            vault_cli._protect(prof, None, with_keyring=True)
        self.assertEqual(len(keyring.items), 1)
        profiles.unlock(prof, keyring=keyring).lock()
        profiles.lock(prof)

    def test_a_protection_stopped_before_its_receipt_takes_back_its_computer_login_entry(self):
        # #1206 review: a SIGTERM during the sync before the receipt left the key file for a later undo, so the entry
        # was kept (profiles.entry_unused), and that undo deleted the key file: an entry left that opens nothing. Undone
        # at once again, the key file goes before the entry is looked at.
        keyring = MemoryKeyring()
        prof = profile.create("work")
        (prof.path / "prefs.js").write_text(MARKER)
        with (
            mock.patch.object(vault_cli, "keyring", return_value=keyring),
            mock.patch.object(storage.os, "sync", side_effect=storage._Interrupted("SIGTERM")),
            self.assertRaises(storage._Interrupted),
        ):
            vault_cli._protect(prof, None, with_keyring=True)
        self.assertEqual(keyring.items, {})
        self.assertFalse(storage.Container(prof.path).root.exists())
        self.assertEqual((prof.path / "prefs.js").read_text(), MARKER)

    def test_lock_on_exit_with_the_vault_folder_refused_watches_no_other_file_system_mounted_at_p(self):
        # A plain profile whose folder is the root of another FUSE mount (SSHFS), with a dangling P.vault beside it:
        # the watcher would unmount that file system once the browser exits. Only this profile's volume is watched.
        prof = profile.create("plain")
        root = storage.Container(prof.path).root
        os.symlink(self.tmp / "nowhere", root)
        sshfs = b"36 35 0:99 / " + mount_field(prof.path) + b" rw,nosuid - fuse.sshfs host:/home rw\n"
        request = {"op": "lock-on-exit", "path": str(prof.path)}
        with (
            mock.patch.object(storage, "mountinfo_lines", return_value=sshfs.split(b"\n")),
            mock.patch.object(vault_cli, "spawn_autolock") as spawn,
        ):
            self.assertTrue(storage.Container(prof.path).mounted())
            self.assert_refused(lambda: vault_cli.api_request(request))
            spawn.assert_not_called()

    def test_vault_status_lists_the_others_when_settling_a_protection_fails_with_a_file_system_error(self):
        # An interrupted protection's copy beside a protected profile, with a folder where its lock file goes:
        # settling it raises IsADirectoryError, which stopped the whole listing.
        self.encrypted_profile("locked")
        stuck, _ = self.encrypted_profile("stuck")
        staging = stuck.path.with_name(stuck.path.name + ".plaintext-migrating")
        lock_file = stuck.path.with_name(stuck.path.name + ".migrating.lock")
        staging.mkdir(mode=0o700)
        lock_file.mkdir(mode=0o700)
        listed = self.nulavio("vault", "status", "--json")
        self.assertEqual(listed.returncode, 1, listed.stderr)
        items = {item["profile"]: item for item in json.loads(listed.stdout)}
        self.assertEqual(items["stuck"], {"profile": "stuck", "error": "storage-failed"})
        self.assertTrue(items["locked"]["encrypted"] and items["locked"]["locked"])
        text = self.nulavio("vault", "status")
        self.assertEqual(text.returncode, 1, text.stderr)
        self.assertRegex(text.stdout, r"(?m)^locked +locked ")
        self.assertIn(vault_cli.MESSAGES["storage-failed"], text.stdout)

    # -- #964 review, round 3 --------------------------------------------------------------------------------------

    def test_a_protection_that_fails_once_saved_keeps_the_entry_when_its_key_file_cannot_be_looked_up(self):
        # The profile is protected and the failure came after; then looking up vault.json and its .bak fails (EIO).
        # os.path.lexists() read that as "not there" and took back the only entry the profile opens with.
        keyring = MemoryKeyring()
        prof = profile.create("work")
        box = storage.Container(prof.path)
        real, real_lstat = storage.encrypt_existing, os.lstat
        unreadable = {str(box.vault_path), str(box.vault_path.with_suffix(".json.bak"))}

        def lstat(path, *args, **kwargs):
            if os.fspath(path) in unreadable:
                raise OSError(errno.EIO, "input/output error")
            return real_lstat(path, *args, **kwargs)

        failing_lookup = mock.patch.object(os, "lstat", side_effect=lstat)
        self.addCleanup(failing_lookup.stop)

        def fails_after(path, vault):
            real(path, vault)
            failing_lookup.start()
            raise OSError(errno.EIO, "the plaintext copy could not be removed")

        with (
            mock.patch.object(vault_cli, "keyring", return_value=keyring),
            mock.patch.object(vault_cli, "encrypt_existing", side_effect=fails_after),
            self.assertRaises(OSError),
        ):
            vault_cli._protect(prof, None, with_keyring=True)
        failing_lookup.stop()
        self.assertEqual(len(keyring.items), 1)
        profiles.unlock(prof, keyring=keyring).lock()
        profiles.lock(prof)

    # -- #974 ------------------------------------------------------------------------------------------------------

    def test_a_protection_undone_before_another_saved_its_key_file_takes_back_its_own_entry(self):
        # Two protections of one profile at once: this one saves its key file, fails, is undone and releases the
        # migration lock; the other, which waited for it, saves its own key file before this one looks. That key file
        # was taken for this one's, and the computer-login entry kept: it opens nothing. Looked at under the lock now.
        keyring = MemoryKeyring()
        prof = profile.create("work")
        (prof.path / "prefs.js").write_text(MARKER)
        box = storage.Container(prof.path)
        real = storage.encrypt_existing
        other: list[str] = []

        def the_other_saves_once_the_lock_is_released(path, vault):
            try:
                real(path, vault)
            finally:
                self.assertFalse(box.root.exists())  # undone: the key file is gone
                box.root.mkdir(mode=0o700)  # what the other request's _start_migration() makes
                winner = Vault.create(box.vault_path)
                winner.add_password(PASSWORD, FAST)
                winner.save()
                winner.lock()
                other.append(winner.profile_id)

        with (
            mock.patch.object(vault_cli, "keyring", return_value=keyring),
            mock.patch.object(vault_cli, "encrypt_existing", side_effect=the_other_saves_once_the_lock_is_released),
            mock.patch.object(storage.Container, "init", side_effect=OSError(errno.ENOSPC, "no space")),
            self.assertRaises(OSError),
        ):
            vault_cli._protect(prof, None, with_keyring=True)
        self.assertEqual(keyring.items, {})
        self.assertEqual(Vault.load(box.vault_path).profile_id, other[0])  # the other's key file stays
        self.assertEqual((prof.path / "prefs.js").read_text(), MARKER)

    def test_a_protection_that_fails_once_its_receipt_is_written_keeps_its_entry(self):
        # The receipt is in place, so only recovery decides, and it finishes the protection: the key file stays, and
        # the entry opens the profile. Looked at under the lock, the key file is there: kept, never taken back.
        keyring = MemoryKeyring()
        prof = profile.create("work")
        (prof.path / "prefs.js").write_text(MARKER)
        with (
            mock.patch.object(vault_cli, "keyring", return_value=keyring),
            mock.patch.object(storage, "_finish_migration", side_effect=OSError(errno.EIO, "input/output error")),
            self.assertRaises(OSError),
        ):
            vault_cli._protect(prof, None, with_keyring=True)
        self.assertEqual(len(keyring.items), 1)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(profiles.is_encrypted(prof))  # finished
        self.assertEqual(len(keyring.items), 1)
        profiles.unlock(prof, keyring=keyring).lock()
        self.assertEqual((prof.path / "prefs.js").read_text(), MARKER)
        profiles.lock(prof)

    def _own_volume_row(self, prof: profile.Profile, mount_id: bytes, parent: bytes) -> bytes:
        box = storage.Container(prof.path)
        target, source = mount_field(prof.path), escape_mount_field(os.fsencode(str(box.cipher)))
        return mount_id + b" " + parent + b" 0:98 / " + target + b" rw,nosuid - fuse.gocryptfs " + source + b" rw"

    def test_lock_on_exit_with_the_vault_folder_refused_watches_no_file_system_mounted_over_its_volume(self):
        # The profile's own volume is mounted at P and another FUSE mount (SSHFS) covers it there: both rows are in
        # the mount table at P. The hidden gocryptfs row made serves_own_volume() say yes, and the watcher would
        # unmount the covering file system. Only the mount visible at P is looked at.
        prof = profile.create("work")
        os.symlink(self.tmp / "nowhere", storage.Container(prof.path).root)
        own = self._own_volume_row(prof, b"40", b"35")
        sshfs = b"41 40 0:99 / " + mount_field(prof.path) + b" rw,nosuid - fuse.sshfs host:/home rw"
        request = {"op": "lock-on-exit", "path": str(prof.path)}
        with (
            mock.patch.object(storage, "mountinfo_lines", return_value=[own, sshfs]),
            mock.patch.object(vault_cli, "spawn_autolock") as spawn,
        ):
            self.assertFalse(storage.Container(prof.path).serves_own_volume())
            self.assert_refused(lambda: vault_cli.api_request(request))
            spawn.assert_not_called()
        with (  # the volume alone at P is still watched
            mock.patch.object(storage, "mountinfo_lines", return_value=[own]),
            mock.patch.object(vault_cli, "spawn_autolock") as spawn,
        ):
            self.assertEqual(vault_cli.api_request(request), {"watching": True})
            spawn.assert_called_once()

    # -- #970: a lock request on a plain profile --------------------------------------------------------------------

    @contextlib.contextmanager
    def _mount_table(self, *rows: bytes, live: list[bytes] | None = None):
        """A faked mount table holding `rows`, and a fusermount that unmounts as the real one does: only the top mount
        at its target goes, the row there that no other row there has as its parent (the last such row), wherever it
        is in the table. Yields the list of fusermount command lines run; any other command runs as it is. `live`: that
        list is the table itself, which the test may change while it is in use."""
        table, calls, real = (live if live is not None else list(rows)), [], subprocess.run

        def run(argv, *args, **kwargs):
            if Path(argv[0]).name.startswith("fusermount"):
                calls.append([str(a) for a in argv[1:]])
                target = str(Path(argv[-1]).resolve())
                at_target = [i for i, row in enumerate(table) if storage.unescape_mount_field(row.split(b" ")[4]) == target]
                covered = {table[i].split(b" ")[1] for i in at_target}
                top = [i for i in at_target if table[i].split(b" ")[0] not in covered] or at_target
                if top:
                    del table[top[-1]]
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            return real(argv, *args, **kwargs)

        with (
            mock.patch.object(storage, "mountinfo_lines", side_effect=lambda **_kw: list(table)),
            mock.patch.object(storage.subprocess, "run", side_effect=run),
        ):
            yield calls

    def _sshfs_row(self, prof: profile.Profile) -> bytes:
        return b"36 35 0:99 / " + mount_field(prof.path) + b" rw,nosuid - fuse.sshfs host:/home rw"

    def test_the_faked_mount_table_reads_and_unmounts_a_folder_whose_path_has_a_space(self):
        # The #970 tests' rows are written as the kernel writes them, and their fusermount finds them again by the
        # unescaped path: with a space in TMPDIR the rows had the raw path, which the parser split at the space, and
        # every test below then checked nothing that was mounted (#996 review).
        prof = profile.create("spaced")
        spaced = prof.path.with_name("a spaced\\folder")
        os.rename(prof.path, spaced)
        box = storage.Container(spaced)
        with self._mount_table(b"36 35 0:99 / " + mount_field(spaced) + b" rw - fuse.sshfs host:/home rw") as calls:
            self.assertTrue(box.mounted())
            subprocess.run(["fusermount3", "-u", str(spaced)], check=False)
            self.assertEqual(calls, [["-u", str(spaced)]])
            self.assertFalse(box.mounted())

    def test_a_lock_request_on_a_plain_profile_leaves_another_file_system_mounted_at_its_folder(self):
        # A plain profile (no P.vault) whose folder is the root of the user's SSHFS mount: a lock request ran
        # `fusermount3 -u P`, unmounting that file system, and then made the folder under it 0500.
        requests = {
            "nulavio vault lock": lambda prof: profiles.lock(prof),
            "the end of a supervised run": lambda prof: profiles.lock(prof, after_exit=True),
            "the helper's lock": lambda prof: vault_cli.api_request({"op": "lock", "path": str(prof.path)}),
        }
        for number, (name, request) in enumerate(requests.items()):
            prof = profile.create(f"plain-{number}")
            mode = stat.S_IMODE(os.stat(prof.path).st_mode)
            with self.subTest(name), self._mount_table(self._sshfs_row(prof)) as fusermount:
                try:
                    request(prof)
                    code = None
                except VaultError as exc:
                    code = exc.code
                self.assertEqual(fusermount, [])
                self.assertTrue(storage.Container(prof.path).mounted())
                self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), mode)
                self.assertEqual(code, "not-encrypted")  # said, not taken for a lock

    def test_the_watcher_on_a_plain_profile_leaves_another_file_system_mounted_at_its_folder(self):
        # `nulavio vault autolock` on a plain profile with the user's SSHFS mounted at P: nobody opens it within the
        # grace, and the watcher unmounted that file system as an unused volume.
        prof = profile.create("plain")
        mode = stat.S_IMODE(os.stat(prof.path).st_mode)
        with self._mount_table(self._sshfs_row(prof)) as fusermount:
            outcome = profiles.autolock(prof, grace=0, poll=0.01)
            self.assertEqual(fusermount, [])
            self.assertTrue(storage.Container(prof.path).mounted())
        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), mode)
        self.assertEqual(outcome, "not-encrypted")

    def test_a_lock_request_on_a_protected_profile_unmounts_what_is_mounted_at_its_folder(self):
        # Protected profiles with P.vault in order are locked as on main (#970): what is mounted at P is unmounted, the
        # top mount (#1001). P.vault refused: test_a_lock_request_with_its_vault_folder_refused_... (#1111).
        prof, _ = self.encrypted_profile("work")
        with self._mount_table(self._sshfs_row(prof)) as fusermount:
            profiles.lock(prof)
            self.assertEqual(fusermount, [["-u", str(prof.path)]])
            self.assertFalse(storage.Container(prof.path).mounted())

    def test_a_lock_request_with_its_vault_folder_refused_unmounts_only_a_gocryptfs_volume_visible_at_its_folder(self):
        # P.vault refused (a link that leads nowhere): a lock request unmounted whatever was mounted at P (#970), the
        # user's SSHFS too. It now decides by the mount table's type field alone, as #1017 does (#1111, option 2): the
        # mount visible at P (the top one) is unmounted when it is a gocryptfs volume, alone or over another file
        # system, which stays mounted; anything else visible there (SSHFS alone, or over the volume) is refused with
        # storage-failed naming it, and nothing is unmounted, the folder's mode left as it is. Nothing beside P.vault
        # is looked at, a file at P.plaintext-migrating either, which is left as it is (#1032, #1068 review).
        requests = {
            "nulavio vault lock": lambda prof: profiles.lock(prof),
            "the end of a supervised run": lambda prof: profiles.lock(prof, after_exit=True),
            "the helper's lock": lambda prof: vault_cli.api_request({"op": "lock", "path": str(prof.path)}),
        }
        volume = b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw"
        sshfs = b" rw,nosuid - fuse.sshfs host:/home rw"
        mounts = {  # what is at P: (rows, whether the lock unmounts its top mount)
            "SSHFS alone": ([b"36 35 0:99 / {P}" + sshfs], False),
            "a gocryptfs volume alone": ([b"40 35 0:98 / {P}" + volume], True),
            "SSHFS over a gocryptfs volume": ([b"40 35 0:98 / {P}" + volume, b"41 40 0:99 / {P}" + sshfs], False),
            # The volume is visible: it is unmounted, as on main, and the SSHFS under it stays (#1111, option 2).
            "a gocryptfs volume over SSHFS": ([b"36 35 0:99 / {P}" + sshfs, b"40 36 0:98 / {P}" + volume], True),
            "nothing": ([], False),
        }
        number = 0
        for staged in (False, True):
            for what, (rows, unmounts) in mounts.items():
                for name, request in requests.items():
                    number += 1
                    with self.subTest(name, mounted=what, staged=staged):
                        prof, _ = self.encrypted_profile(f"refused-{number}")
                        root = storage.Container(prof.path).root
                        os.rename(root, root.with_name(root.name + ".aside"))
                        os.symlink(self.tmp / "nowhere", root)
                        staging = prof.path.with_name(prof.path.name + ".plaintext-migrating")
                        if staged:
                            staging.write_text("a file a sync tool left")
                        os.chmod(prof.path, 0o700)  # a lock makes it 0500: kept 0700, the folder was not touched
                        table = [row.replace(b"{P}", mount_field(prof.path)) for row in rows]
                        with self._mount_table(*table) as fusermount:
                            try:
                                request(prof)
                                error = None
                            except VaultError as exc:
                                error = exc
                            if unmounts:
                                self.assertIsNone(error)
                                self.assertEqual(fusermount, [["-u", str(prof.path)]])  # once: the volume, not SSHFS
                                self.assertEqual(storage.mountinfo_lines(), table[:-1])
                                if len(rows) == 1:  # the folder bare now (with SSHFS left, the fake table's artefact)
                                    self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o500)
                            elif rows:
                                self.assertEqual(getattr(error, "code", None), "storage-failed")
                                # Over the volume it covers a mount; alone it is just mounted there (#1127 review).
                                where = "mounted on top at its folder" if len(rows) > 1 else "mounted at its folder;"
                                self.assertIn(f"(fuse.sshfs) is {where}", str(error))
                                self.assertNotIn("fuse.gocryptfs", str(error))
                                self.assertIn("Unmount it yourself", str(error))
                                self.assertEqual(fusermount, [])
                                self.assertEqual(storage.mountinfo_lines(), table)
                                self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o700)
                            else:  # nothing mounted: locked already, as on main
                                self.assertIsNone(error)
                                self.assertEqual(fusermount, [])
                        if staged:
                            self.assertEqual(staging.read_text(), "a file a sync tool left")

    def test_a_lock_with_its_vault_folder_refused_finds_the_visible_mount_by_parent_ids_not_by_table_order(self):
        # #1127 review: the mount visible at P is the one no other row at P has as its parent, as serves_own_volume()
        # reads it, wherever it is in the table; the kernel lists mounts in its own order, not always the top one last
        # (a mount moved there with `mount --move`, say). Here the top mount comes first.
        volume = b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw"
        sshfs = b" rw,nosuid - fuse.sshfs host:/home rw"
        stacks = {  # the rows at P, the top one first: (rows, whether the lock unmounts its top mount)
            "a gocryptfs volume over SSHFS": ([b"40 36 0:98 / {P}" + volume, b"36 35 0:99 / {P}" + sshfs], True),
            "SSHFS over a gocryptfs volume": ([b"41 40 0:99 / {P}" + sshfs, b"40 35 0:98 / {P}" + volume], False),
        }
        for number, (what, (rows, unmounts)) in enumerate(stacks.items()):
            with self.subTest(what):
                prof = self._refused_vault_folder(f"unordered-{number}")
                table = [row.replace(b"{P}", mount_field(prof.path)) for row in rows]
                with self._mount_table(*table) as fusermount:
                    if unmounts:
                        profiles.lock(prof)
                        self.assertEqual(fusermount, [["-u", str(prof.path)]])  # once: the volume, not SSHFS
                        self.assertEqual(storage.mountinfo_lines(), table[1:])  # the SSHFS under it still mounted
                    else:
                        with self.assertRaises(profiles.OtherFileSystem) as ctx:
                            profiles.lock(prof)
                        self.assertIn("(fuse.sshfs) is mounted on top at its folder", str(ctx.exception))
                        self.assertEqual(fusermount, [])
                        self.assertEqual(storage.mountinfo_lines(), table)
                        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o700)

    def test_a_lock_with_its_vault_folder_refused_looks_at_its_folder_again_before_it_unmounts(self):
        # #1127 review: with P.vault refused, the lock read the mount table at P once, before it ended the engine
        # (--force) or waited for its helpers (the end of a supervised run). SSHFS mounted over the volume meanwhile
        # was then the top mount it unmounted: the user's file system went, the decrypted volume stayed, and the lock
        # said the profile was locked. The stack is read again before every unmount attempt and the detach.
        volume = b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw"
        sshfs = b" rw,nosuid - fuse.sshfs host:/home rw"
        for number, (name, force) in enumerate((("nulavio vault lock --force", True), ("the end of a supervised run", False))):
            with self.subTest(name):
                prof, _ = self.encrypted_profile(f"raced-{number}")
                root = storage.Container(prof.path).root
                os.rename(root, root.with_name(root.name + ".aside"))
                os.symlink(self.tmp / "nowhere", root)
                os.chmod(prof.path, 0o700)
                table = [b"40 35 0:98 / " + mount_field(prof.path) + volume]  # the volume alone, when the lock starts
                pids = [4242] if force else []

                def running_pid(_prof, *, strict=False, folder=None, table=table, pids=pids, prof=prof):
                    if pids:
                        return pids.pop()  # the engine, which --force ends
                    if len(table) == 1:  # SSHFS mounted over the volume while the lock waits
                        table.append(b"41 40 0:99 / " + mount_field(prof.path) + sshfs)
                    return None

                with (
                    self._mount_table(live=table) as fusermount,
                    mock.patch.object(profile.Profile, "running_pid", autospec=True, side_effect=running_pid),
                    # 4242 stands for the engine its lock link names (#1142 review, rounds 2 and 3)
                    mock.patch.object(profile.Profile, "may_signal", autospec=True, return_value=True),
                    mock.patch.object(profiles.os, "kill") as kill,
                    self.assertRaises(profiles.OtherFileSystem) as ctx,
                ):
                    profiles.lock(prof, force=force, after_exit=not force)
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertIn("fuse.sshfs", str(ctx.exception))
                self.assertEqual(fusermount, [])
                self.assertEqual(len(table), 2)  # both still mounted: the user's SSHFS was not unmounted
                self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o700)
                if force:
                    kill.assert_called_once_with(4242, signal.SIGTERM)

    def _refused_vault_folder(self, name: str) -> profile.Profile:
        """An encrypted profile whose P.vault is refused (a link that leads nowhere), its folder 0700."""
        prof, _ = self.encrypted_profile(name)
        root = storage.Container(prof.path).root
        os.rename(root, root.with_name(root.name + ".aside"))
        os.symlink(self.tmp / "nowhere", root)
        os.chmod(prof.path, 0o700)
        return prof

    def test_the_end_of_a_supervised_run_looks_at_the_folder_again_after_an_unreadable_engine_lock(self):
        # #1127 review, round 2: with P.vault refused, the end of a supervised run whose engine's lock could not be
        # read waits one grace period (#1054) and then tries again. That try reads the stack at P again too: SSHFS
        # mounted over the volume during the grace period is refused, never unmounted in the volume's place.
        prof = self._refused_vault_folder("grace")
        volume = b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw"
        sshfs = b" rw,nosuid - fuse.sshfs host:/home rw"
        table = [b"40 35 0:98 / " + mount_field(prof.path) + volume]
        strict_looks = []

        def running_pid(_prof, *, strict=False, folder=None):
            if not strict:
                return None  # the engine has exited: lock(after_exit=True) is called then
            strict_looks.append(len(table))
            if len(strict_looks) == 1:
                raise OSError(errno.EIO, os.strerror(errno.EIO))  # the engine's lock unreadable: one grace period
            if len(table) == 1:  # SSHFS mounted over the volume meanwhile
                table.append(b"41 40 0:99 / " + mount_field(prof.path) + sshfs)
            return None

        with (
            self._mount_table(live=table) as fusermount,
            mock.patch.object(profile.Profile, "running_pid", autospec=True, side_effect=running_pid),
            self.assertRaises(profiles.OtherFileSystem) as ctx,
        ):
            profiles.lock(prof, after_exit=True)
        # The grace loop ran, and its try is what refused: SSHFS came at that try's first look at the engine's lock, and
        # the stack was read after the engine's look inside the unmount (#1127 review, round 2), so three looks.
        self.assertEqual(strict_looks, [1, 1, 2])
        self.assertIn("(fuse.sshfs) is mounted on top", str(ctx.exception))
        self.assertEqual(fusermount, [])
        self.assertEqual(len(table), 2)  # the user's SSHFS still mounted, and the volume under it
        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o700)

    def test_the_end_of_a_supervised_run_reads_the_stack_after_the_engines_lock_before_it_unmounts(self):
        # #1127 review, round 2 (OpenCodeReview, its first finding): with P.vault refused, each unmount attempt at the
        # end of a supervised run read the stack at P and then the engine's lock, through P. SSHFS mounted over the
        # volume during that read of the lock was the top mount fusermount then took. The stack is read after it now.
        prof = self._refused_vault_folder("engine-look")
        volume = b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw"
        sshfs = b" rw,nosuid - fuse.sshfs host:/home rw"
        table = [b"40 35 0:98 / " + mount_field(prof.path) + volume]
        strict_looks = []

        def running_pid(_prof, *, strict=False, folder=None):
            if not strict:
                return None  # the engine has exited: lock(after_exit=True) is called then
            strict_looks.append(len(table))
            if len(strict_looks) == 2:  # the look inside the unmount, before its first attempt: SSHFS comes meanwhile
                table.append(b"41 40 0:99 / " + mount_field(prof.path) + sshfs)
            return None

        with (
            self._mount_table(live=table) as fusermount,
            mock.patch.object(profile.Profile, "running_pid", autospec=True, side_effect=running_pid),
            self.assertRaises(profiles.OtherFileSystem) as ctx,
        ):
            profiles.lock(prof, after_exit=True)
        self.assertEqual(strict_looks, [1, 1])
        self.assertIn("(fuse.sshfs) is mounted on top", str(ctx.exception))
        self.assertEqual(fusermount, [])
        self.assertEqual(len(table), 2)  # the user's SSHFS still mounted, and the volume under it
        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o700)

    def test_a_lock_with_its_vault_folder_refused_repairs_the_bare_folder_when_its_look_before_an_unmount_fails(self):
        # #1127 review, round 2 (OpenCodeReview, its third finding): with P.vault refused, the stack is read before
        # every unmount attempt. When that read failed (ENOMEM) after the volume had gone meanwhile (unmounted by hand),
        # the storage-failed went out before anything made the bare folder 0500 again, which storage.unmount's own
        # strict looks do first (#1050 review, round 3): one left writable (a crash, an older version) stayed writable
        # (I8), and no state lock can be had through a refused P.vault to repair it on release.
        volume = b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw"
        # The guard's look before the first unmount attempt is the lock's second look at P; at the end of a supervised
        # run the fourth, after the two that _Engine makes before each read of the engine's lock (#1496).
        routes = {"nulavio vault lock": ({}, 2), "the end of a supervised run": ({"after_exit": True}, 4)}
        for number, (name, (kwargs, failing)) in enumerate(routes.items()):
            with self.subTest(name):
                prof = self._refused_vault_folder(f"failed-look-{number}")
                table = [b"40 35 0:98 / " + mount_field(prof.path) + volume]
                looks = []
                real = storage.Container._look_at_mountpoint  # the lock's strict look at P since #992

                def rows_at(box, *args, table=table, looks=looks, real=real, failing=failing, **kw):
                    looks.append(True)
                    if len(looks) == failing:  # the look before the first unmount attempt: the volume gone, table unread
                        table.clear()
                        raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), "/proc/self/mountinfo")
                    return real(box, *args, **kw)

                with (
                    self._mount_table(live=table) as fusermount,
                    mock.patch.object(storage.Container, "_look_at_mountpoint", autospec=True, side_effect=rows_at),
                    mock.patch.object(profile.Profile, "running_pid", autospec=True, return_value=None),
                    self.assertRaises(VaultError) as ctx,
                ):
                    profiles.lock(prof, **kwargs)
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertIn(f"could not check whether profile '{prof.name}' is mounted", str(ctx.exception))
                self.assertEqual(fusermount, [])
                self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), storage.LOCKED_MODE)

    def test_the_end_of_a_supervised_run_looks_at_the_folder_again_before_it_detaches_the_volume(self):
        # #1127 review, round 2: with P.vault refused, the end of a supervised run detaches the volume (fusermount -u
        # -z) when files are still held open past its time. SSHFS mounted over the volume during the last failed
        # unmount is refused there too: a lazy detach would take the user's file system, not the volume.
        prof = self._refused_vault_folder("detach")
        volume = b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw"
        sshfs = b" rw,nosuid - fuse.sshfs host:/home rw"
        table = [b"40 35 0:98 / " + mount_field(prof.path) + volume]
        calls, real = [], subprocess.run

        def run(argv, *args, **kwargs):
            if not Path(argv[0]).name.startswith("fusermount"):
                return real(argv, *args, **kwargs)
            calls.append([str(a) for a in argv[1:]])
            if "-z" in argv:
                del table[-1]  # the top mount at P, as the real one detaches it
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            if len(table) == 1:  # files held open: the unmount fails, and SSHFS is mounted over the volume meanwhile
                table.append(b"41 40 0:99 / " + mount_field(prof.path) + sshfs)
            return subprocess.CompletedProcess(argv, 1, b"", b"Device or resource busy")

        clock = mock.Mock(wraps=time)  # storage's clock only: its 60 s for files held open run out at the first try
        clock.monotonic.side_effect = iter(range(0, 10_000, 100)).__next__
        with (
            mock.patch.object(storage, "mountinfo_lines", side_effect=lambda **_kw: list(table)),
            mock.patch.object(storage.subprocess, "run", side_effect=run),
            mock.patch.object(storage, "time", clock),
            mock.patch.object(profile.Profile, "running_pid", autospec=True, return_value=None),
            self.assertRaises(profiles.OtherFileSystem) as ctx,
        ):
            profiles.lock(prof, after_exit=True)
        self.assertIn("(fuse.sshfs) is mounted on top", str(ctx.exception))
        self.assertEqual(calls, [["-u", str(prof.path)]])  # no detach
        self.assertEqual(len(table), 2)
        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o700)

    def test_a_lock_whose_volume_goes_away_before_its_last_unmount_attempt_locks_the_bare_folder(self):
        # #1162: the volume goes away between the unmount loop's look and its last `fusermount -u P` (unmounted by
        # hand, or another lock won), which then fails as P is no longer a mount point. Past the deadline that failure
        # said "busy" to `nulavio vault lock`, with the profile locked and its bare folder left as it was (writable,
        # after a crash or an older version), and the end of a supervised run ran `fusermount -u -z` on the bare folder.
        # Both now look again first: nothing mounted is a lock, the folder 0500, and no detach. With P.vault in order
        # and refused (#1127's guard reads the stack before that attempt and finds the volume still there).
        volume = b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw"
        routes = {"nulavio vault lock": {}, "the end of a supervised run": {"after_exit": True}}
        for number, (name, kwargs) in enumerate(routes.items()):
            for refused in (False, True):
                with self.subTest(name, refused=refused):
                    label = f"gone-{number}-{int(refused)}"
                    if refused:
                        prof = self._refused_vault_folder(label)
                        table = [b"40 35 0:98 / " + mount_field(prof.path) + volume]
                    else:
                        prof, _ = self.encrypted_profile(label)
                        os.chmod(prof.path, 0o700)  # left writable (a crash, an older version): the lock repairs it
                        table = [self._own_volume_row(prof, b"40", b"35")]
                    calls, real = [], subprocess.run

                    def run(argv, *args, table=table, calls=calls, real=real, prof=prof, **kwargs):
                        if not Path(argv[0]).name.startswith("fusermount"):
                            return real(argv, *args, **kwargs)
                        calls.append([str(a) for a in argv[1:]])
                        if "-z" in argv:
                            table.clear()
                            return subprocess.CompletedProcess(argv, 0, b"", b"")
                        table.clear()  # gone by other means just before this attempt, which then fails as fusermount3 does
                        stderr = b"fusermount3: entry for " + os.fsencode(str(prof.path)) + b" not found in /etc/mtab"
                        return subprocess.CompletedProcess(argv, 1, b"", stderr)

                    clock = mock.Mock(wraps=time)  # storage's clock only: its time for files held open runs out at once
                    clock.monotonic.side_effect = iter(range(0, 10_000, 100)).__next__
                    with (
                        mock.patch.object(storage, "mountinfo_lines", side_effect=lambda table=table, **_kw: list(table)),
                        mock.patch.object(storage.subprocess, "run", side_effect=run),
                        mock.patch.object(storage, "time", clock),
                        mock.patch.object(profile.Profile, "running_pid", autospec=True, return_value=None),
                    ):
                        profiles.lock(prof, **kwargs)  # no "busy"
                    self.assertEqual(calls, [["-u", str(prof.path)]])  # one attempt, past the deadline; no detach
                    self.assertEqual(table, [])
                    self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), storage.LOCKED_MODE)

    # -- #1001, #1101, #1144: a lock acts on this profile's gocryptfs volume, not on whatever is mounted at P ---------

    @contextlib.contextmanager
    def _stack_at_folder(self, prof: profile.Profile, table: list[bytes], *, busy=(), detaches=True, swap=None, past=False):
        """A faked mount table, `table` itself (the test may read it afterwards), and a fusermount that unmounts as the
        real one does: `-u P` takes the top mount at P (the row there that no other row there has as its parent), and
        fails as busy instead when that mount's type is in `busy` (files still held open in it). `-u -z P` detaches the
        top mount when `detaches`, otherwise it changes nothing (a detach that failed). `swap`, called with the table
        right after the first `-u P` failed: the stack changing between two attempts. `past`: storage's clock runs out
        at once, so the first attempt is already past the time for files held open. Yields the fusermount command lines
        run; any other command runs as it is."""
        calls, real = [], subprocess.run
        target = str(prof.path.resolve())

        def top() -> int | None:
            at = [i for i, row in enumerate(table) if storage.unescape_mount_field(row.split(b" ")[4]) == target]
            covered = {table[i].split(b" ")[1] for i in at}
            visible = [i for i in at if table[i].split(b" ")[0] not in covered] or at
            return visible[-1] if visible else None

        def run(argv, *args, **kwargs):
            if not Path(argv[0]).name.startswith("fusermount"):
                return real(argv, *args, **kwargs)
            calls.append([str(a) for a in argv[1:]])
            where = top()
            if "-z" in argv:
                if detaches and where is not None:
                    del table[where]
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            if where is None:
                return subprocess.CompletedProcess(argv, 1, b"", b"fusermount3: entry not found in /etc/mtab")
            if table[where].partition(b" - ")[2].split(b" ")[0] in busy:
                if swap is not None and len(calls) == 1:
                    swap(table)
                return subprocess.CompletedProcess(argv, 1, b"", b"fusermount3: failed to unmount: Device or resource busy")
            del table[where]
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        clock = mock.Mock(wraps=time)  # storage's clock only
        clock.monotonic.side_effect = iter(range(0, 100_000, 100)).__next__
        with (
            mock.patch.object(storage, "mountinfo_lines", side_effect=lambda **_kw: list(table)),
            mock.patch.object(storage.subprocess, "run", side_effect=run),
            mock.patch.object(storage, "time", clock) if past else contextlib.nullcontext(),
        ):
            yield calls

    def _sshfs_at(self, prof: profile.Profile, mount_id: bytes, parent: bytes) -> bytes:
        return mount_id + b" " + parent + b" 0:99 / " + mount_field(prof.path) + b" rw,nosuid - fuse.sshfs host:/home rw"

    def test_a_lock_under_another_file_system_unmounts_it_and_the_volume_under_it(self):
        # #1001: SSHFS mounted over the profile's gocryptfs volume at P. A lock ran `fusermount3 -u P` once, which takes
        # only the top mount, said the profile was locked with the decrypted volume still mounted under it, and left the
        # folder as it was (0700 with a volume on it). It now unmounts down to and including the volume: both go, and
        # the bare folder is made 0500. A volume that will not go is refused as busy, never said locked.
        requests = {
            "nulavio vault lock": lambda prof: profiles.lock(prof),
            "the end of a supervised run": lambda prof: profiles.lock(prof, after_exit=True),
            "the helper's lock": lambda prof: vault_cli.api_request({"op": "lock", "path": str(prof.path)}),
            "the watcher": lambda prof: profiles.autolock(prof, grace=0, poll=0.01),
        }
        for number, (name, request) in enumerate(requests.items()):
            with self.subTest(name):
                prof, _ = self.encrypted_profile(f"covered-{number}")
                os.chmod(prof.path, 0o700)  # as under a mounted volume
                table = [self._own_volume_row(prof, b"40", b"35"), self._sshfs_at(prof, b"41", b"40")]
                with (
                    self._stack_at_folder(prof, table) as fusermount,
                    mock.patch.object(profile.Profile, "running_pid", autospec=True, return_value=None),
                ):
                    request(prof)
                self.assertEqual(fusermount, [["-u", str(prof.path)], ["-u", str(prof.path)]])
                self.assertEqual(table, [])
                self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), storage.LOCKED_MODE)
        # The volume's files still held open past the time for them: `nulavio vault lock` says busy, not locked.
        prof, _ = self.encrypted_profile("covered-busy")
        volume = self._own_volume_row(prof, b"40", b"35")
        table = [volume, self._sshfs_at(prof, b"41", b"40")]
        with (
            self._stack_at_folder(prof, table, busy={b"fuse.gocryptfs"}, past=True) as fusermount,
            mock.patch.object(profile.Profile, "running_pid", autospec=True, return_value=None),
            self.assertRaises(storage.StorageError) as ctx,
        ):
            profiles.lock(prof)
        self.assertEqual(ctx.exception.code, "busy")
        self.assertEqual(fusermount, [["-u", str(prof.path)], ["-u", str(prof.path)]])
        self.assertEqual(table, [volume])  # still open, as said

    def test_a_lock_stops_as_locked_when_only_another_file_system_is_left_between_two_attempts(self):
        # #1101: the first `fusermount3 -u P` fails (files still held open), and before the next attempt the volume is
        # unmounted by hand, P.vault moved aside and SSHFS mounted at P. The next attempt asked only whether anything
        # was mounted there and unmounted that SSHFS, a plain profile's own file system by then (#970). It now asks
        # whether a gocryptfs volume is still there: with only another file system left, the profile is locked and that
        # file system stays mounted. `nulavio vault lock` and the end of a supervised run.
        routes = {"nulavio vault lock": {}, "the end of a supervised run": {"after_exit": True}}
        for number, (name, kwargs) in enumerate(routes.items()):
            with self.subTest(name):
                prof, _ = self.encrypted_profile(f"swapped-{number}")
                root = storage.Container(prof.path).root
                sshfs = self._sshfs_at(prof, b"36", b"35")

                def swap(table, root=root, sshfs=sshfs):
                    table[:] = [sshfs]
                    os.rename(root, root.with_name(root.name + ".aside"))

                table = [self._own_volume_row(prof, b"40", b"35")]
                with (
                    self._stack_at_folder(prof, table, busy={b"fuse.gocryptfs"}, swap=swap) as fusermount,
                    mock.patch.object(profile.Profile, "running_pid", autospec=True, return_value=None),
                ):
                    profiles.lock(prof, **kwargs)  # no error: locked
                self.assertEqual(fusermount, [["-u", str(prof.path)]])  # the failed attempt only
                self.assertEqual(table, [sshfs])  # the user's SSHFS still mounted

    def test_the_watcher_stops_as_locked_when_only_another_file_system_is_left_at_its_folder(self):
        # #1101: the watcher follows the engine, and meanwhile the volume is unmounted by hand, P.vault moved aside and
        # SSHFS mounted at P. Its looks asked whether anything was mounted at P, so once the engine was gone it unmounted
        # that SSHFS. They ask whether the volume is still there now: it stops as already locked, unmounting nothing.
        prof, _ = self.encrypted_profile("followed")
        root = storage.Container(prof.path).root
        sshfs = self._sshfs_at(prof, b"36", b"35")
        table = [self._own_volume_row(prof, b"40", b"35")]
        looks = []

        def running_pid(_prof, *, strict=False, folder=None):
            looks.append(strict)
            if len(looks) == 1:
                return 4242  # the engine: the watcher follows it
            if len(looks) == 2:  # it exits, and the volume was replaced meanwhile
                table[:] = [sshfs]
                os.rename(root, root.with_name(root.name + ".aside"))
            return None

        with (
            self._stack_at_folder(prof, table) as fusermount,
            mock.patch.object(profile.Profile, "running_pid", autospec=True, side_effect=running_pid),
        ):
            outcome = profiles.autolock(prof, grace=5, poll=0.01)
        self.assertEqual(outcome, "already-locked")
        self.assertEqual(fusermount, [])
        self.assertEqual(table, [sshfs])

    def test_a_lock_that_detaches_a_volume_mounted_over_another_file_system_ends_locked(self):
        # #1144: the volume mounted over SSHFS at P, its files held open past the time for them. The end of a supervised
        # run and the watcher detach it (`fusermount3 -u -z P`), which takes the volume, and then asked whether anything
        # was mounted at P: SSHFS still was, and they said "busy" although the volume was gone. They ask whether the
        # volume is still there now: locked, with SSHFS still mounted. A detach that really failed is still "busy". With
        # P.vault in order and refused (#1127's guard: the volume is the mount visible at P).
        routes = {
            "the end of a supervised run": lambda prof: profiles.lock(prof, after_exit=True),
            "the watcher": lambda prof: profiles.autolock(prof, grace=0, poll=0.01),
        }
        for number, (name, request) in enumerate(routes.items()):
            for refused in (False, True):
                for detaches in (True, False):
                    with self.subTest(name, refused=refused, detaches=detaches):
                        label = f"over-{number}-{int(refused)}-{int(detaches)}"
                        if refused:
                            prof = self._refused_vault_folder(label)
                            volume = (
                                b"40 36 0:98 / " + mount_field(prof.path) + b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw"
                            )
                        else:
                            prof, _ = self.encrypted_profile(label)
                            volume = self._own_volume_row(prof, b"40", b"36")
                        sshfs = self._sshfs_at(prof, b"36", b"35")
                        table = [sshfs, volume]
                        with (
                            self._stack_at_folder(
                                prof, table, busy={b"fuse.gocryptfs"}, detaches=detaches, past=True
                            ) as fusermount,
                            mock.patch.object(profile.Profile, "running_pid", autospec=True, return_value=None),
                        ):
                            if detaches:
                                request(prof)  # no "busy"
                            else:
                                with self.assertRaises(storage.StorageError) as ctx:
                                    request(prof)
                                self.assertEqual(ctx.exception.code, "busy")
                        self.assertEqual(fusermount, [["-u", str(prof.path)], ["-u", "-z", str(prof.path)]])
                        self.assertEqual(table, [sshfs] if detaches else [sshfs, volume])

    def test_an_unmount_whose_volume_is_mounted_again_at_once_pauses_between_attempts(self):
        # #1001 review: every `fusermount3 -u P` succeeds, and a volume is mounted at P again at once (a process that
        # mounts there as fast as it is unmounted). A success that left a volume went straight to the next attempt, with
        # no pause: tens of thousands of fusermount calls in the 60 s for files held open. Now it pauses as after a
        # failed attempt, and still ends as "busy" once that time is out. Storage's clock moves only with its pauses and
        # with each call's own (small) cost, so the loop without pauses ends too, after a thousand calls.
        prof, _ = self.encrypted_profile("remounted")
        table = [self._own_volume_row(prof, b"40", b"35")]
        now, events, real = [0.0], [], subprocess.run

        def run(argv, *args, **kwargs):
            if not Path(argv[0]).name.startswith("fusermount"):
                return real(argv, *args, **kwargs)
            events.append(("fusermount", *map(str, argv[1:])))
            now[0] += 0.001
            return subprocess.CompletedProcess(argv, 0, b"", b"")  # it went, and the volume is there again at once

        def sleep(seconds):
            events.append(("sleep", seconds))
            now[0] += seconds

        clock = mock.Mock(wraps=time)  # storage's clock only
        clock.monotonic.side_effect = lambda: now[0]
        clock.sleep.side_effect = sleep
        with (
            mock.patch.object(storage, "mountinfo_lines", side_effect=lambda **_kw: list(table)),
            mock.patch.object(storage.subprocess, "run", side_effect=run),
            mock.patch.object(storage, "time", clock),
            self.assertRaises(storage.StorageError) as ctx,
        ):
            storage.Container(prof.path).unmount(wait=1.0)
        self.assertEqual(ctx.exception.code, "busy")
        attempts = [event for event in events if event[0] == "fusermount"]
        self.assertEqual(set(attempts), {("fusermount", "-u", str(prof.path))})
        self.assertLessEqual(len(attempts), 7, f"{len(attempts)} fusermount calls in 1 s")  # one per 0.3 s, and one more
        for first, second in itertools.pairwise(events):
            self.assertFalse(first[0] == second[0] == "fusermount", "two attempts with no pause between them")
        self.assertEqual(table, [self._own_volume_row(prof, b"40", b"35")])

    def test_a_volume_gone_during_the_pause_after_a_success_leaves_the_other_file_system(self):
        # #1001 review, round 3: SSHFS over the volume, the first `-u` takes it, and during the pause before the next
        # attempt the volume goes (unmounted by hand, P.vault moved aside) and SSHFS is mounted at P again, or nothing
        # is left. The volume is asked for again after the pause: no second `-u` takes the user's file system, and the
        # profile is locked (#1101).
        requests = {
            "Container.unmount, strict": lambda prof: storage.Container(prof.path).unmount(strict=True),
            "nulavio vault lock": lambda prof: profiles.lock(prof),
            "end of a supervised run": lambda prof: profiles.lock(prof, after_exit=True),
        }
        for n, (name, request) in enumerate(requests.items()):
            for leave in (True, False):
                with self.subTest(name, sshfs_left=leave):
                    prof, _ = self.encrypted_profile(f"pause-swap-{n}-{int(leave)}")
                    os.chmod(prof.path, 0o700)
                    root = storage.Container(prof.path).root
                    table = [self._own_volume_row(prof, b"40", b"35"), self._sshfs_at(prof, b"41", b"40")]
                    sshfs = self._sshfs_at(prof, b"36", b"35")
                    swapped = []

                    def sleep(_seconds, table=table, sshfs=sshfs, root=root, swapped=swapped, leave=leave):
                        if not swapped:
                            swapped.append(True)
                            table[:] = [sshfs] if leave else []
                            os.rename(root, root.with_name(root.name + ".aside"))

                    clock = mock.Mock(wraps=time)  # storage's clock only
                    clock.sleep.side_effect = sleep
                    with (
                        self._stack_at_folder(prof, table) as fusermount,
                        mock.patch.object(storage, "time", clock),
                        mock.patch.object(profile.Profile, "running_pid", autospec=True, return_value=None),
                    ):
                        request(prof)
                    self.assertEqual(swapped, [True])
                    self.assertEqual(fusermount, [["-u", str(prof.path)]])
                    self.assertEqual(table, [sshfs] if leave else [])
                    if not leave:
                        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), storage.LOCKED_MODE)

    def test_deleting_a_profile_whose_folder_still_has_another_file_system_after_the_unmount_deletes_nothing(self):
        # #1001 review: Container.destroy() (the clean-up of a protection that failed in profiles.create) unmounts, then
        # walks the profile's folder P, makes every directory writable and deletes it. The unmount now stops, as locked,
        # when only another file system is left at P (#1101): under the volume, or mounted there once the volume went
        # between two attempts. destroy() went on through that file system and deleted the user's files in it. It now
        # looks again, strictly, after the unmount: anything still mounted at P is "busy", and nothing is deleted.
        cases = {
            "SSHFS under the volume": (lambda prof, sshfs: [sshfs, self._own_volume_row(prof, b"40", b"36")], False),
            "the volume replaced by SSHFS between attempts": (lambda prof, _: [self._own_volume_row(prof, b"40", b"35")], True),
        }
        for number, (what, (rows, replaced)) in enumerate(cases.items()):
            with self.subTest(what):
                prof, _ = self.encrypted_profile(f"destroyed-{number}")
                box = storage.Container(prof.path)
                sshfs = self._sshfs_at(prof, b"36", b"35")
                table = rows(prof, sshfs)
                # Replaced: the first attempt fails as busy, and meanwhile the volume is unmounted and SSHFS mounted at P.
                how = {"busy": {b"fuse.gocryptfs"}, "swap": lambda table, sshfs=sshfs: table.__setitem__(slice(None), [sshfs])}
                with (
                    self._stack_at_folder(prof, table, **(how if replaced else {})) as fusermount,
                    self.assertRaises(storage.StorageError) as ctx,
                ):
                    box.destroy()
                self.assertEqual(ctx.exception.code, "busy")
                self.assertEqual(fusermount, [["-u", str(prof.path)]])
                self.assertEqual(table, [sshfs])  # the user's SSHFS still mounted
                self.assertTrue(prof.path.is_dir())
                self.assertTrue((box.cipher / "gocryptfs.conf").is_file())  # nothing deleted

    def test_deleting_a_profile_with_a_mount_table_it_cannot_read_deletes_nothing(self):
        # #991, point 2: Container.destroy() asked mounted() leniently first. With /proc/self/mountinfo unreadable
        # (ENOMEM) that read as nothing mounted at P: no unmount, and the walk made the open volume's folders writable
        # and deleted its files before the removal of P failed (EBUSY). It reads strictly now: "storage-failed", and
        # nothing is deleted or unmounted.
        box, vault = self.new_container("unreadable-destroy")
        box.mount(vault)
        (box.mountpoint / "kept.txt").write_text(MARKER)
        with self._mount_table_unreadable(), self.assertRaises(storage.StorageError) as ctx:
            box.destroy()
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertIn(os.strerror(errno.ENOMEM), str(ctx.exception))
        self.assertEqual(box.mount_kinds(), (True, False))  # still open
        self.assertEqual((box.mountpoint / "kept.txt").read_text(), MARKER)
        self.assertTrue((box.cipher / "gocryptfs.conf").is_file())
        box.unmount()

    def test_deleting_a_profile_deletes_nothing_through_a_file_system_mounted_after_its_look(self):
        # #991, point 1: destroy() looked at the mount table once and then walked, made writable and deleted P by its
        # path. A file system mounted at P after that look (an automounter, a process of the user's; a volume here) was
        # walked and its files deleted, before the removal of its mount point failed. Mounted between destroy()'s looks,
        # its last look sees it; mounted after them, when destroy() first acts on P by its path (main's walk, the
        # removal now), P is removed with a call that removes only an empty folder and fails on a mount point. "busy"
        # either way, with nothing deleted.
        for number, when in enumerate(("between its looks", "after its looks")):
            with self.subTest(when):
                box, vault = self.new_container(f"late-mount-{number}")
                late: list = []

                def mount_once(_box=box, _vault=vault, _late=late):
                    if not _late:
                        _late.append(True)
                        _box.mount(_vault)
                        (_box.mountpoint / "kept.txt").write_text(MARKER)

                if when == "between its looks":
                    real_mounted = storage.Container.mounted

                    def mounted(container, *args, _real=real_mounted, _mount=mount_once, **kwargs):
                        answer = _real(container, *args, **kwargs)
                        _mount()  # just after destroy()'s first look
                        return answer

                    patches = [mock.patch.object(storage.Container, "mounted", autospec=True, side_effect=mounted)]
                else:
                    real_walk, real_rmdir = os.walk, os.rmdir

                    def walk(top, *args, _real=real_walk, _box=box, _mount=mount_once, **kwargs):
                        if Path(top) == _box.mountpoint:
                            _mount()
                        return _real(top, *args, **kwargs)

                    def rmdir(path, *args, _real=real_rmdir, _box=box, _mount=mount_once, **kwargs):
                        if Path(path) == _box.mountpoint:
                            _mount()
                        return _real(path, *args, **kwargs)

                    patches = [mock.patch.object(storage.os, "walk", walk), mock.patch.object(storage.os, "rmdir", rmdir)]
                with contextlib.ExitStack() as stack:
                    for patch in patches:
                        stack.enter_context(patch)
                    with self.assertRaises(storage.StorageError) as ctx:
                        box.destroy()
                self.assertEqual(late, [True])
                self.assertEqual(ctx.exception.code, "busy")
                self.assertEqual((box.mountpoint / "kept.txt").read_text(), MARKER)
                self.assertTrue((box.cipher / "gocryptfs.conf").is_file())
                box.unmount()

    def test_deleting_a_profile_deletes_nothing_through_a_file_system_mounted_in_its_vault_folder(self):
        # #991: destroy() deleted P.vault by its path, through a file system mounted in it (at a folder inside it, or
        # at P.vault itself), whose files went. Anything mounted at or below P or P.vault is now "busy", read from the
        # mount table's mount point field alone and strictly, before P or P.vault is removed.
        for number, where in enumerate(("P.vault/extra", "P.vault", "P/extra")):
            with self.subTest(where):
                box, _vault = self.new_container(f"mounted-inside-{number}")
                top = {"P.vault": box.root, "P": box.mountpoint}[where.split("/")[0]]
                folder = top / "extra" if "/" in where else top
                os.chmod(box.mountpoint, 0o700)
                folder.mkdir(exist_ok=True)
                (folder / "kept.txt").write_text(MARKER)
                row = b"36 35 0:99 / " + mount_field(folder) + b" rw,nosuid - fuse.sshfs host:/home rw"
                with self._mount_table(row) as fusermount, self.assertRaises(storage.StorageError) as ctx:
                    box.destroy()
                self.assertEqual(ctx.exception.code, "busy")
                self.assertEqual(fusermount, [])
                self.assertEqual((folder / "kept.txt").read_text(), MARKER)
                self.assertTrue(box.mountpoint.is_dir())
                self.assertTrue((box.cipher / "gocryptfs.conf").is_file())

    def test_deleting_a_profile_deletes_nothing_through_a_file_system_mounted_in_its_vault_folder_after_its_look(self):
        # #991: with nothing mounted in P.vault at destroy()'s strict look, a file system mounted at a folder inside it
        # after that look (here as P is removed) was walked, made writable and deleted by path (shutil.rmtree), and only
        # its mount point's removal failed (EBUSY). P.vault is deleted through handles now, each folder's on the mount
        # P.vault's parent is on, by mount id alone (a Btrfs subvolume has a device of its own on the same mount): "busy",
        # and the files on that mount are kept.
        box, _vault = self.new_container("late-vault-mount")
        late: list = []
        real_rmdir = os.rmdir

        def rmdir(target, *args, **kwargs):
            if not late and Path(target) == box.mountpoint:
                late.append(self.mount_other(box.root / "extra"))
            return real_rmdir(target, *args, **kwargs)

        with mock.patch.object(storage.os, "rmdir", rmdir), self.assertRaises(storage.StorageError) as ctx:
            box.destroy()
        self.assertEqual(ctx.exception.code, "busy")
        self.assertEqual(len(late), 1)
        self.assertEqual(late[0].read_text(), MARKER)
        self.assertIn(str((box.root / "extra").resolve()), storage.mounted_paths())

    def test_deleting_the_vault_folder_goes_by_the_mount_id_of_each_folder(self):
        # #991: the deletion of P.vault goes through handles, and a folder in it is deleted only when its handle's mount id
        # (/proc/self/fdinfo) is the one of the folder that holds P.vault: a bind mount from the same disk has the same
        # device and another id, and an id that cannot be read is no proof of the same mount. Both are refused ("busy"
        # for a failed creation), with the files in that folder kept. The other mount is faked by the fdinfo alone.
        real_read, real_readlink = Path.read_bytes, os.readlink
        for number, how in enumerate(("another mount", "unreadable")):
            with self.subTest(how):
                box, _vault = self.new_container(f"mount-id-{number}")
                inside = box.root / "extra"
                inside.mkdir()
                (inside / "kept.txt").write_text(MARKER)
                target = os.fsencode(str(inside.resolve()))

                def read_bytes(path, _how=how, _target=target):
                    text = real_read(path)
                    handle = path.parent == Path("/proc/self/fdinfo") and real_readlink(f"/proc/self/fd/{path.name}")
                    if handle and os.fsencode(handle) == _target:
                        if _how == "unreadable":
                            raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), str(path))
                        text = re.sub(rb"(?m)^mnt_id:\s*\d+$", b"mnt_id:\t999999", text)
                    return text

                with (
                    mock.patch.object(Path, "read_bytes", autospec=True, side_effect=read_bytes),
                    self.assertRaises(storage.StorageError) as ctx,
                ):
                    box.destroy()
                self.assertEqual(ctx.exception.code, "busy")
                self.assertEqual((inside / "kept.txt").read_text(), MARKER)
                box.destroy()  # read as it is: the same mount, deleted
                self.assertFalse(box.root.exists())

    def test_deleting_the_vault_folder_keeps_a_file_system_mounted_there_after_the_folder_is_held(self):
        # #991 review: a file system mounted at a folder after the deletion took its handle is not what the handle holds,
        # so the mount id check passes; what is removed through that handle is the folder underneath, and the removal of
        # its name then fails on the mount point (EBUSY). That must stop the deletion ("busy" for a failed creation),
        # with the mount and its files kept. The other tests mount before the handle is taken, where the mount id alone
        # decides. Here a real file system is mounted right after the handle is taken: at a folder inside P.vault, and
        # at P.vault itself. The file in the folder underneath, taken through the handle, is gone once it is unmounted.
        real_mount_id = storage._mount_id
        for number, where in enumerate(("P.vault/extra", "P.vault")):
            with self.subTest(where):
                box, _vault = self.new_container(f"held-{number}")
                folder = box.root / "extra" if "/" in where else box.root
                folder.mkdir(exist_ok=True)
                (folder / "under.txt").write_text(MARKER)
                target = os.path.realpath(folder)
                late: list = []

                def mount_id(fd, _target=target, _late=late, _number=number, _folder=folder):
                    if not _late and os.readlink(f"/proc/self/fd/{fd}") == _target:
                        _late.append(None)  # once, set first: making the other file system may look again
                        _late[0] = self.mount_other(_folder, f"held-other-{_number}", nonempty=True)
                    return real_mount_id(fd)

                with mock.patch.object(storage, "_mount_id", mount_id), self.assertRaises(storage.StorageError) as ctx:
                    box.destroy()
                self.assertEqual(ctx.exception.code, "busy", str(ctx.exception))
                self.assertIn("it is kept", str(ctx.exception))
                self.assertEqual(len(late), 1)
                self.assertEqual(late[0].read_text(), MARKER)
                self.assertIn(target, storage.mounted_paths())
                unmount_under(Path(target), storage.mounted_paths())
                self.assertTrue(folder.is_dir())
                self.assertFalse((folder / "under.txt").exists())

    def test_deleting_the_vault_folder_stops_on_a_file_with_a_file_system_mounted_over_it(self):
        # #991 review: a file with a file system mounted over it (a bind mount over a file, which a unit test cannot make
        # without root) fails to be unlinked with EBUSY. Faked here for one file: the deletion stops ("busy" for a
        # failed creation) and keeps that file, as it keeps a folder with a mount on it.
        box, _vault = self.new_container("held-file")
        held = box.root / "held.txt"
        held.write_text(MARKER)
        real_unlink = os.unlink

        def unlink(path, *args, **kwargs):
            if path == "held.txt":
                raise OSError(errno.EBUSY, os.strerror(errno.EBUSY), path)
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(storage.os, "unlink", unlink), self.assertRaises(storage.StorageError) as ctx:
            box.destroy()
        self.assertEqual(ctx.exception.code, "busy")
        self.assertIn("it is kept", str(ctx.exception))
        self.assertEqual(held.read_text(), MARKER)

    def test_the_watcher_with_its_vault_folder_refused_unmounts_only_a_gocryptfs_volume_visible_at_its_folder(self):
        # #1129: `nulavio vault autolock` on a profile whose P.vault is refused went on past the refusal and unmounted
        # the top mount at P once its grace ended, the user's SSHFS too (started by hand there: the helper starts it
        # only with the profile's own volume visible at P). It now follows the lock request's rule (#1111, option 2):
        # a gocryptfs volume visible at P is unmounted, alone or over another file system, which stays; with anything
        # else visible there, it stops at its start, unmounts nothing and leaves the folder's mode as it is.
        volume = b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw"
        sshfs = b" rw,nosuid - fuse.sshfs host:/home rw"
        mounts = {  # what is at P: (rows, whether the watcher unmounts its top mount)
            "SSHFS alone": ([b"36 35 0:99 / {P}" + sshfs], False),
            "SSHFS over a gocryptfs volume": ([b"40 35 0:98 / {P}" + volume, b"41 40 0:99 / {P}" + sshfs], False),
            "a gocryptfs volume alone": ([b"40 35 0:98 / {P}" + volume], True),
            "a gocryptfs volume over SSHFS": ([b"36 35 0:99 / {P}" + sshfs, b"40 36 0:98 / {P}" + volume], True),
        }
        for number, (what, (rows, unmounts)) in enumerate(mounts.items()):
            with self.subTest(what):
                prof = self._refused_vault_folder(f"watched-{number}")
                table = [row.replace(b"{P}", mount_field(prof.path)) for row in rows]
                with self._mount_table(*table) as fusermount:
                    outcome = profiles.autolock(prof, grace=0, poll=0.01)
                    if unmounts:
                        self.assertEqual(outcome, "unused")
                        self.assertEqual(fusermount, [["-u", str(prof.path)]])  # once: the volume, not SSHFS
                        self.assertEqual(storage.mountinfo_lines(), table[:-1])
                    else:
                        self.assertEqual(outcome, "other-file-system")
                        self.assertEqual(fusermount, [])
                        self.assertEqual(storage.mountinfo_lines(), table)
                        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o700)

    def test_the_watcher_with_its_vault_folder_refused_looks_at_its_folder_again_before_it_unmounts(self):
        # #1129: a watcher already following the engine on a refused P.vault, with the volume alone at P when it
        # started, unmounted whatever was at P once the engine was gone. When the volume was replaced by another file
        # system meanwhile (unmounted and SSHFS mounted there), or covered by one, that file system went. The stack is
        # read again before every unmount attempt (the lock request's guard, #1127): it stops and unmounts nothing.
        # Replaced, no gocryptfs volume is left at P, and its look after the engine stops it as already locked (#1101);
        # covered, the guard refuses.
        volume = b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw"
        sshfs = b" rw,nosuid - fuse.sshfs host:/home rw"
        changes = {
            "the volume replaced by SSHFS": (
                lambda table, at: table.__setitem__(slice(None), [b"36 35 0:99 / " + at + sshfs]),
                "already-locked",
            ),
            "SSHFS mounted over the volume": (lambda table, at: table.append(b"41 40 0:99 / " + at + sshfs), "other-file-system"),
        }
        for number, (what, (change, expected)) in enumerate(changes.items()):
            with self.subTest(what):
                prof = self._refused_vault_folder(f"replaced-{number}")
                table = [b"40 35 0:98 / " + mount_field(prof.path) + volume]  # the volume alone, when the watcher starts
                looks = []

                def running_pid(_prof, *, strict=False, folder=None, table=table, looks=looks, change=change, prof=prof):
                    looks.append(strict)
                    if len(looks) == 1:
                        return 4242  # the engine: the watcher follows it
                    if len(looks) == 2:  # it exits, and the stack at P changes before the watcher unmounts
                        change(table, mount_field(prof.path))
                    return None

                with (
                    self._mount_table(live=table) as fusermount,
                    mock.patch.object(profile.Profile, "running_pid", autospec=True, side_effect=running_pid),
                ):
                    outcome = profiles.autolock(prof, grace=5, poll=0.01)
                self.assertEqual(outcome, expected)
                self.assertEqual(fusermount, [])
                self.assertIn(b"fuse.sshfs", table[-1])  # the user's SSHFS still mounted
                self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o700)

    def test_the_watcher_reads_whether_its_vault_folder_is_refused_again_before_it_unmounts(self):
        # #1185: the watcher read whether P.vault is refused once, at its start. With P.vault in order then, and turned
        # into a link while it followed the engine, it ran without #1129's guard: the volume replaced by another file
        # system (or covered by one) meanwhile, that file system was unmounted, where a lock request would refuse. The
        # refusal is read again before each unmount attempt, and the guard applies whenever it is refused then.
        # Replaced, no gocryptfs volume is left at P, and its look after the engine stops it as already locked (#1101);
        # covered, the guard refuses.
        volume = b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw"
        sshfs = b" rw,nosuid - fuse.sshfs host:/home rw"
        changes = {
            "the volume replaced by SSHFS": (
                lambda table, at: table.__setitem__(slice(None), [b"36 35 0:99 / " + at + sshfs]),
                "already-locked",
            ),
            "SSHFS mounted over the volume": (lambda table, at: table.append(b"41 40 0:99 / " + at + sshfs), "other-file-system"),
        }
        for number, (what, (change, expected)) in enumerate(changes.items()):
            with self.subTest(what):
                prof, _ = self.encrypted_profile(f"flipped-{number}")
                root = storage.Container(prof.path).root
                self.assertFalse(profiles._refused(storage.Container(prof.path)))  # in order when the watcher starts
                table = [b"40 35 0:98 / " + mount_field(prof.path) + volume]  # the volume alone, when the watcher starts
                mode = stat.S_IMODE(os.stat(prof.path).st_mode)
                looks = []

                def running_pid(
                    _prof, *, strict=False, folder=None, table=table, looks=looks, change=change, prof=prof, root=root
                ):
                    looks.append(strict)
                    if len(looks) == 1:
                        return 4242  # the engine: the watcher follows it
                    if len(looks) == 2:  # it exits; P.vault becomes a link and the stack at P changes before the unmount
                        os.rename(root, root.with_name(root.name + ".aside"))
                        os.symlink(self.tmp / "nowhere", root)
                        change(table, mount_field(prof.path))
                    return None

                with (
                    self._mount_table(live=table) as fusermount,
                    mock.patch.object(profile.Profile, "running_pid", autospec=True, side_effect=running_pid),
                ):
                    outcome = profiles.autolock(prof, grace=5, poll=0.01)
                self.assertGreaterEqual(len(looks), 2)  # the flip did happen, mid-watch
                self.assertTrue(root.is_symlink())
                self.assertEqual(outcome, expected)
                self.assertEqual(fusermount, [])
                self.assertIn(b"fuse.sshfs", table[-1])  # the user's SSHFS still mounted
                self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), mode)

    def test_a_lock_and_watcher_refuse_a_link_at_the_profile_folder_with_no_staging_entry(self):
        # #1459: with no P.plaintext-migrating staging entry, lock() and autolock() followed a symlink at P through
        # resolved_folder() and acted on whatever was mounted where it led. Both now refuse a link at P before any
        # look at the mount table, any fusermount call, or any engine signal.
        prof, _ = self.encrypted_profile("linked-p")
        target = self.tmp / "elsewhere"
        target.mkdir()
        os.rename(prof.path, prof.path.with_name("linked-p-real"))
        os.symlink(target, prof.path)
        self.assertFalse(prof.path.with_name(prof.path.name + ".plaintext-migrating").exists())
        table = [b"40 35 0:98 / " + mount_field(target) + b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw"]
        for name, call in (
            ("lock", lambda: profiles.lock(prof, force=True)),
            ("autolock", lambda: profiles.autolock(prof, grace=5, poll=0.01)),
        ):
            with (
                self.subTest(name),
                self._mount_table(*table) as fusermount,
                mock.patch.object(storage, "mountinfo_lines", side_effect=AssertionError("mount table must not be read")),
                mock.patch.object(profile.Profile, "running_pid", side_effect=AssertionError("engine must not be signalled")),
            ):
                with self.assertRaises(storage.StorageError) as ctx:
                    call()
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertEqual(fusermount, [])
                self.assertTrue(prof.path.is_symlink())
                self.assertEqual(os.readlink(prof.path), str(target))
                self.assertTrue(target.is_dir())

    def test_a_lock_keeps_its_vault_folder_refusal_when_the_link_goes_away_mid_lock(self):
        # #1465: lock() checked P.vault in container(closing=True) and then asked _refused(box) again. If the P.vault
        # link went away between those two looks while SSHFS covered the profile's volume, _refused() returned False
        # and #1001's lock unmounted the user's SSHFS. One look in _container() now decides for the whole lock request.
        prof = self._refused_vault_folder("vanishing-link")
        root = storage.Container(prof.path).root
        self.assertTrue(root.is_symlink())
        table = [
            b"40 35 0:98 / " + mount_field(prof.path) + b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw",
            b"41 40 0:99 / " + mount_field(prof.path) + b" rw,nosuid - fuse.sshfs host:/home rw",
        ]
        real_check = storage.Container.check_root

        def check_root_then_remove(container_self):
            try:
                return real_check(container_self)
            except storage.UnsafeVaultPath:
                if container_self.root == root and root.is_symlink():
                    root.unlink()  # P.vault link disappears immediately after container() refuses it
                raise

        with (
            self._mount_table(live=table) as fusermount,
            mock.patch.object(storage.Container, "check_root", check_root_then_remove),
            mock.patch.object(profile.Profile, "running_pid", return_value=None),
        ):
            with self.assertRaises(profiles.OtherFileSystem):
                profiles.lock(prof)
            self.assertEqual(fusermount, [])
            self.assertIn(b"fuse.sshfs", table[-1])
            self.assertFalse(root.exists())

    def test_the_watcher_with_its_vault_folder_refused_stops_when_its_unmount_cannot_read_the_mount_table(self):
        # #1059: the watcher's unmount read the table leniently, so with it unreadable at that look (ENOMEM) no unmount
        # was tried and the watcher said it had locked the profile. That look is strict now. With P.vault refused, a
        # table that cannot be read there stops the watcher with storage-failed, as its looks at the stack do (#1129):
        # nothing is unmounted, and the volume stays as the error says.
        prof = self._refused_vault_folder("unreadable-unmount")
        table = [b"40 35 0:98 / " + mount_field(prof.path) + b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw"]
        real_unmount, armed = storage.Container.unmount, []

        def unmount(container, *args, **kwargs):
            armed.append(True)
            return real_unmount(container, *args, **kwargs)

        with self._mount_table(*table) as fusermount:
            faked = storage.mountinfo_lines

            def mountinfo_lines(*, strict=False):
                if armed and len(armed) == 1:
                    armed.append(True)  # the unmount's first look only
                    if strict:
                        raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), "/proc/self/mountinfo")
                    return []  # as paths.mountinfo_lines reads a table it cannot read, leniently
                return faked(strict=strict)

            with (
                mock.patch.object(storage, "mountinfo_lines", side_effect=mountinfo_lines),
                mock.patch.object(storage.Container, "unmount", autospec=True, side_effect=unmount),
                self.assertRaises(storage.StorageError) as ctx,
            ):
                profiles.autolock(prof, grace=0, poll=0.01)
            self.assertEqual(ctx.exception.code, "storage-failed")
            self.assertIn(f"could not check whether profile '{prof.name}' is mounted", str(ctx.exception))
            self.assertEqual(fusermount, [])
            self.assertEqual(storage.mountinfo_lines(), table)

    def test_the_watcher_whose_vault_folder_is_refused_mid_watch_stops_when_its_unmount_cannot_read_the_mount_table(
        self,
    ):
        # #1185 review: the unmount's "table cannot be read" handler reads the refusal again too, not only at the
        # start. P.vault in order when the watcher starts, turned into a link while it follows the engine, and the
        # unmount's first strict look meets ENOMEM: the watcher stops with storage-failed, as with P.vault refused from
        # the start (#1129), where read once at the start it looked again and unmounted.
        prof, _ = self.encrypted_profile("flipped-unreadable")
        root = storage.Container(prof.path).root
        self.assertFalse(profiles._refused(storage.Container(prof.path)))  # in order when the watcher starts
        table = [b"40 35 0:98 / " + mount_field(prof.path) + b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw"]
        real_unmount, armed, looks = storage.Container.unmount, [], []

        def running_pid(_prof, *, strict=False, folder=None):
            looks.append(strict)
            if len(looks) == 1:
                return 4242  # the engine: the watcher follows it
            if len(looks) == 2:  # it exits, and P.vault becomes a link before the unmount
                os.rename(root, root.with_name(root.name + ".aside"))
                os.symlink(self.tmp / "nowhere", root)
            return None

        def unmount(container, *args, **kwargs):
            armed.append(True)
            return real_unmount(container, *args, **kwargs)

        with self._mount_table(live=table) as fusermount:
            faked = storage.mountinfo_lines

            def mountinfo_lines(*, strict=False):
                if armed and len(armed) == 1:
                    armed.append(True)  # the unmount's first look only
                    if strict:
                        raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), "/proc/self/mountinfo")
                    return []  # as paths.mountinfo_lines reads a table it cannot read, leniently
                return faked(strict=strict)

            with (
                mock.patch.object(profile.Profile, "running_pid", autospec=True, side_effect=running_pid),
                mock.patch.object(storage, "mountinfo_lines", side_effect=mountinfo_lines),
                mock.patch.object(storage.Container, "unmount", autospec=True, side_effect=unmount),
                self.assertRaises(storage.StorageError) as ctx,
            ):
                profiles.autolock(prof, grace=5, poll=0.01)
            self.assertGreaterEqual(len(looks), 2)  # the flip did happen, mid-watch
            self.assertTrue(root.is_symlink())
            self.assertGreaterEqual(len(armed), 2)  # the unmount's look met the unreadable table
            self.assertEqual(ctx.exception.code, "storage-failed")
            self.assertIn(f"could not check whether profile '{prof.name}' is mounted", str(ctx.exception))
            self.assertEqual(fusermount, [])
            self.assertEqual(storage.mountinfo_lines(), table)

    def test_nulavio_vault_lock_names_the_file_system_it_leaves_at_a_folder_whose_vault_folder_is_refused(self):
        # `nulavio vault lock` says every storage-failed in one generic line; this refusal names what is mounted at P,
        # so that the user can unmount it themselves (#1111). A type the table holds is said in printable ASCII only.
        prof, _ = self.encrypted_profile()
        root = storage.Container(prof.path).root
        os.rename(root, root.with_name(root.name + ".aside"))
        os.symlink(self.tmp / "nowhere", root)
        row = b"36 35 0:99 / " + mount_field(prof.path) + b" rw,nosuid - fuse.ss\x1b[2Jhfs host:/home rw"
        stderr, stdout = io.StringIO(), io.StringIO()
        with (
            self._mount_table(row) as fusermount,
            mock.patch.object(vault_cli, "no_core_dumps"),  # this test process, not a `nulavio vault` one
            contextlib.redirect_stderr(stderr),
            contextlib.redirect_stdout(stdout),
        ):
            code = vault_cli.cmd(argparse.Namespace(vault_cmd="lock", name=prof.name, path=None, force=False))
            self.assertEqual(fusermount, [])
        self.assertEqual((code, stdout.getvalue()), (1, ""))
        said = stderr.getvalue().strip().splitlines()
        self.assertEqual(len(said), 1)
        self.assertIn("fuse.ss?[2Jhfs", said[0])
        self.assertNotIn("\x1b", said[0])
        self.assertIn(f"'{prof.name}'", said[0])

    def test_a_lock_request_on_an_open_profile_whose_vault_folder_is_gone_still_unmounts_its_volume(self):
        # The profile is open (its gocryptfs volume mounted at P) and P.vault is renamed away: with no P.vault, the
        # profile read as plain, and a lock request answered not-encrypted and left the decrypted volume mounted,
        # where main unmounted it (#970 review). A gocryptfs volume at P, by its type alone, keeps the lock as on
        # main. Covered by another file system mounted over it, the lock still runs, and unmounts that file system and
        # then the volume under it (two `fusermount3 -u P`), where main took only the top mount (#1001).
        requests = {
            "nulavio vault lock": lambda prof: profiles.lock(prof),
            "the end of a supervised run": lambda prof: profiles.lock(prof, after_exit=True),
            "the helper's lock": lambda prof: vault_cli.api_request({"op": "lock", "path": str(prof.path)}),
            "the watcher": lambda prof: profiles.autolock(prof, grace=0, poll=0.01),
        }
        for covered in (False, True):
            for number, (name, request) in enumerate(requests.items()):
                with self.subTest(name, covered=covered):
                    prof, _ = self.encrypted_profile(f"open-{int(covered)}-{number}")
                    root = storage.Container(prof.path).root
                    os.rename(root, root.with_name(root.name + ".aside"))
                    target = mount_field(prof.path)
                    rows = [b"40 35 0:98 / " + target + b" rw,nosuid - fuse.gocryptfs /elsewhere/cipher rw"]
                    if covered:
                        rows.append(b"41 40 0:99 / " + target + b" rw,nosuid - fuse.sshfs host:/home rw")
                    with self._mount_table(*rows) as fusermount:
                        outcome = request(prof)
                        self.assertNotEqual(outcome, "not-encrypted")
                        self.assertEqual(fusermount, [["-u", str(prof.path)]] * len(rows))  # the cover, then the volume
                        self.assertEqual(storage.mountinfo_lines(), [])

    def test_a_lock_request_while_the_vault_folder_comes_back_and_the_volume_goes_is_not_a_plain_profile(self):
        # An open profile whose P.vault was moved aside: a lock request finds no P.vault, and before it reads the
        # mount table the user puts P.vault back and a watcher unmounts the volume. The profile was protected
        # throughout and is now locked: the request answers as on main (nothing left to unmount), not
        # not-encrypted (#996 review, round 2). P.vault is looked up again after the mount table says nothing.
        requests = {
            "nulavio vault lock": (lambda prof: profiles.lock(prof), None),
            "the end of a supervised run": (lambda prof: profiles.lock(prof, after_exit=True), None),
            "the helper's lock": (lambda prof: vault_cli.api_request({"op": "lock", "path": str(prof.path)}), {"locked": True}),
            "the watcher": (lambda prof: profiles.autolock(prof, grace=0, poll=0.01), "already-locked"),
        }
        for number, (name, (request, expected)) in enumerate(requests.items()):
            with self.subTest(name):
                prof, _ = self.encrypted_profile(f"back-{number}")
                root = storage.Container(prof.path).root
                aside = root.with_name(root.name + ".aside")
                os.rename(root, aside)

                def mount_table(aside=aside, root=root, **_kw):
                    # Read after the lookup that found no P.vault: by then P.vault is back and the watcher has
                    # unmounted the volume, so the table has no row at P.
                    if aside.exists():
                        os.rename(aside, root)
                    return []

                with mock.patch.object(storage, "mountinfo_lines", side_effect=mount_table):
                    try:
                        outcome = request(prof)
                    except VaultError as exc:
                        outcome = exc.code
                self.assertTrue(root.is_dir())
                self.assertEqual(outcome, expected)

    def test_the_check_for_a_gocryptfs_volume_reads_the_type_of_the_rows_at_the_folder_not_their_source(self):
        # gocryptfs_mounted() is told by the type field alone. The rows at P are read with their source as the table
        # writes it: only serves_own_volume() unescapes and decodes a source, to compare it (#996 review, round 3).
        prof = profile.create("sources")
        box = storage.Container(prof.path)
        target = mount_field(prof.path)
        rows = (
            b"40 35 0:98 / " + target + b" rw,nosuid - fuse.gocryptfs /else\\040where/cipher rw",
            b"41 40 0:99 / " + target + b" rw,nosuid - fuse.sshfs host:/home\\040dir rw",
        )
        unescaped, real = [], storage.unescape_mount_field

        def unescape(field):
            unescaped.append(field)
            return real(field)

        with self._mount_table(*rows), mock.patch.object(storage, "unescape_mount_field", side_effect=unescape):
            self.assertTrue(box.gocryptfs_mounted())
            self.assertEqual(unescaped, [target, target])  # the mount point of each row, never a source
            self.assertFalse(box.serves_own_volume())  # the visible row is SSHFS: no source is compared
            unescaped.clear()
            with self._mount_table(rows[0]):
                self.assertFalse(box.serves_own_volume())  # visible, but from another cipher folder
            self.assertEqual(unescaped, [target, b"/else\\040where/cipher"])

    # -- #984: status, the run path and an unlock of an open profile go by the mount's type ------------------------

    def _gocryptfs_row(self, prof: profile.Profile, mount_id: bytes = b"40", parent: bytes = b"35") -> bytes:
        target, cipher = mount_field(prof.path), mount_field(storage.Container(prof.path).cipher)
        return mount_id + b" " + parent + b" 0:98 / " + target + b" rw,nosuid - fuse.gocryptfs " + cipher + b" rw"

    def _other_mounts(self, prof: profile.Profile) -> dict[str, list[bytes]]:
        """Another file system at P: alone, and over the profile's volume there."""
        over = b"41 40 0:99 / " + mount_field(prof.path) + b" rw,nosuid - fuse.sshfs host:/home rw"
        return {"alone": [self._sshfs_row(prof)], "over the volume": [self._gocryptfs_row(prof), over]}

    def test_status_reads_another_file_system_at_a_protected_profiles_folder_as_locked(self):
        # SSHFS mounted at P of a protected, locked profile: status said `locked: false`, and the Shell took the
        # profile for unlocked. Only a gocryptfs volume at P reads as unlocked; one covered by another file system
        # is still decrypted, so it still does.
        prof, _ = self.encrypted_profile()
        other = self._other_mounts(prof)
        cases = {
            "nothing mounted": ([], True, False),
            "another file system alone": (other["alone"], True, True),
            "the volume alone": ([self._gocryptfs_row(prof)], False, False),
            "the volume covered by another file system": (other["over the volume"], False, True),
        }
        for name, (rows, locked, other_mount) in cases.items():
            with self.subTest(name), self._mount_table(*rows):
                state = profiles.status(prof)
                self.assertEqual(state["locked"], locked)
                self.assertEqual(state["open_without_engine"], not locked)
                self.assertEqual(state.get("other_mount", False), other_mount)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    vault_cli._status(argparse.Namespace(name=prof.name, path=None, json=False))
                self.assertEqual(", other mount" in out.getvalue(), other_mount)
                self.assertTrue(out.getvalue().startswith(f"{prof.name:16} {'locked' if locked else 'OPEN'}"))

    def test_nulavio_run_starts_no_engine_on_another_file_system_at_a_protected_profiles_folder(self):
        # `locked = ... not container.mounted()`: with SSHFS at P, `nulavio run` took the profile for open and started
        # the engine on that file system. It now says so in one line and starts nothing; nothing is unmounted.
        from nulavio_launcher import cli as launcher_cli

        prof, _ = self.encrypted_profile()
        cases = {**self._other_mounts(prof), "the volume alone": [self._gocryptfs_row(prof)], "nothing mounted": []}
        for name, rows in cases.items():
            stderr = io.StringIO()
            with (
                self.subTest(name),
                mock.patch.dict(os.environ, self.fake_engine()),
                self._mount_table(*rows) as fusermount,
                mock.patch.object(launcher_cli, "_run", return_value=0) as run,
                mock.patch.object(launcher_cli, "_run_encrypted", return_value=0) as run_encrypted,
                contextlib.redirect_stderr(stderr),
            ):
                code = launcher_cli.main(["run", "--profile", prof.name])
                self.assertEqual(fusermount, [])
                if name == "the volume alone":
                    self.assertEqual((code, run.call_count, run_encrypted.call_count), (0, 1, 0))  # open: run as it is
                elif name == "nothing mounted":
                    self.assertEqual((code, run.call_count, run_encrypted.call_count), (0, 0, 1))  # locked: unlock first
                else:
                    self.assertEqual((code, run.call_count, run_encrypted.call_count), (1, 0, 0))
                    message = stderr.getvalue().strip().splitlines()
                    self.assertEqual(len(message), 1, message)
                    self.assertIn("another file system is mounted", message[0])

    def test_status_and_nulavio_run_never_take_another_folders_volume_at_a_profiles_folder_for_it(self):
        # #1438, after #801: `status` and `nulavio run` went by the mount table's type alone (mount_kinds), so a lone
        # gocryptfs volume of another encrypted folder mounted at P read as the profile unlocked, and `nulavio run`
        # started the engine on it, which wrote into that folder's volume. By the rule an unlock goes by, only the
        # profile's own volume (served from P.vault/cipher) is the open profile: anything else reads as locked with
        # `other_mount`, and `nulavio run` starts nothing and says so in one line. Nothing is unmounted.
        from nulavio_launcher import cli as launcher_cli

        prof, _ = self.encrypted_profile()
        for name, rows in self._foreign_volumes(prof).items():
            stderr, out = io.StringIO(), io.StringIO()
            with (
                self.subTest(name),
                mock.patch.dict(os.environ, self.fake_engine()),
                self._mount_table(*rows) as fusermount,
                mock.patch.object(launcher_cli, "_run", return_value=0) as run,
                mock.patch.object(launcher_cli, "_run_encrypted", return_value=0) as run_encrypted,
                contextlib.redirect_stderr(stderr),
            ):
                box = profiles.container(prof)
                self.assertEqual(box.mount_kinds(), (False, True))
                self.assertEqual(box.mount_kinds(strict=True), (False, True))
                state = profiles.status(prof)
                self.assertEqual((state["locked"], state["open_without_engine"], state["running"]), (True, False, False))
                self.assertTrue(state.get("other_mount"), state)
                with contextlib.redirect_stdout(out):
                    vault_cli._status(argparse.Namespace(name=prof.name, path=None, json=False))
                self.assertTrue(out.getvalue().startswith(f"{prof.name:16} locked"), out.getvalue())
                self.assertIn(", other mount", out.getvalue())
                code = launcher_cli.main(["run", "--profile", prof.name])
                self.assertEqual((code, run.call_count, run_encrypted.call_count, fusermount), (1, 0, 0, []))
                message = stderr.getvalue().strip().splitlines()
                self.assertEqual(len(message), 1, message)
                self.assertIn("nothing was started", message[0])
        # The profile's own volume visible at P, over another folder's, is the open profile, as for an unlock.
        under = self._foreign_volumes(prof)["another encrypted folder"][0]
        own_over = [under, self._gocryptfs_row(prof, b"41", b"40")]
        with (
            mock.patch.dict(os.environ, self.fake_engine()),
            self._mount_table(*own_over),
            mock.patch.object(launcher_cli, "_run", return_value=0) as run,
            mock.patch.object(launcher_cli, "_run_encrypted", return_value=0) as run_encrypted,
        ):
            self.assertIsNone(profiles.container(prof).own_volume_refusal())
            self.assertEqual(profiles.container(prof).mount_kinds(strict=True), (True, False))
            self.assertFalse(profiles.status(prof)["locked"])
            self.assertEqual(launcher_cli.main(["run", "--profile", prof.name]), 0)
            self.assertEqual((run.call_count, run_encrypted.call_count), (1, 0))

    def test_nulavio_run_looks_again_for_another_folders_volume_before_it_starts_the_engine(self):
        # #1438: the last look before the engine starts (#1013) went by the type alone too. The profile's own volume
        # at P when `nulavio run` first looked, another encrypted folder's volume in its place once the Guard's audit
        # is done: the start is refused in one line and no engine starts.
        from nulavio_launcher import cli as launcher_cli

        prof, _ = self.encrypted_profile()
        profiles.unlock(prof, password=PASSWORD).lock()  # open, as `nulavio vault unlock` leaves it
        elsewhere = self.tmp / "else where" / "cipher"
        real_lines, real_guard = storage.mountinfo_lines, launcher_cli._guard_allows
        audited, starts = [], []

        def lines(**kwargs):
            table = real_lines(**kwargs)
            if not audited:
                return table
            swapped = []
            for line in table:
                before, _, after = line.partition(b" - ")
                if before.split(b" ")[4:5] == [mount_field(prof.path)]:
                    fields = after.split(b" ")
                    line = before + b" - " + b" ".join([fields[0], mount_field(elsewhere), *fields[2:]])
                swapped.append(line)
            return swapped

        def audit(*args, **kwargs):
            allowed = real_guard(*args, **kwargs)
            audited.append(True)
            return allowed

        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, self.fake_engine()),
            mock.patch.object(storage, "mountinfo_lines", side_effect=lines),
            mock.patch.object(launcher_cli, "_guard_allows", side_effect=audit),
            mock.patch.object(launcher_cli.os, "execve", side_effect=lambda _path, argv, _env: starts.append(list(argv))),
            contextlib.redirect_stderr(stderr),
        ):
            code = launcher_cli.main(["run", "--profile", prof.name, "--engine-output"])
            self.assertEqual(profiles.container(prof).mount_kinds(), (False, True))
        self.assertEqual((code, starts, audited), (1, [], [True]))
        message = stderr.getvalue().strip().splitlines()
        self.assertEqual(len(message), 1, message)
        self.assertIn("nothing was started", message[0])
        self.assertTrue(profiles.container(prof).serves_own_volume())  # nothing was unmounted
        profiles.lock(prof)

    # -- #1013: `nulavio run` looks at the mount table again right before it starts the engine ---------------------

    @contextlib.contextmanager
    def _cover_during_the_audit(self, prof: profile.Profile, *, when: str = "audit", change: str = "cover"):
        """The real mount table, plus another file system (SSHFS) mounted over P from the Guard's audit on: after
        cmd_run's look at P, while `_run` prepares the start. Its fusermount takes the cover away and runs nothing;
        any other command runs as it is. Yields (the fusermount command lines run, the engine starts asked for: an
        os.execve or a supervised Popen, neither of which runs).

        `when="in-use check"`: the cover comes later, in `_run`'s last look at whether the profile is in use, after the
        audit (#1042 review). `change="lock"`: no cover; once the audit is done, `nulavio vault lock` unmounts the
        volume instead (#1042 review)."""
        from nulavio_launcher import cli as launcher_cli

        real_lines, real_run, real_popen = storage.mountinfo_lines, subprocess.run, subprocess.Popen
        cover: list[bytes] = []
        calls: list[list[str]] = []
        starts: list[list[str]] = []
        audited: list[bool] = []
        real_guard, real_in_use = launcher_cli._guard_allows, profile.Profile.require_not_running

        def add_cover():
            if not cover:
                volume = next(line for line in real_lines() if b" " + mount_field(prof.path) + b" " in line)
                cover.append(
                    b"9999 " + volume.split(b" ")[0] + b" 0:99 / " + mount_field(prof.path) + b" rw - fuse.sshfs host:/home rw"
                )

        def audit_then_cover(*args, **kwargs):
            if change == "cover" and when == "audit":
                add_cover()
            allowed = real_guard(*args, **kwargs)
            audited.append(True)
            if change == "lock":
                profiles.lock(prof)
            return allowed

        def in_use_check(self_):
            if change == "cover" and when == "in-use check" and audited:
                add_cover()
            return real_in_use(self_)

        def run(argv, *args, **kwargs):
            if Path(argv[0]).name.startswith("fusermount") and cover:
                calls.append([str(a) for a in argv[1:]])
                cover.pop()
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            return real_run(argv, *args, **kwargs)

        def popen(argv, *args, **kwargs):
            if kwargs.get("start_new_session"):  # the supervised engine (#1013); nothing else starts one
                starts.append(list(argv))
                return mock.Mock(returncode=0, wait=mock.Mock(return_value=0))
            return real_popen(argv, *args, **kwargs)

        # With `change="lock"` nothing is added to the real table, so a handle on P reaches what the kernel says: the
        # faked reach (faked_reach, equal to every row's id) has no row at P to stand for once the volume is gone, and
        # the bare-folder look of the run's own lock would take the table's last row for the mount P is on (#1496).
        real_reach = mock.patch.object(storage, "reached_mount_id", side_effect=storage._mount_id)
        with (
            mock.patch.object(storage, "mountinfo_lines", side_effect=lambda **kw: real_lines(**kw) + cover),
            real_reach if change == "lock" else contextlib.nullcontext(),
            mock.patch.object(storage.subprocess, "run", side_effect=run),
            mock.patch.object(launcher_cli, "_guard_allows", side_effect=audit_then_cover),
            mock.patch.object(profile.Profile, "require_not_running", autospec=True, side_effect=in_use_check),
            mock.patch.object(launcher_cli.subprocess, "Popen", side_effect=popen),
            mock.patch.object(launcher_cli.os, "execve", side_effect=lambda _path, argv, _env: starts.append(list(argv))),
        ):
            yield calls, starts

    def test_nulavio_run_looks_again_before_it_starts_the_engine_of_an_open_profile(self):
        # cmd_run looked at P once, and `_run` then prepared the profile and started the engine on whatever was at P
        # by then: SSHFS mounted over the open volume meanwhile was what the engine opened. `_run` now asks the mount
        # table again as its last step, and refuses in the same one line; the volume and the cover stay as they are.
        from nulavio_launcher import cli as launcher_cli

        prof, _ = self.encrypted_profile()
        profiles.unlock(prof, password=PASSWORD).lock()  # open, as `nulavio vault unlock` leaves it
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, self.fake_engine()),
            self._cover_during_the_audit(prof) as (fusermount, starts),
            contextlib.redirect_stderr(stderr),
        ):
            code = launcher_cli.main(["run", "--profile", prof.name, "--engine-output"])
            self.assertEqual(profiles.container(prof).mount_kinds(), (True, True))  # nothing was unmounted
        self.assertEqual((code, starts, fusermount), (1, [], []))
        message = stderr.getvalue().strip().splitlines()
        self.assertEqual(len(message), 1, message)
        self.assertIn("another file system is mounted", message[0])
        self.assertTrue(profiles.container(prof).gocryptfs_mounted())

    def test_nulavio_run_looks_again_before_it_starts_the_engine_after_a_supervised_unlock(self):
        # A locked profile: `_run_encrypted` unlocked it and handed P to `_run` without asking the mount table again.
        # The same last look refuses a cover that came after the unlock, in the same one line, and the supervised
        # run's lock follows as for any run: it unmounts the cover and then the volume under it (#1001).
        from nulavio_launcher import cli as launcher_cli

        prof, _ = self.encrypted_profile()
        self.assertEqual(profiles.container(prof).mount_kinds(), (False, False))  # locked: the supervised route
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, self.fake_engine()),
            self._cover_during_the_audit(prof) as (fusermount, starts),
            mock.patch.object(sys, "stdin", io.StringIO(PASSWORD + "\n")),
            contextlib.redirect_stderr(stderr),
        ):
            code = launcher_cli.main(["run", "--profile", prof.name, "--password-stdin", "--engine-output"])
        self.assertEqual((code, starts), (1, []))
        self.assertEqual(fusermount, [["-u", str(prof.path)]])  # the cover; the volume went by the real fusermount
        # Not only the top mount: the volume under it is unmounted too and the folder locked (#1001), where it stayed
        # open without an engine (#1013).
        self.assertEqual(profiles.container(prof).mount_kinds(), (False, False))
        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), storage.LOCKED_MODE)
        message = stderr.getvalue().strip().splitlines()
        self.assertEqual(len(message), 1, message)
        self.assertIn("another file system is mounted", message[0])

    def test_nulavio_run_looks_at_the_mount_table_after_its_last_in_use_check(self):
        # #1042 review: the last look came before `_run`'s last check that the profile is not in use, which reads the
        # lock under P: a cover mounted during that check was not seen. The look now comes after it, right before the
        # launch is logged and the engine started.
        from nulavio_launcher import cli as launcher_cli

        prof, _ = self.encrypted_profile()
        profiles.unlock(prof, password=PASSWORD).lock()  # open, as `nulavio vault unlock` leaves it
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, self.fake_engine()),
            self._cover_during_the_audit(prof, when="in-use check") as (fusermount, starts),
            contextlib.redirect_stderr(stderr),
        ):
            code = launcher_cli.main(["run", "--profile", prof.name, "--engine-output"])
            self.assertEqual(profiles.container(prof).mount_kinds(), (True, True))  # nothing was unmounted
        self.assertEqual((code, starts, fusermount), (1, [], []))
        message = stderr.getvalue().strip().splitlines()
        self.assertEqual(len(message), 1, message)
        self.assertIn("another file system is mounted", message[0])

    def test_nulavio_run_starts_no_engine_on_a_profile_locked_since_it_looked(self):
        # #1042 review: the last look read only whether another file system was at P. A `nulavio vault lock` after
        # the audit left P bare and read-only (0500), and the engine was started on it (a dry run printed its
        # command). The look now also asks for the volume, and refuses in one line without it.
        from nulavio_launcher import cli as launcher_cli

        prof, _ = self.encrypted_profile()
        for dry_run in ([], ["--dry-run"]):
            with self.subTest(dry_run=dry_run):
                profiles.unlock(prof, password=PASSWORD).lock()  # open, as `nulavio vault unlock` leaves it
                stderr, stdout = io.StringIO(), io.StringIO()
                with (
                    mock.patch.dict(os.environ, self.fake_engine()),
                    self._cover_during_the_audit(prof, change="lock") as (fusermount, starts),
                    contextlib.redirect_stderr(stderr),
                    contextlib.redirect_stdout(stdout),
                ):
                    code = launcher_cli.main(["run", "--profile", prof.name, "--engine-output", *dry_run])
                self.assertEqual((code, starts, fusermount, stdout.getvalue()), (1, [], [], ""))
                self.assertEqual(profiles.container(prof).mount_kinds(), (False, False))
                message = stderr.getvalue().strip().splitlines()
                self.assertEqual(len(message), 1, message)
                self.assertIn("was locked", message[0])

    def test_nulavio_run_starts_no_engine_on_a_profile_locked_since_a_supervised_unlock(self):
        # The same refusal on the other route: `_run_encrypted` unlocked the profile, and a `nulavio vault lock` after
        # the audit took the volume away. No engine starts; the supervised run's own lock finds nothing to unmount and
        # adds no second line (#1042 review).
        from nulavio_launcher import cli as launcher_cli

        prof, _ = self.encrypted_profile()
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, self.fake_engine()),
            self._cover_during_the_audit(prof, change="lock") as (fusermount, starts),
            mock.patch.object(sys, "stdin", io.StringIO(PASSWORD + "\n")),
            contextlib.redirect_stderr(stderr),
        ):
            code = launcher_cli.main(["run", "--profile", prof.name, "--password-stdin", "--engine-output"])
        self.assertEqual((code, starts, fusermount), (1, [], []))
        self.assertEqual(profiles.container(prof).mount_kinds(), (False, False))
        message = stderr.getvalue().strip().splitlines()
        self.assertEqual(len(message), 1, message)
        self.assertIn("was locked", message[0])

    @contextlib.contextmanager
    def _last_look_fails(self, prof: profile.Profile, failure: str):
        """`_run`'s last look at P fails once, right after its last in-use check: `failure="mount table"`, reading
        /proc/self/mountinfo raises ENOMEM (as paths.mountinfo_lines reads it); `failure="link loop"`, resolving P
        raises RuntimeError, as Python 3.11 and 3.12 do on a symbolic link loop. Only that one read fails: a supervised
        run's lock then reads as it would. Yields the engine starts asked for (an os.execve or a supervised Popen,
        neither of which runs)."""
        from nulavio_launcher import cli as launcher_cli

        armed: list[bool] = []
        starts: list[list[str]] = []
        real_in_use, real_read, real_resolve, real_popen = (
            profile.Profile.require_not_running, Path.read_bytes, Path.resolve, subprocess.Popen,
        )  # fmt: skip

        def in_use_check(self_):
            result = real_in_use(self_)
            armed.append(True)
            return result

        def read_bytes(path):
            if failure == "mount table" and armed and path == Path("/proc/self/mountinfo"):
                armed.clear()
                raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), str(path))
            return real_read(path)

        def resolve(path, *args, **kwargs):
            if failure == "link loop" and armed and path == prof.path:
                armed.clear()
                raise RuntimeError(f"Symlink loop from {str(path)!r}")
            return real_resolve(path, *args, **kwargs)

        def popen(argv, *args, **kwargs):
            if kwargs.get("start_new_session"):  # the supervised engine; nothing else starts one
                starts.append(list(argv))
                return mock.Mock(returncode=0, wait=mock.Mock(return_value=0))
            return real_popen(argv, *args, **kwargs)

        with (
            mock.patch.object(profile.Profile, "require_not_running", autospec=True, side_effect=in_use_check),
            mock.patch.object(Path, "read_bytes", autospec=True, side_effect=read_bytes),
            mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve),
            mock.patch.object(launcher_cli.subprocess, "Popen", side_effect=popen),
            mock.patch.object(launcher_cli.os, "execve", side_effect=lambda _path, argv, _env: starts.append(list(argv))),
        ):
            yield starts

    def test_nulavio_run_says_when_its_last_look_cannot_be_made(self):
        # #1042 review, round 2: the last look read the mount table leniently, so a table that could not be read
        # (ENOMEM) was taken for no volume, and the refusal said the profile "was locked" while it was still open; and
        # P resolving into a link loop (RuntimeError on Python 3.11 and 3.12) ended in a traceback. Both are now one
        # line that says the folder could not be checked; no engine starts, and the volume is left as the route leaves
        # it: open (nothing unmounted) after `nulavio vault unlock`, locked again by a supervised run's own lock.
        from nulavio_launcher import cli as launcher_cli

        prof, _ = self.encrypted_profile()
        for failure in ("mount table", "link loop"):
            for route in ("open", "supervised"):
                with self.subTest(failure=failure, route=route):
                    if route == "open":
                        profiles.unlock(prof, password=PASSWORD).lock()  # open, as `nulavio vault unlock` leaves it
                    stdin = io.StringIO(PASSWORD + "\n")
                    stderr, stdout = io.StringIO(), io.StringIO()
                    password = ["--password-stdin"] if route == "supervised" else []
                    with (
                        mock.patch.dict(os.environ, self.fake_engine()),
                        self._last_look_fails(prof, failure) as starts,
                        mock.patch.object(sys, "stdin", stdin),
                        contextlib.redirect_stderr(stderr),
                        contextlib.redirect_stdout(stdout),
                    ):
                        code = launcher_cli.main(["run", "--profile", prof.name, "--engine-output", *password])
                    self.assertEqual((code, starts, stdout.getvalue()), (1, [], ""))
                    message = stderr.getvalue().strip().splitlines()
                    self.assertEqual(len(message), 1, message)
                    self.assertIn("could not check the folder", message[0])
                    self.assertNotIn("was locked", message[0])
                    self.assertEqual(profiles.container(prof).mount_kinds(), (route == "open", False))
                    if route == "open":
                        profiles.lock(prof)

    # -- #1050: the first look and the lock read the mount table strictly, and P is resolved strictly by run's looks --

    @contextlib.contextmanager
    def _first_look_fails(self, prof: profile.Profile, failure: str):
        """cmd_run's first look at P fails once, on entry to it (not in container()'s lenient look before it, which
        a failure would otherwise meet first): `failure="mount table"`, reading /proc/self/mountinfo raises ENOMEM;
        `"link loop"`, resolving P raises RuntimeError, as Python 3.11 and 3.12 do; `"unreachable"`, P cannot be
        resolved strictly (EACCES: its folder lost its search permission after container() looked) and resolves
        leniently to itself, as Python does then. Yields the engine starts asked for (none of which runs)."""
        from nulavio_launcher import cli as launcher_cli

        armed: list[bool] = []
        starts: list[list[str]] = []
        real_kinds, real_read, real_resolve, real_popen = (
            storage.Container.mount_kinds, Path.read_bytes, Path.resolve, subprocess.Popen,
        )  # fmt: skip

        def mount_kinds(box, *args, **kwargs):
            if not starts and not getattr(mount_kinds, "seen", False):
                mount_kinds.seen = True
                armed.append(True)
            return real_kinds(box, *args, **kwargs)

        def read_bytes(path):
            if failure == "mount table" and armed and path == Path("/proc/self/mountinfo"):
                armed.clear()
                raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), str(path))
            return real_read(path)

        def resolve(path, strict=False):
            if failure != "mount table" and armed and path == prof.path:
                armed.clear()
                if failure == "link loop":
                    raise RuntimeError(f"Symlink loop from {str(path)!r}")
                if strict:
                    raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
                return path
            return real_resolve(path, strict=strict)

        def popen(argv, *args, **kwargs):
            if kwargs.get("start_new_session"):  # the supervised engine; nothing else starts one
                starts.append(list(argv))
                return mock.Mock(returncode=0, wait=mock.Mock(return_value=0))
            return real_popen(argv, *args, **kwargs)

        with (
            mock.patch.object(storage.Container, "mount_kinds", autospec=True, side_effect=mount_kinds),
            mock.patch.object(Path, "read_bytes", autospec=True, side_effect=read_bytes),
            mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve),
            mock.patch.object(launcher_cli.subprocess, "Popen", side_effect=popen),
            mock.patch.object(launcher_cli.os, "execve", side_effect=lambda _path, argv, _env: starts.append(list(argv))),
        ):
            yield starts

    def test_nulavio_run_says_when_its_first_look_cannot_be_made(self):
        # #1050: the first look read the mount table leniently, so a table that could not be read (ENOMEM) was taken
        # for no volume and the run went to the supervised unlock, of a profile that was open or not; P resolving into
        # a link loop (RuntimeError on Python 3.11 and 3.12) ended in a traceback; and a P that could not be resolved
        # (EACCES) resolved to itself and was looked up as it was. Each is now the last look's one line, before any
        # unlock: no password is asked for, no engine starts, and the volume is left as it was.
        from nulavio_launcher import cli as launcher_cli

        prof, _ = self.encrypted_profile()
        for failure in ("mount table", "link loop", "unreachable"):
            for route in ("open", "locked"):
                with self.subTest(failure=failure, route=route):
                    if route == "open":
                        profiles.unlock(prof, password=PASSWORD).lock()  # open, as `nulavio vault unlock` leaves it
                    stdin = io.StringIO(PASSWORD + "\n")
                    stderr, stdout = io.StringIO(), io.StringIO()
                    with (
                        mock.patch.dict(os.environ, self.fake_engine()),
                        self._first_look_fails(prof, failure) as starts,
                        mock.patch.object(sys, "stdin", stdin),
                        contextlib.redirect_stderr(stderr),
                        contextlib.redirect_stdout(stdout),
                    ):
                        code = launcher_cli.main(["run", "--profile", prof.name, "--engine-output", "--password-stdin"])
                    self.assertEqual((code, starts, stdout.getvalue()), (1, [], ""))
                    message = stderr.getvalue().strip().splitlines()
                    self.assertEqual(len(message), 1, message)
                    self.assertIn(f"could not check the folder of protected profile '{prof.name}'", message[0])
                    self.assertIn("nothing was started", message[0])
                    self.assertEqual(stdin.tell(), 0)  # no unlock was tried
                    self.assertEqual(profiles.container(prof).mount_kinds(), (route == "open", False))
                    if route == "open":
                        profiles.lock(prof)

    @unittest.skipIf(os.geteuid() == 0, "root looks into every folder")
    def test_nulavio_run_refuses_a_folder_its_last_look_cannot_reach(self):
        # #1050 (OpenCodeReview's round-3 review of #1042): the last look resolved P leniently. With the profiles
        # folder made unreachable (mode 0) after preparing, P resolved to itself, the volume's row there matched, and
        # the engine was started on a path it could not open. That look now resolves P strictly and refuses in its
        # one line. The folder is at mode 0 for that look only, so a supervised run's own lock then reads as it would
        # and adds no line.
        from nulavio_launcher import cli as launcher_cli

        prof, _ = self.encrypted_profile()
        folder = prof.path.parent
        folder_mode = mode(folder)
        real_in_use, real_resolve, real_popen = profile.Profile.require_not_running, Path.resolve, subprocess.Popen
        for route in ("open", "supervised"):
            with self.subTest(route=route):
                if route == "open":
                    profiles.unlock(prof, password=PASSWORD).lock()  # open, as `nulavio vault unlock` leaves it
                armed: list[bool] = []
                starts: list[list[str]] = []

                def in_use_check(self_, armed=armed):
                    result = real_in_use(self_)
                    armed.append(True)
                    return result

                def resolve(path, strict=False, armed=armed):
                    if armed and path == prof.path:  # the last look, after the last in-use check
                        armed.clear()
                        os.chmod(folder, 0)
                        try:
                            return real_resolve(path, strict=strict)  # the real resolve, with the folder at mode 0
                        finally:
                            os.chmod(folder, folder_mode)
                    return real_resolve(path, strict=strict)

                def popen(argv, *args, starts=starts, **kwargs):
                    if kwargs.get("start_new_session"):  # the supervised engine; nothing else starts one
                        starts.append(list(argv))
                        return mock.Mock(returncode=0, wait=mock.Mock(return_value=0))
                    return real_popen(argv, *args, **kwargs)

                stdin = io.StringIO(PASSWORD + "\n")
                stderr, stdout = io.StringIO(), io.StringIO()
                password = ["--password-stdin"] if route == "supervised" else []
                try:
                    with (
                        mock.patch.dict(os.environ, self.fake_engine()),
                        mock.patch.object(profile.Profile, "require_not_running", autospec=True, side_effect=in_use_check),
                        mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve),
                        mock.patch.object(launcher_cli.subprocess, "Popen", side_effect=popen),
                        mock.patch.object(
                            launcher_cli.os,
                            "execve",
                            side_effect=lambda _path, argv, _env, starts=starts: starts.append(list(argv)),
                        ),
                        mock.patch.object(sys, "stdin", stdin),
                        contextlib.redirect_stderr(stderr),
                        contextlib.redirect_stdout(stdout),
                    ):
                        code = launcher_cli.main(["run", "--profile", prof.name, "--engine-output", *password])
                finally:
                    os.chmod(folder, folder_mode)
                self.assertEqual((code, starts, stdout.getvalue()), (1, [], ""))
                message = stderr.getvalue().strip().splitlines()
                self.assertEqual(len(message), 1, message)
                self.assertIn(f"could not check the folder of protected profile '{prof.name}' before it started", message[0])
                self.assertIn(os.strerror(errno.EACCES), message[0])
                self.assertEqual(profiles.container(prof).mount_kinds(), (route == "open", False))
                if route == "open":
                    profiles.lock(prof)

    @contextlib.contextmanager
    def _mount_table_unreadable(self):
        """Every read of /proc/self/mountinfo raises ENOMEM while this lasts, as paths.mountinfo_lines reads it."""
        real_read = Path.read_bytes

        def read_bytes(path):
            if path == Path("/proc/self/mountinfo"):
                raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), str(path))
            return real_read(path)

        with mock.patch.object(Path, "read_bytes", autospec=True, side_effect=read_bytes):
            yield

    def test_a_lock_that_cannot_read_the_mount_table_says_so(self):
        # #1050: lock() asked mounted() first and returned when it said no; with the mount table unreadable at that
        # moment (ENOMEM) it read as empty, the lock did nothing, and the caller was told the profile was locked
        # (`nulavio vault lock`, the helper's `lock`) while its decrypted volume stayed mounted. It reads the table
        # strictly now and raises a storage error that says so; the volume stays mounted, as the caller is told.
        prof, _ = self.encrypted_profile()
        requests = {
            "nulavio vault lock": lambda prof: profiles.lock(prof),
            "the end of a supervised run": lambda prof: profiles.lock(prof, after_exit=True),
            "the helper's lock": lambda prof: vault_cli.api_request({"op": "lock", "path": str(prof.path)}),
        }
        for name, request in requests.items():
            with self.subTest(name):
                profiles.unlock(prof, password=PASSWORD).lock()  # open, as `nulavio vault unlock` leaves it
                with self._mount_table_unreadable(), self.assertRaises(storage.StorageError) as ctx:
                    request(prof)
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertIn(f"could not check whether profile '{prof.name}' is mounted", str(ctx.exception))
                self.assertIn(os.strerror(errno.ENOMEM), str(ctx.exception))
                self.assertEqual(profiles.container(prof).mount_kinds(), (True, False))  # still open, as said
        profiles.lock(prof)
        self.assertFalse(profiles.container(prof).mounted())

    def test_a_lock_whose_folder_resolves_into_a_link_loop_says_so(self):
        # #1050: P met as a link loop (RuntimeError from Path.resolve() on Python 3.11 and 3.12) in the lock's look at
        # the mount table ended in that RuntimeError, a traceback for `nulavio vault lock`. It is the same storage
        # error now. Only the lock's own strict look fails: container()'s lenient look before it reads as it would.
        prof, _ = self.encrypted_profile()
        profiles.unlock(prof, password=PASSWORD).lock()  # open, as `nulavio vault unlock` leaves it
        armed: list[bool] = []
        real_mounted, real_resolve = storage.Container.mounted, Path.resolve

        def mounted(box, *args, **kwargs):
            if kwargs.get("strict"):
                armed.append(True)
            return real_mounted(box, *args, **kwargs)

        def resolve(path, strict=False):
            if armed and path == prof.path:
                armed.clear()
                raise RuntimeError(f"Symlink loop from {str(path)!r}")
            return real_resolve(path, strict=strict)

        with (
            mock.patch.object(storage.Container, "mounted", autospec=True, side_effect=mounted),
            mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve),
            self.assertRaises(storage.StorageError) as ctx,
        ):
            profiles.lock(prof)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertIn(f"could not check whether profile '{prof.name}' is mounted (Symlink loop from", str(ctx.exception))
        self.assertEqual(profiles.container(prof).mount_kinds(), (True, False))
        profiles.lock(prof)

    def _lock_requests(self) -> dict:
        return {
            "nulavio vault lock": lambda prof: profiles.lock(prof),
            "the end of a supervised run": lambda prof: profiles.lock(prof, after_exit=True),
            "the helper's lock": lambda prof: vault_cli.api_request({"op": "lock", "path": str(prof.path)}),
        }

    def test_a_lock_whose_unmount_cannot_read_the_mount_table_says_so(self):
        # #1050 review, round 1: the lock's first look read the table strictly, but unmount() looked again leniently
        # before it tried fusermount. A table unreadable at that second read (ENOMEM) read as nothing mounted: no
        # unmount was tried, and the caller was told the profile was locked while its volume stayed mounted. That read
        # is strict for a lock now. The failure is one read only, on entry to unmount(), after the first look passed.
        prof, _ = self.encrypted_profile()
        armed: list[bool] = []
        real_unmount, real_read = storage.Container.unmount, Path.read_bytes

        def unmount(box, *args, **kwargs):
            armed.append(True)
            return real_unmount(box, *args, **kwargs)

        def read_bytes(path):
            if armed and path == Path("/proc/self/mountinfo"):
                armed.clear()
                raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), str(path))
            return real_read(path)

        for name, request in self._lock_requests().items():
            with self.subTest(name):
                profiles.unlock(prof, password=PASSWORD).lock()  # open, as `nulavio vault unlock` leaves it
                with (
                    mock.patch.object(storage.Container, "unmount", autospec=True, side_effect=unmount),
                    mock.patch.object(Path, "read_bytes", autospec=True, side_effect=read_bytes),
                    self.assertRaises(VaultError) as ctx,
                ):
                    request(prof)
                armed.clear()
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertIn(f"could not check whether profile '{prof.name}' is mounted", str(ctx.exception))
                self.assertIn(os.strerror(errno.ENOMEM), str(ctx.exception))
                self.assertEqual(profiles.container(prof).mount_kinds(), (True, False))  # still open, as said
        profiles.lock(prof)
        self.assertFalse(profiles.container(prof).mounted())

    def test_a_lock_whose_lazy_detach_cannot_be_checked_says_so(self):
        # #1050 review, round 1: at the end of a supervised run, a volume fusermount could not unmount in time is
        # detached (fusermount -u -z) and looked at again. A table unreadable at that look read as unmounted, and the
        # run said nothing while the volume stayed mounted. That look is strict for a lock now. fusermount fails here
        # both times, and the wait is 0, so the detach comes at once; the table fails at the look after it only.
        prof, _ = self.encrypted_profile()
        profiles.unlock(prof, password=PASSWORD).lock()  # open, as `nulavio vault unlock` leaves it
        armed: list[bool] = []
        real_unmount, real_read, real_run = storage.Container.unmount, Path.read_bytes, subprocess.run

        def unmount(box, *args, **kwargs):
            return real_unmount(box, *args, **{**kwargs, "wait": 0})

        def run(argv, *args, **kwargs):
            if Path(argv[0]).name in ("fusermount3", "fusermount"):
                if "-z" in argv:
                    armed.append(True)
                return subprocess.CompletedProcess(argv, 1, b"", b"Device or resource busy")
            return real_run(argv, *args, **kwargs)

        def read_bytes(path):
            if armed and path == Path("/proc/self/mountinfo"):
                armed.clear()
                raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), str(path))
            return real_read(path)

        with (
            mock.patch.object(storage.Container, "unmount", autospec=True, side_effect=unmount),
            mock.patch.object(storage.subprocess, "run", side_effect=run),
            mock.patch.object(Path, "read_bytes", autospec=True, side_effect=read_bytes),
            self.assertRaises(VaultError) as ctx,
        ):
            profiles.lock(prof, after_exit=True)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertIn(f"could not check whether profile '{prof.name}' is mounted", str(ctx.exception))
        self.assertEqual(profiles.container(prof).mount_kinds(), (True, False))  # still open, as said
        profiles.lock(prof)
        self.assertFalse(profiles.container(prof).mounted())

    def test_a_lazy_detach_that_cannot_be_checked_still_makes_the_bare_folder_read_only(self):
        # #1050 review, round 3: the look after a lazy detach became strict, and its storage-failed went out before
        # unmount() made the folder under the volume 0500 again. On main that look read an unreadable table as
        # unmounted and went on to that repair. A detach that did happen then left a bare folder made writable before
        # (a crash, a version before U-T23) writable (I8), when no state lock could be had to repair it on release:
        # P.vault renamed away while the profile is open. Here fusermount -u fails, the wait is 0, the real
        # fusermount -u -z detaches the volume, and the table fails at the look after it only.
        prof, _ = self.encrypted_profile()
        root = storage.Container(prof.path).root
        aside = root.with_name(root.name + ".aside")
        bare = os.open(prof.path, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)  # the folder under the volume
        self.addCleanup(os.close, bare)
        profiles.unlock(prof, password=PASSWORD).lock()  # open, as `nulavio vault unlock` leaves it
        os.chmod(f"/proc/self/fd/{bare}", 0o700)  # writable underneath, as an older version left it
        armed: list[bool] = []
        real_unmount, real_read, real_run = storage.Container.unmount, Path.read_bytes, subprocess.run

        def unmount(box, *args, **kwargs):
            return real_unmount(box, *args, **{**kwargs, "wait": 0})

        def run(argv, *args, **kwargs):
            if Path(argv[0]).name in ("fusermount3", "fusermount") and "-z" not in argv:
                return subprocess.CompletedProcess(argv, 1, b"", b"Device or resource busy")
            result = real_run(argv, *args, **kwargs)
            if "-z" in argv:
                armed.append(True)
            return result

        def read_bytes(path):
            if armed and path == Path("/proc/self/mountinfo"):
                armed.clear()
                raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), str(path))
            return real_read(path)

        os.rename(root, aside)
        try:
            with (
                mock.patch.object(storage.Container, "unmount", autospec=True, side_effect=unmount),
                mock.patch.object(storage.subprocess, "run", side_effect=run),
                mock.patch.object(Path, "read_bytes", autospec=True, side_effect=read_bytes),
                self.assertRaises(VaultError) as ctx,
            ):
                profiles.lock(prof, after_exit=True)
            # Read before any other launcher call: container() repairs the folder too (secure_if_locked).
            mode = os.stat(prof.path).st_mode & 0o777
        finally:
            os.rename(aside, root)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertIn(f"could not check whether profile '{prof.name}' is mounted", str(ctx.exception))
        self.assertFalse(storage.Container(prof.path).mounted())  # the detach happened
        self.assertEqual(mode, storage.LOCKED_MODE)

    def test_the_repair_before_a_failed_look_in_unmount_does_not_replace_its_error(self):
        # #1050 review, round 3: unmount() makes the folder 0500 before a strict look's storage-failed goes out. That
        # repair, outside the state lock, takes the lock, and the lock's release looks at the table again with a
        # lenient resolve of P: a link loop there (RuntimeError, Python 3.11 and 3.12) must still end in
        # storage-failed, not in that RuntimeError. P loops from unmount() on. The end of a supervised run is in the
        # next test: it holds the state lock around unmount(), and that lock's release raised the RuntimeError before
        # this repair too (#1071).
        prof, _ = self.encrypted_profile()
        armed: list[bool] = []
        real_unmount, real_resolve = storage.Container.unmount, Path.resolve

        def unmount(box, *args, **kwargs):
            armed.append(True)
            return real_unmount(box, *args, **kwargs)

        def resolve(path, strict=False):
            if armed and path == prof.path:
                raise RuntimeError(f"Symlink loop from {str(path)!r}")
            return real_resolve(path, strict=strict)

        requests = self._lock_requests()
        del requests["the end of a supervised run"]
        for name, request in requests.items():
            with self.subTest(name):
                profiles.unlock(prof, password=PASSWORD).lock()  # open, as `nulavio vault unlock` leaves it
                with (
                    mock.patch.object(storage.Container, "unmount", autospec=True, side_effect=unmount),
                    mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve),
                    self.assertRaises(VaultError) as ctx,
                ):
                    request(prof)
                armed.clear()
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertIn(f"could not check whether profile '{prof.name}' is mounted (Symlink loop from", str(ctx.exception))
                self.assertEqual(profiles.container(prof).mount_kinds(), (True, False))  # still open, as said
        profiles.lock(prof)
        self.assertFalse(profiles.container(prof).mounted())

    def test_the_end_of_a_supervised_run_keeps_its_error_when_the_lock_release_meets_a_link_loop(self):
        # #1071 (comment): the end of a supervised run holds the state lock around unmount(). The lock's release
        # (_lock_bare_if_locked) looked at P again with a lenient resolve, and a link loop there (RuntimeError on Python
        # 3.11 and 3.12, faked here from unmount() on) got past its suppress(OSError) and replaced unmount()'s
        # storage-failed with a traceback. A repair never replaces the holder's outcome: storage-failed, as for the
        # two other lock requests (the test above).
        prof, _ = self.encrypted_profile()
        armed: list[bool] = []
        real_unmount, real_resolve = storage.Container.unmount, Path.resolve

        def unmount(box, *args, **kwargs):
            armed.append(True)
            return real_unmount(box, *args, **kwargs)

        def resolve(path, strict=False):
            if armed and path == prof.path:
                raise RuntimeError(f"Symlink loop from {str(path)!r}")
            return real_resolve(path, strict=strict)

        profiles.unlock(prof, password=PASSWORD).lock()  # open, as `nulavio vault unlock` leaves it
        with (
            mock.patch.object(storage.Container, "unmount", autospec=True, side_effect=unmount),
            mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve),
            self.assertRaises(VaultError) as ctx,
        ):
            profiles.lock(prof, after_exit=True)
        armed.clear()
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertIn(f"could not check whether profile '{prof.name}' is mounted (Symlink loop from", str(ctx.exception))
        self.assertEqual(profiles.container(prof).mount_kinds(), (True, False))  # still open, as said
        profiles.lock(prof)
        self.assertFalse(profiles.container(prof).mounted())

    def test_a_lock_of_a_profile_whose_folder_is_a_link_loop_is_storage_failed_on_every_python(self):
        # #1109: from Python 3.13 a lenient Path.resolve() of a link loop returns the path as given (3.11 and 3.12 raise
        # RuntimeError). The lock's looks resolved P leniently, so with P a real link to itself and a P.vault there a
        # lock found nothing mounted at the unresolved path and said the profile was locked, where 3.11 and 3.12 said
        # storage-failed. So did a lock beside a file at P.plaintext-migrating: _staged()'s refusal read nothing at P,
        # stayed UnsafeStaging, and the lock went on past it. Each is storage-failed now, on every Python; the file
        # stays, and nothing is unmounted (nothing can be mounted at a link loop).
        prof, _ = self.encrypted_profile()
        os.chmod(prof.path, 0o700)
        prof.path.rmdir()
        prof.path.symlink_to(prof.path.name)  # P -> P
        staging = prof.path.with_name(prof.path.name + ".plaintext-migrating")
        requests = {
            **self._lock_requests(),
            "the watcher": lambda prof: profiles.autolock(prof, grace=0, poll=0.01),
        }
        for beside in ("nothing", "a file"):
            if beside == "a file":
                staging.write_text("not a protection's")
            for name, request in requests.items():
                with self.subTest(beside=beside, caller=name):
                    with self.assertRaises(VaultError) as ctx:
                        request(prof)
                    self.assertEqual(ctx.exception.code, "storage-failed")
                    self.assertEqual(os.path.lexists(staging), beside == "a file")
                    self.assertTrue(storage.Container(prof.path).vault_path.exists())
            # The command line's own words: one line, and a failure, not "locked" (by name and by --path).
            for how in ("work", "--path"):
                with self.subTest(beside=beside, caller=f"nulavio vault lock {how}"):
                    done = self.nulavio("vault", "lock", *([how, str(prof.path)] if how == "--path" else [how]))
                    self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                    self.assertEqual(len(done.stderr.strip().splitlines()), 1, done.stderr)
                    self.assertNotIn("Traceback", done.stderr)
            with self.subTest(beside=beside, caller="the helper's answer"):
                done = self.nulavio("vault", "api", stdin=json.dumps({"op": "lock", "path": str(prof.path)}))
                self.assertEqual(json.loads(done.stdout), {"error": "storage-failed"}, done.stderr)
            self.assertEqual(os.path.lexists(staging), beside == "a file")

    def test_the_look_for_a_profiles_own_volume_meets_a_link_loop_at_its_folder_as_storage_failed(self):
        # #1372, the audit of the resolves of P: serves_own_volume() resolves P.vault's parent itself, which is P's
        # parent and not P, and looks for P through _mounts_at_mountpoint(), that is resolved_folder(). A link loop at P
        # is UnresolvedFolder there on every Python (3.11 and 3.12 faked in the "py312" shape), never "not served".
        prof, _ = self.encrypted_profile()
        os.chmod(prof.path, 0o700)
        prof.path.rmdir()
        prof.path.symlink_to(prof.path.name)  # P -> P
        real_resolve = Path.resolve

        def resolve(target, *args, **kwargs):  # as Python 3.11 and 3.12, strictly or not
            if target == prof.path or prof.path in target.parents:
                raise RuntimeError(f"Symlink loop from {str(target)!r}")
            return real_resolve(target, *args, **kwargs)

        for shape in ("host", "py312"):
            with self.subTest(shape=shape):
                patch = mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve)
                with patch if shape == "py312" else contextlib.nullcontext(), self.assertRaises(storage.UnresolvedFolder) as ctx:
                    storage.Container(prof.path).serves_own_volume()
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertIn(f"could not check whether profile '{prof.name}' is mounted", str(ctx.exception))
        self.assertTrue(storage.Container(prof.path).vault_path.exists())

    def test_a_lock_still_unmounts_a_volume_whose_daemon_is_gone(self):
        # #1109: P is resolved strictly enough for a link loop to be refused, but not every failed resolve is: the
        # profile's volume with its gocryptfs daemon gone (ENOTCONN at P) is still unmounted by a lock, as before.
        prof, _ = self.encrypted_profile()
        profiles.unlock(prof, password=PASSWORD).lock()  # open, as `nulavio vault unlock` leaves it
        cipher = os.fsencode(storage.Container(prof.path).cipher)

        def daemons() -> list[int]:  # the gocryptfs serving this test's own volume
            found = []
            for entry in Path("/proc").iterdir():
                try:
                    argv = (entry / "cmdline").read_bytes().split(b"\0")
                except OSError:
                    continue
                if entry.name.isdigit() and Path(os.fsdecode(argv[0])).name == "gocryptfs" and cipher in argv:
                    found.append(int(entry.name))
            return found

        found = daemons()
        self.assertEqual(len(found), 1, found)
        handle = os.pidfd_open(found[0])  # never a PID another process got since (as test_a_volume_whose_daemon_died...)
        try:
            self.assertEqual(daemons(), found)
            signal.pidfd_send_signal(handle, signal.SIGKILL)
        finally:
            os.close(handle)

        def disconnected() -> bool:
            try:
                os.stat(prof.path)
            except OSError as exc:
                return exc.errno == errno.ENOTCONN
            return False

        wait_for(disconnected)  # the mount stays in the table, and nothing serves it
        with self.assertRaises(OSError) as ctx:
            prof.path.resolve(strict=True)
        self.assertEqual(ctx.exception.errno, errno.ENOTCONN)
        # A handle on P is still taken and its mount read with the daemon gone (O_PATH opens nothing in the volume), so
        # the watcher's dead-daemon shortcut takes the volume as alone at P by own_volume_refusal()'s rule (#1494).
        self.assertIsNone(storage.Container(prof.path).own_volume_refusal())
        self.assertTrue(storage.Container(prof.path).volume_alone())
        profiles.lock(prof)
        self.assertEqual(storage.Container(prof.path).mount_kinds(), (False, False))
        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), storage.LOCKED_MODE)

    def test_a_lock_of_an_open_profile_whose_vault_folder_is_gone_says_when_it_cannot_read_the_mount_table(self):
        # #1050 review, round 1: with P.vault renamed away while the profile is open, a lock looks for a gocryptfs
        # volume at P before it calls the profile plain (#970 review). That look read the table leniently: unreadable
        # (ENOMEM), it found no volume, and the lock answered not-encrypted ("not protected: nothing to lock") while
        # the decrypted volume stayed mounted. It reads strictly now and says it could not check.
        prof, _ = self.encrypted_profile()
        root = storage.Container(prof.path).root
        aside = root.with_name(root.name + ".aside")
        for name, request in self._lock_requests().items():
            with self.subTest(name):
                profiles.unlock(prof, password=PASSWORD).lock()  # open, as `nulavio vault unlock` leaves it
                os.rename(root, aside)
                try:
                    with self._mount_table_unreadable(), self.assertRaises(VaultError) as ctx:
                        request(prof)
                finally:
                    os.rename(aside, root)
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertIn(f"could not check whether profile '{prof.name}' is mounted", str(ctx.exception))
                self.assertIn(os.strerror(errno.ENOMEM), str(ctx.exception))
                self.assertEqual(profiles.container(prof).mount_kinds(), (True, False))  # still open, as said
        profiles.lock(prof)
        self.assertFalse(profiles.container(prof).mounted())

    def test_nulavio_vault_lock_does_not_say_locked_when_it_cannot_read_the_mount_table(self):
        # What `nulavio vault lock` says: no longer "is locked" for a volume it left mounted (#1050).
        prof, _ = self.encrypted_profile()
        profiles.unlock(prof, password=PASSWORD).lock()
        stderr, stdout = io.StringIO(), io.StringIO()
        with (
            self._mount_table_unreadable(),
            mock.patch.object(vault_cli, "no_core_dumps"),  # this test process, not a `nulavio vault` one
            contextlib.redirect_stderr(stderr),
            contextlib.redirect_stdout(stdout),
        ):
            code = vault_cli.cmd(argparse.Namespace(vault_cmd="lock", name=prof.name, path=None, force=False))
        self.assertEqual((code, stdout.getvalue()), (1, ""))
        self.assertEqual(stderr.getvalue().strip().splitlines(), [f"nulavio: {vault_cli.MESSAGES['storage-failed']}"])
        self.assertTrue(profiles.container(prof).gocryptfs_mounted())
        profiles.lock(prof)

    def test_a_supervised_run_says_when_its_lock_cannot_read_the_mount_table(self):
        # #1050: the end of a supervised run locks the profile; with the mount table unreadable by then, the lock did
        # nothing and the run said nothing, and the decrypted volume stayed mounted. The run now says so in its
        # "could not lock" line.
        from nulavio_launcher import cli as launcher_cli

        prof, _ = self.encrypted_profile()
        starts: list[list[str]] = []
        unreadable = contextlib.ExitStack()
        real_popen = subprocess.Popen

        def popen(argv, *args, **kwargs):
            if kwargs.get("start_new_session"):  # the supervised engine: the table is unreadable once it has exited
                starts.append(list(argv))
                return mock.Mock(returncode=0, wait=mock.Mock(side_effect=lambda: unreadable.enter_context(
                    self._mount_table_unreadable()) and 0))  # fmt: skip
            return real_popen(argv, *args, **kwargs)

        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, self.fake_engine()),
            mock.patch.object(launcher_cli.subprocess, "Popen", side_effect=popen),
            mock.patch.object(sys, "stdin", io.StringIO(PASSWORD + "\n")),
            contextlib.redirect_stderr(stderr),
            unreadable,
        ):
            code = launcher_cli.main(["run", "--profile", prof.name, "--password-stdin", "--engine-output"])
        self.assertEqual((code, len(starts)), (0, 1))
        message = stderr.getvalue().strip().splitlines()
        self.assertEqual(len(message), 1, message)
        self.assertIn(
            f"could not lock profile '{prof.name}': could not check whether profile '{prof.name}' is mounted", message[0]
        )
        self.assertTrue(profiles.container(prof).gocryptfs_mounted())  # left open, as the line says
        profiles.lock(prof)

    def test_an_unlock_never_says_a_profile_with_another_file_system_at_its_folder_is_open(self):
        # The "already unlocked" shortcut in mount() took any mount at P for the profile's checked volume: with SSHFS
        # at P, an unlock said the profile was open and wrote nothing, checked nothing. It refuses now, and leaves that
        # file system and the bare folder as they were.
        prof, _ = self.encrypted_profile()
        for name, rows in self._other_mounts(prof).items():
            with (
                self.subTest(name),
                self._mount_table(*rows) as fusermount,
                self.assertRaises(storage.StorageError) as ctx,
            ):
                profiles.unlock(prof, password=PASSWORD)
            self.assertEqual(ctx.exception.code, "storage-failed")
            self.assertIn("another file system", str(ctx.exception))
            self.assertEqual(fusermount, [])
            self.assertEqual(list(prof.path.iterdir()), [])
            self.assertEqual(mode(prof.path), 0o500)
        profiles.unlock(prof, password=PASSWORD).lock()  # nothing mounted: a fresh unlock, as before
        self.assertTrue(profiles.container(prof).gocryptfs_mounted())
        profiles.lock(prof)

    def _foreign_volumes(self, prof: profile.Profile) -> dict[str, list[bytes]]:
        """A gocryptfs volume at P that is not served from this profile's own P.vault/cipher: another encrypted folder's
        alone, another profile's, a folder beside P.vault's, and another folder's volume over the profile's own."""
        target, root = mount_field(prof.path), storage.Container(prof.path).root

        def row(source: Path, mount_id: bytes = b"40", parent: bytes = b"35") -> bytes:
            fields = b" rw,nosuid - fuse.gocryptfs " + mount_field(source) + b" rw"
            return mount_id + b" " + parent + b" 0:98 / " + target + fields

        elsewhere = self.tmp / "else where" / "cipher"
        elsewhere.mkdir(parents=True, exist_ok=True)
        return {
            "another encrypted folder": [row(elsewhere)],
            "another profile's": [row(root.with_name("other.vault") / "cipher")],
            "a folder beside the cipher": [row(root / "cipher-copy")],
            "another folder's over the profile's own": [self._gocryptfs_row(prof), row(elsewhere, b"41", b"40")],
        }

    def test_an_unlock_never_says_a_profile_with_another_folders_volume_at_its_folder_is_open(self):
        # #801: the shortcut went by the mount table's type alone, so a gocryptfs volume of another encrypted folder
        # mounted at P was taken for the profile's open volume: the unlock opened it and checked the record found
        # there (here there is none, and main said `record-missing`), and with one that passed it said the profile was
        # open, and the engine wrote there. Only the profile's own volume (its source is P.vault/cipher) is the open
        # profile now; anything else is refused (`storage-failed`), left mounted and never opened.
        prof, _ = self.encrypted_profile()
        opened, real_open = [], os.open

        def opening(path, flags, *args, **kwargs):
            if os.fspath(path) == os.fspath(prof.path) and flags & os.O_DIRECTORY and not flags & os.O_PATH:
                opened.append(flags)
            return real_open(path, flags, *args, **kwargs)

        for name, rows in self._foreign_volumes(prof).items():
            opened.clear()
            with (
                self.subTest(name),
                self._mount_table(*rows) as fusermount,
                mock.patch.object(storage.os, "open", side_effect=opening),
                self.assertRaises(storage.StorageError) as ctx,
            ):
                profiles.unlock(prof, password=PASSWORD)
            self.assertEqual(ctx.exception.code, "storage-failed")
            self.assertIn("another encrypted folder", str(ctx.exception))
            self.assertEqual((opened, fusermount), ([], []))
            self.assertEqual(list(prof.path.iterdir()), [])
            self.assertEqual(mode(prof.path), 0o500)
            with self._mount_table(*rows):
                self.assertFalse(storage.Container(prof.path).serves_own_volume())
                self.assertIsNotNone(storage.Container(prof.path).own_volume_refusal())
        with self._mount_table(self._gocryptfs_row(prof)):  # the profile's own volume is still the open profile
            self.assertIsNone(storage.Container(prof.path).own_volume_refusal())
        profiles.unlock(prof, password=PASSWORD).lock()  # nothing mounted: a fresh unlock, as before
        self.assertTrue(profiles.container(prof).serves_own_volume())
        profiles.lock(prof)
        self.assertFalse(profiles.container(prof).mounted())

    def test_an_unlock_of_an_open_profile_checks_its_volumes_generation_as_a_fresh_unlock_does(self):
        # A volume whose generation check failed and that the clean-up could not unmount (another file system covered
        # it for a moment) stayed mounted; once the cover was gone, the next unlock took the shortcut and said the
        # profile was open, without the check (U-T21). The shortcut now makes the check, and a volume it refuses is
        # unmounted as a fresh unlock's is.
        records = {
            "rollback": lambda record: {**record, "generation": record["generation"] + 1},
            "wrong-container": lambda record: {**record, "profile_id": "another profile"},
        }
        for number, (code, changed) in enumerate(records.items()):
            with self.subTest(code):
                box, vault = self.new_container(f"work-{number}")
                box.mount(vault)
                vault.lock()
                box.state_path.write_text(json.dumps(changed(json.loads(box.state_path.read_text()))))
                again = box.load_vault()
                again.unlock_password(PASSWORD)
                self.addCleanup(again.lock)
                with self.assertRaises(storage.StorageError) as ctx:
                    box.mount(again)
                self.assertEqual(ctx.exception.code, code)
                self.assertFalse(box.mounted())
                self.assertEqual(mode(box.mountpoint), 0o500)

    def test_an_open_profile_whose_generation_check_fails_is_never_pulled_from_under_open_files(self):
        # The shortcut refuses, but a volume with a file held open (an engine using it) is not detached: unmounting it
        # is tried as a fresh unlock tries, and it stays mounted while that file is open.
        box, vault = self.new_container()
        box.mount(vault)
        vault.lock()
        record = json.loads(box.state_path.read_text())
        box.state_path.write_text(json.dumps({**record, "generation": record["generation"] + 1}))
        again = box.load_vault()
        again.unlock_password(PASSWORD)
        self.addCleanup(again.lock)
        with open(box.mountpoint / "prefs.js", "w") as held:
            held.write("inside")
            with self.assertRaises(storage.StorageError) as ctx:
                box.mount(again)
            self.assertEqual(ctx.exception.code, "rollback")
            self.assertTrue(box.gocryptfs_mounted())
        box.unmount()
        self.assertFalse(box.mounted())

    def test_status_reads_the_mount_table_once(self):
        # `locked` and `other_mount` came from two reads of the mount table: a volume locked and SSHFS mounted at P
        # between them gave `locked: false` with `other_mount: true`, a covered volume that was never there
        # (#1011 review, round 1). Both come from one read now: the first one here.
        prof, _ = self.encrypted_profile()
        # The look at P (_look_at_mountpoint since #992): the rows there and the mount a handle on P reached.
        volume = storage._MountRow(b"40", b"35", b"/", b"fuse.gocryptfs", mount_field(storage.Container(prof.path).cipher))
        sshfs = storage._MountRow(b"36", b"35", b"/", b"fuse.sshfs", b"host:/home")
        reads = iter([storage.MountLook([volume], b"40", b"fuse.gocryptfs")])
        with mock.patch.object(
            storage.Container,
            "_look_at_mountpoint",
            autospec=True,
            side_effect=lambda _box, **_kw: next(reads, storage.MountLook([sshfs], b"36", b"fuse.sshfs")),
        ):
            state = profiles.status(prof)
        self.assertEqual((state["locked"], state.get("other_mount", False)), (False, False))

    def test_an_unlock_of_an_open_profile_checks_the_folder_it_holds_against_the_mount_table(self):
        # The shortcut read the mount table and then opened P for the generation check: a file system mounted over the
        # volume in between was the one checked, and with an old key file (no `recorded`) the record was written on
        # it (#1011 review, round 1). The handle is taken first, then the table read: a cover put there before the
        # handle is seen, and one put there after it is not what the handle reaches.
        box, vault = self.new_container()
        box.mount(vault)
        self.addCleanup(lambda: box.mounted() and box.unmount())
        vault.lock()
        again = box.load_vault()
        again.unlock_password(PASSWORD)
        self.addCleanup(again.lock)
        cover = b"999 998 0:99 / " + mount_field(box.mountpoint) + b" rw,nosuid - fuse.sshfs host:/home rw"
        covered, real_open, real_lines = [], os.open, storage.mountinfo_lines

        def opening(path, flags, *args, **kwargs):  # the cover comes as P is opened for the check
            if os.fspath(path) == os.fspath(box.mountpoint) and flags & os.O_DIRECTORY and not flags & os.O_PATH:
                covered.append(True)
            return real_open(path, flags, *args, **kwargs)

        with (
            mock.patch.object(storage.os, "open", side_effect=opening),
            mock.patch.object(storage, "mountinfo_lines", side_effect=lambda **kw: real_lines(**kw) + [cover] * bool(covered)),
            self.assertRaises(storage.StorageError) as ctx,
        ):
            box.mount(again)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertIn("another file system", str(ctx.exception))
        self.assertTrue(box.gocryptfs_mounted())  # the cover is not the profile's: nothing is unmounted

    def test_an_unlock_refuses_a_record_nested_too_deep_to_read(self):
        # A record nested too deep made the JSON decoder raise RecursionError, which no storage error mapped: the
        # helper ended without its JSON answer. It is a damaged record now (`storage-failed`), for a fresh unlock as
        # for one of an open profile (#1011 review, round 1), and the volume is unmounted. This record is longer than
        # RECORD_READ_LIMIT, which every read of it keeps to since #1079 (refused as too large before it is parsed),
        # and Python 3.15's decoder parses any nesting that fits in it: the bound is raised here so that the decoder's
        # RecursionError, still mapped for a decoder that allows less nesting, is reached.
        limit = mock.patch.object(storage, "RECORD_READ_LIMIT", 1 << 20)
        limit.start()
        self.addCleanup(limit.stop)
        for number, already_open in enumerate((False, True)):
            with self.subTest(already_open=already_open):
                box, vault = self.new_container(f"deep-{number}")
                box.mount(vault)
                box.state_path.write_text("[" * 100_000 + "]" * 100_000)
                if not already_open:
                    box.unmount()
                vault.lock()
                again = box.load_vault()
                again.unlock_password(PASSWORD)
                self.addCleanup(again.lock)
                with self.assertRaises(storage.StorageError) as ctx:
                    box.mount(again)
                self.assertEqual((ctx.exception.code, str(ctx.exception)), ("storage-failed", "RecursionError"))
                self.assertFalse(box.mounted())
                self.assertEqual(mode(box.mountpoint), 0o500)

    def test_an_unlock_refuses_a_record_larger_than_any_nulavio_writes(self):
        # #1079: the unlock and mount paths read the volume's record whole (json.load), so a huge one there made an
        # unlock allocate all of it, and a MemoryError ended it with a traceback. Every read of the record now stops at
        # RECORD_READ_LIMIT, as `status`'s has since #1061, and a longer one is refused as damaged, with a message, on
        # a fresh unlock and on one of an open profile; the volume is unmounted. The record padded here is valid JSON
        # and in step with the key file: read whole, it opened the profile.
        for number, already_open in enumerate((False, True)):
            with self.subTest(already_open=already_open):
                box, again = self._reopened(f"large-{number}")
                record = box.state_path.read_text()
                box.state_path.write_text(" " * storage.RECORD_READ_LIMIT + record)
                if not already_open:
                    box.unmount()
                whole = AssertionError("the record was read whole")
                with (
                    mock.patch.object(storage.json, "load", side_effect=whole),
                    self.assertRaises(storage.StorageError) as ctx,
                ):
                    box.mount(again)
                self.assertEqual(
                    (ctx.exception.code, str(ctx.exception)),
                    ("storage-failed", "the record is larger than any Nulavio writes"),
                )
                self.assertFalse(box.mounted())
                self.assertEqual(mode(box.mountpoint), 0o500)
        # A record of exactly the limit is still read: the bound refuses only what is longer.
        box, again = self._reopened("at-limit")
        record = box.state_path.read_text()
        box.state_path.write_text(" " * (storage.RECORD_READ_LIMIT - len(record)) + record)
        box.unmount()
        box.mount(again)
        self.assertTrue(box.gocryptfs_mounted())

    def test_the_record_bound_counts_bytes_on_disk_not_characters(self):
        # #1079 review: the bound was counted in decoded characters (a text handle's read(n)), so a record of 60,000
        # "é" (two bytes each in UTF-8) was over 64 KiB on disk and still opened the profile, while the docs say every
        # read of it stops at 64 KiB. The bound is in bytes now, and what is under it is decoded as UTF-8, as before.
        box, again = self._reopened("wide")
        state = json.loads(box.state_path.read_text(encoding="utf-8"))
        wide = json.dumps({**state, "pad": "é" * 60_000}, ensure_ascii=False)
        data = wide.encode("utf-8")
        self.assertLessEqual(len(wide), storage.RECORD_READ_LIMIT)
        self.assertLess(storage.RECORD_READ_LIMIT, len(data))
        box.state_path.write_bytes(data)
        box.unmount()
        with self.assertRaises(storage.StorageError) as ctx:
            box.mount(again)
        too_large = ("storage-failed", "the record is larger than any Nulavio writes")
        self.assertEqual((ctx.exception.code, str(ctx.exception)), too_large)
        self.assertFalse(box.mounted())
        self.assertEqual(mode(box.mountpoint), 0o500)
        # A record of exactly the limit in bytes, with characters of more than one byte, is still read and opens.
        box, again = self._reopened("wide-at-limit")
        state = json.loads(box.state_path.read_text(encoding="utf-8"))
        head = json.dumps({**state, "pad": ""}, ensure_ascii=False).encode("utf-8")
        room = storage.RECORD_READ_LIMIT - len(head)
        pad = "é" * (room // 2) + " " * (room % 2)
        data = json.dumps({**state, "pad": pad}, ensure_ascii=False).encode("utf-8")
        self.assertEqual(len(data), storage.RECORD_READ_LIMIT)
        box.state_path.write_bytes(data)
        box.unmount()
        box.mount(again)
        self.assertTrue(box.gocryptfs_mounted())
        # A record that is not UTF-8 is still damaged (`storage-failed`), as it was through the text handle.
        box, again = self._reopened("not-utf8")
        box.state_path.write_bytes(b'{"profile_id": "\xff"}')
        box.unmount()
        with self.assertRaises(storage.StorageError) as ctx:
            box.mount(again)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertFalse(box.mounted())
        # Nor is a record with a byte order mark or in UTF-16, which `json.loads` would take from bytes: it is decoded
        # as UTF-8 first.
        for name, encode in (("bom", lambda t: b"\xef\xbb\xbf" + t.encode("utf-8")), ("utf16", lambda t: t.encode("utf-16"))):
            box, again = self._reopened(name)
            box.state_path.write_bytes(encode(box.state_path.read_text(encoding="utf-8")))
            box.unmount()
            with self.subTest(name), self.assertRaises(storage.StorageError) as ctx:
                box.mount(again)
            self.assertEqual(ctx.exception.code, "storage-failed")
            self.assertFalse(box.mounted())

    def _reopened(self, name: str) -> tuple[storage.Container, Vault]:
        """A real volume mounted once (its record written) and left open, and its key file read again and unlocked:
        what a second unlock request holds."""
        box, vault = self.new_container(name)
        box.mount(vault)
        self.addCleanup(lambda: box.mounted() and box.unmount())
        vault.lock()
        again = box.load_vault()
        again.unlock_password(PASSWORD)
        self.addCleanup(again.lock)
        return box, again

    def test_an_unlock_of_an_open_profile_with_its_record_in_step_writes_nothing(self):
        # The shortcut's check wrote the record again even when it already said the key file's generation: with the
        # disk full (here, a folder that takes no new file), the write failed and an open, valid volume was unmounted
        # (#1011 review, round 2). A record in step is left as it is; one behind is still brought up to date.
        box, again = self._reopened("in-step")
        record = box.state_path.read_text()
        os.chmod(box.state_path.parent, 0o500)
        self.addCleanup(lambda: box.mounted() and os.chmod(box.state_path.parent, 0o700))
        box.mount(again)
        self.assertTrue(box.gocryptfs_mounted())
        self.assertEqual(box.state_path.read_text(), record)
        os.chmod(box.state_path.parent, 0o700)
        behind = json.loads(record)
        box.state_path.write_text(json.dumps({**behind, "generation": behind["generation"] - 1}))
        box.mount(again)
        self.assertEqual(json.loads(box.state_path.read_text()), behind)

    def test_an_unlock_refuses_a_record_whose_generation_is_not_finite(self):
        # A generation of 1e999 reads as infinity, and int() of it raised OverflowError, which no storage error
        # mapped: the helper ended without its JSON answer (#1011 review, round 2). It is a damaged record now.
        for number, already_open in enumerate((False, True)):
            with self.subTest(already_open=already_open):
                box, again = self._reopened(f"inf-{number}")
                box.state_path.write_text(json.dumps({"profile_id": again.profile_id}).replace("}", ', "generation": 1e999}'))
                if not already_open:
                    box.unmount()
                with self.assertRaises(storage.StorageError) as ctx:
                    box.mount(again)
                self.assertEqual((ctx.exception.code, str(ctx.exception)), ("storage-failed", "OverflowError"))
                self.assertFalse(box.mounted())

    def test_an_unlock_refuses_a_record_that_is_not_a_regular_file_without_waiting_on_it(self):
        # A FIFO where the record goes (state.json's encrypted name given to a FIFO in cipher/): the check opened it to
        # read, and waited for a writer that never came, with the state lock held (#1011 review, round 2). It is
        # refused at once now, on a fresh unlock and on one of an open profile.
        class Hung(BaseException):
            pass

        def hung(_signum, _frame):
            raise Hung

        previous = signal.signal(signal.SIGALRM, hung)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        for number, already_open in enumerate((False, True)):
            with self.subTest(already_open=already_open):
                box, again = self._reopened(f"fifo-{number}")
                box.state_path.unlink()
                os.mkfifo(box.state_path, 0o600)
                if not already_open:
                    box.unmount()
                signal.alarm(10)
                try:
                    with self.assertRaises(storage.StorageError) as ctx:
                        box.mount(again)
                finally:
                    signal.alarm(0)
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertFalse(box.mounted())

    def test_an_unlock_refuses_a_temporary_record_file_that_is_not_a_regular_file_without_waiting_on_it(self):
        # The record is written through state.<pid>.tmp, which was opened to write without O_NONBLOCK: a FIFO at that
        # name made the open wait for a reader that never came, with the state lock held (#1014). It is refused at
        # once now, on a fresh unlock and on one of an open profile; one with a reader is refused once open, and
        # nothing is written into it.
        class Hung(BaseException):
            pass

        def hung(_signum, _frame):
            raise Hung

        previous = signal.signal(signal.SIGALRM, hung)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        for number, (already_open, with_reader) in enumerate(((False, False), (True, False), (True, True))):
            with self.subTest(already_open=already_open, with_reader=with_reader):
                box, again = self._reopened(f"tmp-fifo-{number}")
                record = json.loads(box.state_path.read_text())
                behind = json.dumps({**record, "generation": record["generation"] - 1})
                box.state_path.write_text(behind)  # behind, so the check writes the record again
                tmp = box.state_path.with_name(f"state.{os.getpid()}.tmp")
                os.mkfifo(tmp, 0o600)
                reader = None
                if with_reader:
                    reader = os.open(tmp, os.O_RDONLY | os.O_NONBLOCK)
                    self.addCleanup(os.close, reader)
                if not already_open:
                    box.unmount()
                signal.alarm(10)
                try:
                    with self.assertRaises(storage.StorageError) as ctx:
                        box.mount(again)
                finally:
                    signal.alarm(0)
                self.assertEqual(ctx.exception.code, "storage-failed")
                if reader is None:
                    self.assertFalse(box.mounted())
                else:
                    # Held open by the reader, the volume stays mounted (the shortcut never detaches one).
                    self.assertEqual(str(ctx.exception), "the record's temporary file is not a regular file")
                    self.assertEqual(os.read(reader, 64), b"")  # no writer left and nothing written into the FIFO
                    self.assertEqual(box.state_path.read_text(), behind)

    @unittest.skipIf(os.geteuid() == 0, "root opens every folder")
    def test_an_open_profile_whose_folder_cannot_be_opened_is_refused_and_unmounted(self):
        # The shortcut could not take its handle on P (cipher/, whose mode the volume's top folder takes, made
        # unreadable): it refused, but left the volume mounted, unchecked, for the next request to find (#1011 review,
        # round 2). An idle gocryptfs volume alone at P is unmounted now, as every other refusal of the shortcut does.
        box, again = self._reopened("unreadable")
        self.addCleanup(os.chmod, box.cipher, 0o700)
        os.chmod(box.cipher, 0)  # the volume's top folder has the mode of the folder it is made from
        with self.assertRaises(storage.StorageError) as ctx:
            box.mount(again)
        self.assertEqual((ctx.exception.code, str(ctx.exception)), ("storage-failed", "PermissionError"))
        self.assertFalse(box.mounted())

    def test_an_unlock_after_a_change_whose_record_folder_was_not_synced_syncs_it(self):
        # A change of the unlock methods whose record was renamed into place but whose folder sync failed says
        # "not-recorded": unlock once to record it. With the record in step, the check returned without syncing, so
        # that unlock left the rename as the failed change had, for a power loss to undo (#1011 review, round 3). The
        # folder is synced now on both paths, also when nothing is written.
        real_fsync = os.fsync

        def folder(fd: int) -> tuple[int, int] | None:
            st = os.fstat(fd)
            return (st.st_dev, st.st_ino) if stat.S_ISDIR(st.st_mode) else None

        def failing(fd: int) -> None:
            if folder(fd):
                raise OSError(errno.EIO, "the folder sync failed")
            real_fsync(fd)

        synced = []

        def syncing(fd: int) -> None:
            synced.append(folder(fd))
            real_fsync(fd)

        for number, already_open in enumerate((False, True)):
            with self.subTest(already_open=already_open):
                box, again = self._reopened(f"sync-{number}")
                record = json.loads(box.state_path.read_text())
                box.state_path.write_text(json.dumps({**record, "generation": record["generation"] - 1}))
                with mock.patch.object(storage.os, "fsync", side_effect=failing), self.assertRaises(OSError):
                    box._check_state(again)
                self.assertEqual(json.loads(box.state_path.read_text()), record)  # renamed into place, not synced
                if not already_open:
                    box.unmount()
                synced.clear()
                with mock.patch.object(storage.os, "fsync", side_effect=syncing):
                    box.mount(again)
                st = os.stat(box.state_path.parent)
                self.assertIn((st.st_dev, st.st_ino), synced)
                self.assertTrue(box.gocryptfs_mounted())

    def test_an_unlock_refuses_another_file_system_at_the_folder_without_opening_it(self):
        # The shortcut opened P before it read the mount table: a FUSE mount there whose directory open does not answer
        # held the state lock, and one whose open failed gave the error's name, not the reason (#1011 review, round 3).
        # Another file system already at P is refused now without P being opened.
        prof, _ = self.encrypted_profile()
        opened, real_open = [], os.open

        def opening(path, flags, *args, **kwargs):
            if os.fspath(path) == os.fspath(prof.path) and flags & os.O_DIRECTORY and not flags & os.O_PATH:
                opened.append(flags)
            return real_open(path, flags, *args, **kwargs)

        for name, rows in self._other_mounts(prof).items():
            opened.clear()
            with (
                self.subTest(name),
                self._mount_table(*rows) as fusermount,
                mock.patch.object(storage.os, "open", side_effect=opening),
                self.assertRaises(storage.StorageError) as ctx,
            ):
                profiles.unlock(prof, password=PASSWORD)
            self.assertEqual(ctx.exception.code, "storage-failed")
            self.assertIn("another file system", str(ctx.exception))
            self.assertEqual((opened, fusermount), ([], []))

    def test_an_open_profile_whose_record_is_a_folder_is_refused_and_unmounted(self):
        # A folder where the record goes: fdopen() refused the handle before the check that it is a regular file, and
        # the handle stayed open, so the volume stayed busy and the shortcut's unmount (which does not detach) left the
        # refused volume mounted (#1011 review, round 3). The handle is closed now and the idle volume unmounted.
        box, again = self._reopened("folder-record")
        box.state_path.unlink()
        box.state_path.mkdir()
        before = len(os.listdir("/proc/self/fd"))
        with self.assertRaises(storage.StorageError) as ctx:
            box.mount(again)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertFalse(box.mounted())
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)

    # -- #1003: settling an interrupted protection with another file system at P -------------------------------------

    def test_settling_an_interrupted_protection_leaves_another_file_system_at_the_profiles_folder(self):
        # The protection stopped with the files in staging, and the user mounted SSHFS at a new folder P. The next call
        # through profiles.container() (a lock request, the watcher, `nulavio run`, the chooser, an unlock) asked only
        # whether something was mounted at P: it unmounted that file system, deleted P and put the profile back there.
        # The undo now goes by the mount table's type: another file system at P, alone or over a gocryptfs volume, is
        # refused and left mounted, and the staged files, P and P.vault stay as they are. So is a second gocryptfs
        # volume over the first (round 2): only one of the two can be the protection's, and once the top one is
        # unmounted P's clean-up would delete files through the one under it. Its words said another file system was
        # there; since #1512 they say what is: the profile's volume, mounted more than once.
        calls = {
            "the settling itself": lambda prof: storage.recover_interrupted(prof.path),
            "nulavio run, the chooser": lambda prof: profiles.is_encrypted(prof),
            "a lock request": lambda prof: profiles.lock(prof),
            "the watcher": lambda prof: profiles.autolock(prof, grace=0, poll=0.01),
        }
        number = 0
        for key_file in (False, True):
            for call_name, call in calls.items():
                for mounts in ("alone", "over the volume", "a second volume over the volume"):
                    number += 1
                    prof, staging = self._interrupted_protection(f"cut-{number}", key_file=key_file)
                    root = storage.Container(prof.path).root
                    second = self._gocryptfs_row(prof, mount_id=b"41", parent=b"40")
                    rows = {**self._other_mounts(prof), "a second volume over the volume": [self._gocryptfs_row(prof), second]}[
                        mounts
                    ]
                    with (
                        self.subTest(call_name, mounts=mounts, key_file=key_file),
                        self._mount_table(*rows) as fusermount,
                    ):
                        with self.assertRaises(storage.StorageError) as ctx:
                            call(prof)
                        self.assertEqual(ctx.exception.code, "storage-failed")
                        twice = "the profile's volume is mounted at its folder more than once"
                        words = twice if mounts == "a second volume over the volume" else "another file system"
                        self.assertIn(words, str(ctx.exception))
                        self.assertNotIn("could not check", str(ctx.exception))  # its own words, not a failed look
                        self.assertEqual(fusermount, [])
                        self.assertEqual(storage.mountinfo_lines(), rows)
                        self.assertEqual((staging / "bookmarks.txt").read_text(), MARKER)
                        self.assertTrue(prof.path.is_dir())
                        self.assertTrue(root.is_dir())
                        self.assertEqual(storage._migration_id(root), storage._migration_id(staging))
                        self.assertEqual(storage.Container(prof.path).vault_path.exists(), key_file)

    def test_settling_an_interrupted_protection_leaves_another_folders_volume_at_the_profiles_folder(self):
        # #801 (from #1017's review, round 3): the undo took a lone gocryptfs volume at P for the protection's by the
        # mount table's type alone, so the user's volume of another encrypted folder, mounted at a new folder P after
        # the stop, was unmounted and the profile put back there. Its source is read now: only a volume served from
        # this profile's own P.vault/cipher is the protection's; another one is refused ("storage-failed") as another
        # file system is, and left mounted, with the staged files, P and P.vault as they are.
        calls = {
            "the settling itself": lambda prof: storage.recover_interrupted(prof.path),
            "nulavio run, the chooser": lambda prof: profiles.is_encrypted(prof),
            "a lock request": lambda prof: profiles.lock(prof),
            "the watcher": lambda prof: profiles.autolock(prof, grace=0, poll=0.01),
        }
        number = 0
        for key_file in (False, True):
            for call_name, call in calls.items():
                number += 1
                prof, staging = self._interrupted_protection(f"foreign-{number}", key_file=key_file)
                root = storage.Container(prof.path).root
                rows = self._foreign_volumes(prof)["another encrypted folder"]
                with self.subTest(call_name, key_file=key_file), self._mount_table(*rows) as fusermount:
                    with self.assertRaises(storage.StorageError) as ctx:
                        call(prof)
                    self.assertEqual(ctx.exception.code, "storage-failed")
                    self.assertIn("another encrypted folder", str(ctx.exception))
                    self.assertNotIn("could not check", str(ctx.exception))  # its own words, not a failed look
                    self.assertEqual(fusermount, [])
                    self.assertEqual(storage.mountinfo_lines(), rows)
                    self.assertEqual((staging / "bookmarks.txt").read_text(), MARKER)
                    self.assertTrue(prof.path.is_dir())
                    self.assertTrue(root.is_dir())
                    self.assertEqual(storage._migration_id(root), storage._migration_id(staging))
                    self.assertEqual(storage.Container(prof.path).vault_path.exists(), key_file)
        # The protection's own volume, alone at P, is still unmounted and the profile put back.
        prof, staging = self._interrupted_protection("own-volume", key_file=True)
        with self._mount_table(self._gocryptfs_row(prof)) as fusermount:
            self.assertEqual(storage.recover_interrupted(prof.path), "undone")
            self.assertEqual(len(fusermount), 1)
        self.assertEqual((prof.path / "bookmarks.txt").read_text(), MARKER)
        self.assertFalse(staging.exists())

    def test_another_file_system_at_the_profiles_folder_is_refused_before_its_engine_lock_is_read(self):
        # #1043 review: with another file system at P (the user's bind mount of another open profile, say), P/lock is
        # that profile's engine's. Read first, it made the settling refuse with "in-use", which a lock request goes on
        # past (`closing`), to the engine named there and the unmount. The mount table is read first again: refused
        # with "storage-failed" as before #1033, nothing unmounted, no process signalled, everything left as it is.
        calls = {
            "the settling itself": lambda prof: storage.recover_interrupted(prof.path),
            "nulavio run, the chooser": lambda prof: profiles.is_encrypted(prof),
            "a lock request": lambda prof: profiles.lock(prof),
        }
        number = 0
        for key_file in (False, True):
            for call_name, call in calls.items():
                for mounts in ("alone", "over the volume"):
                    number += 1
                    prof, staging = self._interrupted_protection(f"bound-{number}", key_file=key_file)
                    (prof.path / "lock").symlink_to(f"127.0.1.1:+{os.getpid()}")  # a live engine's, by its lock
                    rows = self._other_mounts(prof)[mounts]
                    with (
                        self.subTest(call_name, mounts=mounts, key_file=key_file),
                        self._mount_table(*rows) as fusermount,
                        mock.patch.object(os, "kill", wraps=os.kill) as kill,
                    ):
                        with self.assertRaises(storage.StorageError) as ctx:
                            call(prof)
                        self.assertEqual(ctx.exception.code, "storage-failed")
                        self.assertIn("another file system", str(ctx.exception))
                        self.assertEqual(fusermount, [])
                        self.assertFalse([c for c in kill.call_args_list if c.args[1] != 0], kill.call_args_list)
                        self.assertEqual(storage.mountinfo_lines(), rows)
                        self.assertEqual((staging / "bookmarks.txt").read_text(), MARKER)
                        self.assertEqual(storage.Container(prof.path).vault_path.exists(), key_file)

    def test_anything_but_a_folder_at_the_staging_path_keeps_the_refusal_of_another_file_system_at_p(self):
        # #1068 review, round 1: what is at P.plaintext-migrating (#1032) was read before the mount table, and a lock
        # request and the watcher go on past its refusal (UnsafeStaging, `closing`), on to the unmount at P: with SSHFS
        # there, over the profile's volume too, they unmounted the user's file system. Before #1032 the undo read the
        # mount table and refused with "storage-failed", which nothing goes on past (#1043 review). It still does: by the
        # mount table's type alone (#1017), nothing unmounted, everything left as it is.
        calls = {
            "the settling itself": lambda prof: storage.recover_interrupted(prof.path),
            "nulavio run, the chooser": lambda prof: profiles.is_encrypted(prof),
            "a lock request": lambda prof: profiles.lock(prof),
            "the watcher": lambda prof: profiles.autolock(prof, grace=0, poll=0.01),
        }
        number = 0
        for kind in ("a file", "a link that leads nowhere"):
            for call_name, call in calls.items():
                for mounts in ("alone", "over the volume"):
                    number += 1
                    prof, staging = self._interrupted_protection(f"unsafe-{number}", key_file=True)
                    shutil.rmtree(staging)
                    if kind == "a file":
                        staging.write_text("a file a sync tool left")
                    else:
                        staging.symlink_to(self.tmp / "gone")
                    rows = self._other_mounts(prof)[mounts]
                    with (
                        self.subTest(call_name, kind=kind, mounts=mounts),
                        self._mount_table(*rows) as fusermount,
                    ):
                        with self.assertRaises(storage.StorageError) as ctx:
                            call(prof)
                        self.assertEqual(ctx.exception.code, "storage-failed")
                        self.assertIn("another file system", str(ctx.exception))
                        self.assertEqual(fusermount, [])
                        self.assertEqual(storage.mountinfo_lines(), rows)
                        self.assertTrue(os.path.lexists(staging))
                        self.assertTrue(storage.Container(prof.path).vault_path.exists())

    def test_a_refusal_at_p_keeps_its_own_words_beside_an_unsafe_staging_entry_or_a_finished_copy(self):
        # #1517: _check_staging_mount(), which _staged() asks beside anything but a folder at P.plaintext-migrating and
        # the settling asks beside a finished copy's marker, wrapped _protection_volume()'s refusal of what is at P as a
        # failed look: "could not check whether profile 'x' is mounted (another file system ...)", a MountCheckFailed.
        # The look did not fail: it read P and refused what it found. It keeps its own words and its type now, as the
        # undo's own look does (#1003), and the settling, a lock request and the watcher still stop at it.
        calls = {
            "the settling itself": lambda prof: storage.recover_interrupted(prof.path),
            "nulavio run, the chooser": lambda prof: profiles.is_encrypted(prof),
            "a lock request": lambda prof: profiles.lock(prof),
            "the watcher": lambda prof: profiles.autolock(prof, grace=0, poll=0.01),
        }
        twice = "the profile's volume is mounted at its folder more than once"
        number = 0
        for beside in ("a file at the staging path", "a finished copy's marker"):
            for call_name, call in calls.items():
                for mounts in ("alone", "a second volume over the volume"):
                    number += 1
                    prof, staging = self._interrupted_protection(f"words-{number}", key_file=True)
                    root = storage.Container(prof.path).root
                    if beside == "a file at the staging path":
                        shutil.rmtree(staging)
                        staging.write_text("a file a sync tool left")
                    else:
                        (root / storage.MIGRATED).write_text("")
                    second = self._gocryptfs_row(prof, mount_id=b"41", parent=b"40")
                    rows = {
                        "alone": [self._sshfs_row(prof)],
                        "a second volume over the volume": [self._gocryptfs_row(prof), second],
                    }[mounts]
                    with (
                        self.subTest(call_name, beside=beside, mounts=mounts),
                        self._mount_table(*rows) as fusermount,
                    ):
                        with self.assertRaises(storage.StorageError) as ctx:
                            call(prof)
                        self.assertEqual(ctx.exception.code, "storage-failed")
                        self.assertNotIsInstance(ctx.exception, (storage.MountCheckFailed, storage.UnsafeStaging))
                        words = twice if mounts == "a second volume over the volume" else "another file system"
                        self.assertIn(words, str(ctx.exception))
                        self.assertIn("the interrupted protection is not undone", str(ctx.exception))
                        self.assertNotIn("could not check", str(ctx.exception))  # its own words, not a failed look
                        self.assertEqual(fusermount, [])
                        self.assertEqual(storage.mountinfo_lines(), rows)
                        self.assertTrue(os.path.lexists(staging))
                        self.assertTrue(storage.Container(prof.path).vault_path.exists())
                        self.assertEqual((root / storage.MIGRATED).exists(), beside == "a finished copy's marker")

    def test_a_failed_look_at_p_beside_a_finished_copy_is_still_a_failed_mount_check(self):
        # #1517: what the finished copy's marker path wraps is still wrapped (mount_check_failed): a mount table that
        # cannot be read at P (an OSError, which the watcher looks at again) and a link loop at P (UnresolvedFolder,
        # which it stops at). Neither is taken for nothing at P: the marker and the staged copy stay as they are.
        real_resolve = Path.resolve
        for number, failure in enumerate(("an unreadable table", "a link loop at P")):
            prof, staging = self._interrupted_protection(f"failed-look-{number}", key_file=True)
            root = storage.Container(prof.path).root
            (root / storage.MIGRATED).write_text("")

            def unreadable(*, strict=False):
                if strict:
                    raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), "/proc/self/mountinfo")
                return []

            def resolve(path, *args, _prof=prof, **kwargs):
                if path == _prof.path:
                    raise RuntimeError(f"Symlink loop from {str(path)!r}")
                return real_resolve(path, *args, **kwargs)

            with self.subTest(failure), self._mount_table() as fusermount, contextlib.ExitStack() as context:
                if failure == "an unreadable table":  # the staging path's own look reads no mount there, P's fails
                    context.enter_context(mock.patch.object(storage, "mounted_paths", return_value=set()))
                    context.enter_context(mock.patch.object(storage, "mountinfo_lines", side_effect=unreadable))
                else:
                    context.enter_context(mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve))
                with self.assertRaises(storage.MountCheckFailed) as ctx:
                    storage.recover_interrupted(prof.path)
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertIn(f"could not check whether profile '{prof.name}' is mounted", str(ctx.exception))
                self.assertEqual(ctx.exception.os_error, failure == "an unreadable table")
                self.assertEqual(fusermount, [])
                self.assertEqual((staging / "bookmarks.txt").read_text(), MARKER)
                self.assertTrue((root / storage.MIGRATED).exists())

    def test_a_mount_table_that_cannot_be_read_beside_anything_but_a_folder_at_the_staging_path_stops_a_lock(self):
        # #1068 review, round 2: the refusal of what is at P.plaintext-migrating read the mount table leniently, so a
        # read that failed once (ENOMEM) was taken for nothing at P, and the refusal stayed UnsafeStaging, which a lock
        # request and the watcher go on past: the lock's own strict read (#1050) then found the user's SSHFS at P and
        # unmounted it. That read is strict now, and a failure is "storage-failed" (StorageError, not UnsafeStaging),
        # which nothing goes on past. Only the first read fails here: every later one shows SSHFS at P. Since #1496 a
        # lock's first read is the look _container() makes before it settles anything (_covered): failed there, the
        # settling still runs and refuses (a look that cannot be made is not a refusal of P); with that look left out,
        # the failed read is the settling's own, as this test was written.
        cases = itertools.product(("a file", "a link that leads nowhere"), ("the first look", "the settling's look"))
        for number, (kind, failing) in enumerate(cases):
            prof, staging = self._interrupted_protection(f"enomem-{number}", key_file=True)
            shutil.rmtree(staging)
            if kind == "a file":
                staging.write_text("a file a sync tool left")
            else:
                staging.symlink_to(self.tmp / "gone")
            rows = self._other_mounts(prof)["alone"]
            gate = mock.patch.object(profiles, "_covered", return_value=False) if failing != "the first look" else None
            with self.subTest(kind, failing=failing), self._mount_table(*rows) as fusermount, gate or contextlib.nullcontext():
                faked, failed = storage.mountinfo_lines, []

                def once(*, strict=False, _faked=faked, _failed=failed):
                    if not _failed:
                        _failed.append(True)
                        if strict:
                            raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), "/proc/self/mountinfo")
                        return []  # as paths.mountinfo_lines reads a table it cannot read, leniently
                    return _faked(strict=strict)

                with (
                    mock.patch.object(storage, "mountinfo_lines", side_effect=once),
                    self.assertRaises(storage.StorageError) as ctx,
                ):
                    profiles.lock(prof)
                self.assertNotIsInstance(ctx.exception, storage.UnsafeStaging)
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertEqual(fusermount, [])
                self.assertEqual(storage.mountinfo_lines(), rows)
                self.assertTrue(os.path.lexists(staging))
                self.assertTrue(storage.Container(prof.path).vault_path.exists())

    def test_a_link_loop_at_p_beside_anything_but_a_folder_at_the_staging_path_is_the_helpers_storage_failed(self):
        # #1068 review, round 2: the refusal's look at the mount table resolves P, which raises RuntimeError on a link
        # loop on Python 3.11 and 3.12 (faked here, for every resolve of P). That escaped the helper's answer, which
        # reads only the Vault's own errors: `status` ended in a traceback, where on main a link that leads nowhere at
        # the staging path was taken for nothing there. It is "storage-failed" now, as for a lock (#1050).
        prof, staging = self._interrupted_protection("loop", key_file=False)
        shutil.rmtree(staging)
        staging.symlink_to(self.tmp / "gone")
        real_resolve = Path.resolve

        def resolve(path, *args, **kwargs):
            if path == prof.path:
                raise RuntimeError(f"Symlink loop from {str(path)!r}")
            return real_resolve(path, *args, **kwargs)

        with (
            mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve),
            self.assertRaises(storage.StorageError) as ctx,
        ):
            vault_cli.api_request({"op": "status", "path": str(prof.path)})
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertIn("Symlink loop", str(ctx.exception))
        self.assertTrue(os.path.lexists(staging))

    def test_a_link_loop_at_p_beside_a_folder_at_the_staging_path_is_the_helpers_storage_failed(self):
        # #1131 review: the undo's own look at the mount table, past the staging checks, is strict now and resolves P,
        # which raises RuntimeError on a link loop on Python 3.11 and 3.12 (faked here, for every resolve of P). Beside
        # a folder at P.plaintext-migrating, which passes those checks, that RuntimeError escaped the helper's answer:
        # `status` ended in a traceback. It is "storage-failed" now, and the staged files and P.vault stay as they are.
        prof, staging = self._interrupted_protection("loop-folder", key_file=True)
        real_resolve = Path.resolve

        def resolve(path, *args, **kwargs):
            if path == prof.path:
                raise RuntimeError(f"Symlink loop from {str(path)!r}")
            return real_resolve(path, *args, **kwargs)

        with (
            self._mount_table() as fusermount,
            mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve),
            self.assertRaises(storage.StorageError) as ctx,
        ):
            vault_cli.api_request({"op": "status", "path": str(prof.path)})
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertIn("Symlink loop", str(ctx.exception))
        self.assertEqual(fusermount, [])
        self.assertEqual((staging / "bookmarks.txt").read_text(), MARKER)
        self.assertTrue(storage.Container(prof.path).vault_path.exists())

    def test_a_file_system_mounted_at_the_staging_path_is_not_settled(self):
        # #1068 review, round 2: the user's SSHFS mounted at P.plaintext-migrating has a folder of the user's as its
        # root, which passed the lstat checks of #1032. Without the marker of a complete copy the undo deleted P and
        # P.vault before the rename of a mount point failed (EBUSY); with it, the "finished" branch deleted the files
        # inside the mounted file system. A protection never makes a mount point there (the rename of one fails), so
        # anything mounted there is refused as anything else is (UnsafeStaging, "staging-refused"), before the lock is
        # asked for and again under it, and P, P.vault, the marker and the entry are left as they are. Only the mount
        # table's mount point field is read: no type, source or id (#1017). A table that cannot be read is no proof
        # that nothing is mounted there: refused too.
        for number, (marker, table) in enumerate(
            ((False, "a mount"), (True, "a mount"), (False, "unreadable"), (True, "unreadable"))
        ):
            prof, staging = self._interrupted_protection(f"mounted-staging-{number}", key_file=True)
            (prof.path / "kept.txt").write_text("the folder P")
            root = storage.Container(prof.path).root
            if marker:
                (root / storage.MIGRATED).write_text("")
            row = b"36 35 0:99 / " + mount_field(staging) + b" rw,nosuid - fuse.sshfs host:/home rw"
            calls = {
                "the settling itself": lambda path: storage.recover_interrupted(path),
                "the helper's status": lambda path: vault_cli.api_request({"op": "status", "path": str(path)}),
            }
            for call_name, call in calls.items():
                with self.subTest(call_name, marker=marker, table=table), self._mount_table(row) as fusermount:
                    context = contextlib.nullcontext()
                    if table == "unreadable":  # read leniently, as paths.mountinfo_lines does: an empty table

                        def unreadable(*, strict=False):
                            if strict:
                                raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), "/proc/self/mountinfo")
                            return []

                        context = mock.patch.object(storage, "mountinfo_lines", side_effect=unreadable)
                    with context, self.assertRaises(storage.StorageError) as ctx:
                        call(prof.path)
                    # A mount there is not a protection's ("staging-refused", #1069); a table that cannot be read says
                    # nothing of the folder, which may be the protection's own: not one to move away on a guess.
                    self.assertEqual(ctx.exception.code, "staging-refused" if table == "a mount" else "storage-failed")
                    self.assertEqual(fusermount, [])
                    self.assertEqual((staging / "bookmarks.txt").read_text(), MARKER)
                    self.assertEqual((prof.path / "kept.txt").read_text(), "the folder P")
                    self.assertTrue(storage.Container(prof.path).vault_path.exists())
                    self.assertEqual((root / storage.MIGRATED).exists(), marker)

    def test_a_mount_at_the_staging_path_is_said_to_be_mounted_whatever_its_root_is(self):
        # #1121 review: a bind-mounted file there, or a mount whose root is another user's (an ext4 volume's root), was
        # said to be "a file" or "a folder of another user's", read before the mount table: a mount point, which cannot
        # be moved away before it is unmounted. A confirmed mount is said first now; a table that cannot be read leaves
        # a file or another user's folder as it is (known: not a protection's either way), refused as before.
        def unreadable(*, strict=False):
            if strict:
                raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), "/proc/self/mountinfo")
            return []

        for root_kind in ("a file", "a folder of another user's"):
            _prof, staging = self._interrupted_protection(f"mounted-{root_kind[2:6]}", key_file=False)
            if root_kind == "a file":
                shutil.rmtree(staging)
                staging.write_text("a file bind-mounted there")
                owner = contextlib.nullcontext()
            else:
                owner = mock.patch.object(storage.os, "getuid", return_value=os.getuid() + 1)
            row = b"36 35 0:99 / " + mount_field(staging) + b" rw,nosuid - ext4 /dev/sdb1 rw"
            for table, what in (("a mount", "a mounted file system"), ("unreadable", root_kind)):
                with self.subTest(root_kind, table=table), self._mount_table(row), owner:
                    context = contextlib.nullcontext()
                    if table == "unreadable":
                        context = mock.patch.object(storage, "mountinfo_lines", side_effect=unreadable)
                    with context, self.assertRaises(storage.UnsafeStaging) as ctx:
                        storage._staged_folder(staging)
                    self.assertEqual((ctx.exception.code, ctx.exception.what), ("staging-refused", what))

    def test_a_lock_goes_past_a_file_at_the_staging_path_only_once_the_table_at_p_was_read(self):
        # #1121 review, round 2: a file there now reads the mount table for its label first, and a read that fails
        # there is not "storage-failed". What a lock request goes on past (UnsafeStaging, profiles.container's
        # `closing`) is still decided by _staged's strict read of the table at P, as on main: past it only when that
        # read succeeds and finds nothing, or the protection's volume, at P. A failed read there, another file
        # system at P, or a lone volume of another encrypted folder there (by its source, #801), is "storage-failed"
        # (StorageError), which nothing goes on past.
        prof, staging = self._interrupted_protection("staging-file-reads", key_file=True)
        shutil.rmtree(staging)
        staging.write_text("a file a sync tool left")
        at_ps = {
            "nothing": ([], storage.UnsafeStaging),
            "the protection's volume": ([self._gocryptfs_row(prof)], storage.UnsafeStaging),
            "unreadable": ([], None),
            "another file system": ([self._sshfs_row(prof)], None),
            "another encrypted folder's volume": (self._foreign_volumes(prof)["another encrypted folder"], None),
        }
        for at_p, (rows, refused) in at_ps.items():
            strict_reads = []

            def first_fails(*, strict=False, rows=rows, at_p=at_p, strict_reads=strict_reads):
                if strict:
                    strict_reads.append(1)
                    if len(strict_reads) == 1 or at_p == "unreadable":
                        raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), "/proc/self/mountinfo")
                return list(rows)

            with self.subTest(at_p), mock.patch.object(storage, "mountinfo_lines", side_effect=first_fails):
                with self.assertRaises(storage.StorageError) as ctx:
                    storage.recover_interrupted(prof.path)
                self.assertEqual(len(strict_reads), 2)
                if refused:
                    self.assertIsInstance(ctx.exception, refused)
                    self.assertEqual((ctx.exception.code, ctx.exception.what), ("staging-refused", "a file"))
                else:
                    self.assertNotIsInstance(ctx.exception, storage.UnsafeStaging)
                    self.assertEqual(ctx.exception.code, "storage-failed")
            self.assertEqual(staging.read_text(), "a file a sync tool left")
            self.assertTrue(prof.path.is_dir())
            self.assertTrue(storage.Container(prof.path).vault_path.exists())

    def test_settling_an_interrupted_protection_still_unmounts_its_own_volume(self):
        # A copy killed while the new volume was mounted at P leaves gocryptfs alone there: it is unmounted and the
        # profile put back, as before (with a real volume: InterruptedMigrationTest.test_a_killed_copy_is_undone_...).
        prof, staging = self._interrupted_protection("killed-copy", key_file=True)
        with self._mount_table(self._gocryptfs_row(prof)) as fusermount:
            self.assertEqual(storage.recover_interrupted(prof.path), "undone")
            self.assertEqual(fusermount, [["-u", str(prof.path)]])
            self.assertEqual(storage.mountinfo_lines(), [])
        self.assertFalse(staging.exists())
        self.assertFalse(storage.Container(prof.path).root.exists())
        self.assertEqual((prof.path / "bookmarks.txt").read_text(), MARKER)


class OverlappingUnlockTest(StorageCase):
    """Two unlocks of one profile at once (#620): two unlock tabs, the chooser and a tab, a phone approval during a
    password unlock, `nulavio vault unlock` beside the browser. gocryptfs keeps the mode of the volume's root as the
    mode of P.vault/cipher, so a chmod of the profile's folder by its path while the volume is mounted there makes
    the encrypted folder read-only, and every later unlock opens a profile the engine cannot write to."""

    def hold_at_the_lock(self, callers: int = 2) -> None:
        """The first `callers` calls to the state lock wait for each other: all have passed the checks made before
        it, as when the requests come at the same moment. Later calls go straight through."""
        gate = threading.Barrier(callers, timeout=20)
        count = []
        guard = threading.Lock()
        real = storage.Container._state_lock

        def held(box, *args, **kwargs):
            with guard:
                count.append(1)
                first = len(count) <= callers
            if first:
                gate.wait()
            return real(box, *args, **kwargs)

        patcher = mock.patch.object(storage.Container, "_state_lock", held)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_two_unlocks_at_once_both_open_the_profile_and_leave_it_writable(self):
        prof, _code = self.encrypted_profile()
        box = profiles.container(prof)
        self.hold_at_the_lock()
        opened, failed = [], []

        def unlock() -> None:
            try:
                opened.append(profiles.unlock(prof, password=PASSWORD))
            except BaseException as exc:  # reported by the assertion below
                failed.append(f"{getattr(exc, 'code', type(exc).__name__)}: {exc}")

        threads = [threading.Thread(target=unlock, daemon=True) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        for vault in opened:
            self.addCleanup(vault.lock)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(failed, [])  # the one that did not mount says the profile is open, which it is
        self.assertEqual(len(opened), 2)
        self.assertTrue(all(vault.unlocked for vault in opened))
        self.assertTrue(box.mounted())
        self.assertEqual(mode(box.cipher), 0o700)
        (prof.path / "prefs.js").write_text("inside")
        profiles.lock(prof)
        self.assertEqual(mode(box.cipher), 0o700)
        self.assertEqual(mode(prof.path), 0o500)
        profiles.unlock(prof, password=PASSWORD).lock()
        self.assertEqual((prof.path / "prefs.js").read_text(), "inside")
        (prof.path / "prefs.js").write_text("again")  # the profile's own folder still takes writes
        profiles.lock(prof)

    def test_mount_says_whether_it_mounted_the_volume_or_found_it_open(self):
        # #793, #802: only the unlock that mounted the volume locks it again when its own watcher cannot start.
        box, vault = self.new_container()
        self.assertIs(box.mount(vault), True)
        second = box.load_vault()
        second.unlock_password(PASSWORD)
        self.addCleanup(second.lock)
        self.assertIs(box.mount(second), False)
        box.unmount()

    def test_of_two_unlocks_at_once_one_mounted_the_profile_and_the_other_found_it_open(self):
        # #793: the one that waited at the state lock while the other mounted knows it did not open the profile.
        prof, _code = self.encrypted_profile()
        self.hold_at_the_lock()
        opened, failed = [], []

        def unlock() -> None:
            try:
                opened.append(profiles.unlock(prof, password=PASSWORD))
            except BaseException as exc:  # reported by the assertion below
                failed.append(f"{getattr(exc, 'code', type(exc).__name__)}: {exc}")

        threads = [threading.Thread(target=unlock, daemon=True) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        for vault in opened:
            self.addCleanup(vault.lock)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(failed, [])
        self.assertEqual(sorted(vault.found_open for vault in opened), [False, True])
        profiles.lock(prof)

    def unlock_request(self, prof: profile.Profile) -> dict:
        return {"op": "unlock", "path": str(prof.path), "method": "password", "secret": PASSWORD}

    def test_a_helper_unlock_whose_watcher_cannot_start_locks_the_profile_it_opened(self):
        # Audit V7: no watcher would lock the profile once its browser closes, so the unlock that opened it fails
        # closed. The helper answers the error (`failed`).
        prof, _code = self.encrypted_profile()
        box = profiles.container(prof)
        watcher = mock.patch.object(vault_cli, "spawn_autolock", side_effect=OSError(errno.EMFILE, "Too many open files"))
        with watcher as spawn, self.assertRaises(OSError):
            vault_cli.api_request(self.unlock_request(prof))
        spawn.assert_called_once()
        self.assertFalse(box.mounted())
        self.assertEqual(mode(prof.path), 0o500)

    def test_a_helper_unlock_that_found_the_profile_open_leaves_it_open_when_its_watcher_cannot_start(self):
        # #793, #802: another unlock opened the profile and started its watcher; this one's watcher cannot start. It
        # answers the error and does not lock the profile under the other unlock, which was told it is unlocked.
        prof, _code = self.encrypted_profile()
        box = profiles.container(prof)
        with mock.patch.object(vault_cli, "spawn_autolock") as first_watcher:
            self.assertEqual(vault_cli.api_request(self.unlock_request(prof)), {"unlocked": True})
        first_watcher.assert_called_once()
        (prof.path / "prefs.js").write_text("inside")
        watcher = mock.patch.object(vault_cli, "spawn_autolock", side_effect=OSError(errno.EMFILE, "Too many open files"))
        with watcher as spawn, self.assertRaises(OSError):
            vault_cli.api_request(self.unlock_request(prof))
        spawn.assert_called_once()
        self.assertTrue(box.mounted())
        self.assertEqual((prof.path / "prefs.js").read_text(), "inside")
        (prof.path / "prefs.js").write_text("again")  # still the open, writable profile
        profiles.lock(prof)

    def test_a_helper_unlock_that_waited_while_another_opened_the_profile_leaves_it_open_when_its_watcher_fails(self):
        # #793 (since #783): this unlock passed what comes before the state lock with the profile locked, and waited
        # there while another unlock mounted it. It found the profile open, so its watcher's failure locks nothing.
        prof, _code = self.encrypted_profile()
        box = profiles.container(prof)
        waiting, go = threading.Event(), threading.Event()
        real_lock = storage.Container._state_lock

        def lock(container, *args, **kwargs):
            if threading.current_thread().name == "second-unlock":  # only its mount takes the lock on this path
                waiting.set()
                go.wait(20)
            return real_lock(container, *args, **kwargs)

        def spawn(_prof) -> None:
            if threading.current_thread().name == "second-unlock":
                raise OSError(errno.EMFILE, "Too many open files")

        failed = []

        def second() -> None:
            try:
                vault_cli.api_request(self.unlock_request(prof))
            except OSError as exc:
                failed.append(exc)

        thread = threading.Thread(target=second, name="second-unlock", daemon=True)
        with (
            mock.patch.object(storage.Container, "_state_lock", lock),
            mock.patch.object(vault_cli, "spawn_autolock", side_effect=spawn),
        ):
            thread.start()
            self.assertTrue(waiting.wait(20))
            self.assertFalse(box.mounted())
            self.assertEqual(vault_cli.api_request(self.unlock_request(prof)), {"unlocked": True})  # the first one
            go.set()
            thread.join(60)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(failed), 1)
        self.assertTrue(box.mounted())
        profiles.lock(prof)

    def test_a_volume_mounted_while_this_unlock_waited_is_not_taken_for_plaintext(self):
        # The other request mounted the volume while this one waited for the state lock: the files in the folder are
        # the volume's own, not plaintext in a locked profile. Both checks are made under the lock, mounted first.
        box, vault = self.new_container()
        box.mount(vault)
        (box.mountpoint / "prefs.js").write_text("inside")
        second = box.load_vault()
        second.unlock_password(PASSWORD)
        self.addCleanup(second.lock)
        box.mount(second)
        self.assertTrue(box.mounted())
        self.assertEqual(mode(box.cipher), 0o700)
        self.assertEqual((box.mountpoint / "prefs.js").read_text(), "inside")
        box.unmount()

    def test_a_request_whose_key_file_changed_meanwhile_opens_nothing_on_the_open_profile(self):
        # It read the key file before a change to the unlock methods (a phone unlock whose envelope was removed while
        # the phone answered), and another unlock opened the profile meanwhile: "changed", as when nothing is
        # mounted, never an unlock acknowledged with a key file that is gone (U-T21, #783 review).
        prof, _code = self.encrypted_profile()
        box = profiles.container(prof)
        stale = box.load_vault()
        stale.unlock_password(PASSWORD)
        self.addCleanup(stale.lock)
        change = box.load_vault()
        change.unlock_password(PASSWORD)
        try:
            with box.recording(change) as record:
                change.add_password("a second password", FAST)
                change.save()
                record()
        finally:
            change.lock()
        profiles.unlock(prof, password=PASSWORD).lock()
        self.addCleanup(box.unmount)
        with self.assertRaises(storage.StorageError) as ctx:
            box.mount(stale)
        self.assertEqual(ctx.exception.code, "changed")
        self.assertTrue(box.mounted())  # the other unlock's profile stays open
        self.assertEqual(mode(box.cipher), 0o700)

    def test_a_key_file_whose_generation_was_rewritten_as_another_number_type_meanwhile_opens_nothing(self):
        # Read with a whole-number generation, then the file on disk got the same value as 1.0 or true while the unlock
        # waited (for the phone): a fresh load reads that file as damaged (#1022), so the mount must not take it for
        # the file it read because Python counts 1, 1.0 and true as equal (#1027 review, round 1).
        box, vault = self.new_container()
        meta = json.loads(box.vault_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["generation"], 1)
        for rewritten in (1.0, True):
            with self.subTest(generation=rewritten):
                waiting = box.load_vault()
                waiting.unlock_password(PASSWORD)
                self.addCleanup(waiting.lock)
                box.vault_path.write_text(json.dumps({**meta, "generation": rewritten}), encoding="utf-8")
                with self.assertRaises(storage.StorageError) as ctx:
                    box.mount(waiting)
                self.assertEqual(ctx.exception.code, "changed")
                self.assertFalse(box.mounted())
                box.vault_path.write_text(json.dumps(meta), encoding="utf-8")
        box.mount(vault)  # the file as it was read still opens the profile
        self.addCleanup(box.unmount)
        self.assertTrue(box.mounted())

    def read_from_the_backup_then_primary_restored(self, name: str, *, backup_newer: bool, open_profile: bool):
        """A request that read vault.json.bak (vault.json was damaged), then vault.json put back alone while it waited
        (for the state lock, or for the phone), with another method set (#806). `backup_newer`: the .bak holds
        generation 2 with a second password, left by a save interrupted between its two writes, and the primary put
        back is generation 1 without it (the #1027 review's rollback); otherwise the .bak is generation 1 and the
        primary put back is generation 2, the request's password removed from it. Returns the box, the waiting
        request (unlocked) and the password a fresh unlock opens the profile with."""
        other = "another artificial password 6"
        box, vault = self.new_container(name)
        box.mount(vault)  # the volume's record at generation 1
        if not open_profile:
            box.unmount()
        first = box.vault_path.read_bytes()
        newer = box.load_vault()
        newer.unlock_password(PASSWORD)
        try:
            used = newer.opened_with
            newer.add_password(other, FAST)
            if not backup_newer:
                newer.remove(used)
            newer.save()  # both copies at generation 2
        finally:
            newer.lock()
        second = box.vault_path.read_bytes()
        backup = box.vault_path.with_suffix(".json.bak")
        backup.write_bytes(second if backup_newer else first)
        box.vault_path.write_text("{", encoding="utf-8")  # damaged: a fresh load reads the .bak
        waiting = box.load_vault()
        self.assertTrue(waiting.from_backup)
        waiting.unlock_password(other if backup_newer else PASSWORD)
        self.addCleanup(waiting.lock)
        box.vault_path.write_bytes(first if backup_newer else second)  # the primary put back alone
        self.assertFalse(Vault.as_on_disk(box.vault_path).from_backup)  # load() would remove an older .bak (#806)
        self.assertEqual(backup.read_bytes(), second if backup_newer else first)  # the copy the request read is unchanged
        return box, waiting, PASSWORD if backup_newer else other

    def test_a_request_read_from_the_backup_opens_nothing_once_the_primary_is_put_back_alone(self):
        # A fresh unlock reads the primary put back, which no longer has the method the request used: "changed", for
        # a locked profile (never mounted with the copy) and an open one (never acknowledged), never the copy that
        # is no longer what a fresh load reads (#806).
        for open_profile in (False, True):
            with self.subTest(open_profile=open_profile):
                name = "open" if open_profile else "locked"
                box, waiting, fresh_password = self.read_from_the_backup_then_primary_restored(
                    name, backup_newer=False, open_profile=open_profile
                )
                with self.assertRaises(storage.StorageError) as ctx:
                    box.mount(waiting)
                self.assertEqual(ctx.exception.code, "changed")
                self.assertEqual(box.mounted(), open_profile)  # the other unlock's profile stays open
                fresh = box.load_vault()
                with self.assertRaises(VaultError):
                    fresh.unlock_password(PASSWORD)  # the method the request used is gone from what is on disk
                fresh.unlock_password(fresh_password)
                self.addCleanup(fresh.lock)
                self.assertIs(box.mount(fresh), not open_profile)
                box.unmount()

    def test_a_request_read_from_a_newer_backup_does_not_move_the_record_past_the_primary_put_back(self):
        # The .bak holds generation 2 (a save interrupted between its two writes), the primary is damaged, then the
        # generation-1 primary is put back while the request waits: mounting with the copy moved the volume's record
        # to 2, and every fresh unlock after a lock was refused as a rollback (#806, #1027 review). Now "changed",
        # locked and open, and the record stays where the primary put back can open it.
        for open_profile in (False, True):
            with self.subTest(open_profile=open_profile):
                name = "open" if open_profile else "locked"
                box, waiting, fresh_password = self.read_from_the_backup_then_primary_restored(
                    name, backup_newer=True, open_profile=open_profile
                )
                with self.assertRaises(storage.StorageError) as ctx:
                    box.mount(waiting)
                self.assertEqual(ctx.exception.code, "changed")
                self.assertEqual(box.mounted(), open_profile)
                if open_profile:
                    box.unmount()
                fresh = box.load_vault()
                self.assertFalse(fresh.from_backup)
                fresh.unlock_password(fresh_password)
                self.addCleanup(fresh.lock)
                self.assertIs(box.mount(fresh), True)  # no rollback: the record is still at generation 1
                box.unmount()

    def test_an_unlock_restores_an_encrypted_folder_left_read_only(self):
        # What the overlapping unlocks of earlier versions left behind: P.vault/cipher at 0500.
        box, vault = self.new_container()
        box.mount(vault)
        (box.mountpoint / "prefs.js").write_text("inside")
        box.unmount()
        os.chmod(box.cipher, 0o500)
        box.mount(vault)
        self.assertEqual(mode(box.cipher), 0o700)
        (box.mountpoint / "lock").write_text("engine")
        box.unmount()
        self.assertEqual(mode(box.mountpoint), 0o500)

    def test_a_repair_that_cannot_be_made_does_not_keep_the_profile_locked(self):
        # A link at P.vault/cipher, or a file system that refuses the chmod: the profile opened before #620's repair.
        box, vault = self.new_container()
        box.mount(vault)
        box.unmount()
        os.chmod(box.cipher, 0o750)
        real_open = os.open

        def refused(path, *args, **kwargs):
            if Path(path).name == "cipher":
                raise OSError(40, "Too many levels of symbolic links")
            return real_open(path, *args, **kwargs)

        with mock.patch.object(storage.os, "open", refused):
            box.mount(vault)
        self.assertTrue(box.mounted())
        self.assertEqual(mode(box.cipher), 0o750)  # not repaired, and said so in the log
        box.unmount()

    def test_securing_a_locked_folder_never_reaches_a_volume_mounted_meanwhile(self):
        box, vault = self.new_container()
        box.mount(vault)
        with mock.patch.object(storage.Container, "mounted", return_value=False):  # mounted right after the check
            box.secure_if_locked()
        self.assertEqual(mode(box.cipher), 0o700)
        (box.mountpoint / "prefs.js").write_text("inside")
        box.unmount()
        self.assertEqual(mode(box.mountpoint), 0o500)

    def call_while_mounting(self, box: storage.Container, call) -> list[int]:
        """Runs `call` in the middle of box's next mount, after its fchmod to 0700 and before fusermount mounts there:
        another launcher call on the profile at that moment. Returns the folder's mode as fusermount then finds it."""
        real = storage.Container._gocryptfs
        seen = []

        def gocryptfs(container, args, password, *rest, **kwargs):
            # The mount, not -init: by box's folder, also through a Container of its own (profiles.unlock makes one).
            if container.mountpoint == box.mountpoint and args[-1:] == [str(box.mountpoint)]:
                call()
                seen.append(mode(box.mountpoint))
            return real(container, args, password, *rest, **kwargs)

        patcher = mock.patch.object(storage.Container, "_gocryptfs", gocryptfs)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen

    def test_a_launcher_call_while_an_unlock_mounts_leaves_the_folder_to_it(self):
        # `status`, the chooser or another unlock reach secure_if_locked() (profiles.container) while this unlock has
        # made the bare folder writable for fusermount: nothing is mounted yet, but the folder is the unlock's (#800).
        box, vault = self.new_container()
        seen = self.call_while_mounting(box, lambda: storage.Container(box.mountpoint).secure_if_locked())
        box.mount(vault)
        self.assertEqual(seen, [0o700])
        self.assertTrue(box.mounted())
        (box.mountpoint / "prefs.js").write_text("inside")
        box.unmount()
        self.assertEqual(mode(box.mountpoint), 0o500)

    def test_the_end_of_a_lock_while_an_unlock_mounts_leaves_the_folder_to_it(self):
        # A lock that ends (its unmount is done; it makes the bare folder read-only) just as an unlock starts (#800).
        box, vault = self.new_container()
        seen = self.call_while_mounting(box, lambda: storage.Container(box.mountpoint).unmount())
        box.mount(vault)
        self.assertEqual(seen, [0o700])
        self.assertTrue(box.mounted())
        box.unmount()
        self.assertEqual(mode(box.mountpoint), 0o500)

    def test_a_status_and_a_lock_request_while_an_unlock_mounts_leave_the_folder_to_it(self):
        # Between mount()'s fchmod to 0700 and its fchmod back to 0500: a `status` (profiles.container, so
        # secure_if_locked()) and a lock request (profiles.lock, which finds nothing mounted yet) on the same profile.
        # Neither makes the folder 0500 under fusermount, and the unlock still mounts (#792). A folder left writable
        # afterwards, nothing mounted, is still made 0500 by the next request (V6).
        prof, _code = self.encrypted_profile()
        box = profiles.container(prof)
        answers = []

        def calls() -> None:
            storage.Container(box.mountpoint).secure_if_locked()
            answers.append(profiles.status(prof)["locked"])
            profiles.lock(prof)

        seen = self.call_while_mounting(box, calls)
        vault = profiles.unlock(prof, password=PASSWORD)
        self.addCleanup(vault.lock)
        self.assertEqual(seen, [0o700])
        self.assertEqual(answers, [True])
        self.assertTrue(box.mounted())
        (prof.path / "prefs.js").write_text("inside")
        profiles.lock(prof)
        self.assertEqual(mode(prof.path), 0o500)
        os.chmod(prof.path, 0o700)  # left writable, as by a crash between mount()'s fchmod and fusermount
        self.assertTrue(profiles.status(prof)["locked"])
        self.assertEqual(mode(prof.path), 0o500)

    def test_an_unlock_that_fails_after_a_request_left_it_the_folder_leaves_the_folder_read_only(self):
        # The request in the window leaves the folder writable to the unlock; an unlock whose fusermount then fails
        # (here, raised at that moment) makes it 0500 again before it lets the state lock go: nothing is left
        # writable for an engine started on the folder (V6, #792).
        prof, _code = self.encrypted_profile()
        box = profiles.container(prof)

        def calls() -> None:
            profiles.lock(prof)
            self.assertEqual(mode(prof.path), 0o700)  # left to the unlock
            raise storage.StorageError("storage-failed", "fusermount refused the mount")

        self.call_while_mounting(box, calls)
        with self.assertRaises(storage.StorageError) as ctx:
            profiles.unlock(prof, password=PASSWORD)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertFalse(box.mounted())
        self.assertEqual(mode(prof.path), 0o500)

    def test_the_end_of_a_lock_request_while_an_unlock_mounts_leaves_the_folder_to_it(self):
        # `nulavio vault lock` unmounts the open profile, and an unlock of it makes the bare folder writable for
        # fusermount before the lock's last step, the end of its unmount, makes the folder 0500: that step finds the
        # state lock held by the unlock and leaves the folder to it, and the unlock mounts (#792).
        prof, _code = self.encrypted_profile()
        box = profiles.container(prof)
        profiles.unlock(prof, password=PASSWORD).lock()
        self.assertTrue(box.mounted())
        unmounted, mounting = threading.Event(), threading.Event()
        real = storage.Container._lock_bare_unless_busy
        locker, failed = [], []

        def lock_bare_unless_busy(container, *args, **kwargs):
            if threading.get_ident() in locker and not unmounted.is_set():  # the end of the lock request's unmount
                unmounted.set()
                mounting.wait(20)
            return real(container, *args, **kwargs)

        def lock_request() -> None:
            locker.append(threading.get_ident())
            try:
                profiles.lock(prof)
            except BaseException as exc:  # reported by the assertion below
                failed.append(f"{getattr(exc, 'code', type(exc).__name__)}: {exc}")

        def in_the_window() -> None:
            mounting.set()
            request.join(30)  # the lock request ends here, with this unlock's state lock held

        patcher = mock.patch.object(storage.Container, "_lock_bare_unless_busy", lock_bare_unless_busy)
        patcher.start()
        self.addCleanup(patcher.stop)
        seen = self.call_while_mounting(box, in_the_window)
        request = threading.Thread(target=lock_request, daemon=True)
        request.start()
        self.assertTrue(unmounted.wait(30))
        self.assertFalse(box.mounted())
        vault = profiles.unlock(prof, password=PASSWORD)
        self.addCleanup(vault.lock)
        self.assertFalse(request.is_alive())
        self.assertEqual(failed, [])
        self.assertEqual(seen, [0o700])
        self.assertTrue(box.mounted())
        (prof.path / "prefs.js").write_text("inside")
        profiles.lock(prof)
        self.assertEqual(mode(prof.path), 0o500)

    def test_a_lock_under_the_state_lock_still_makes_the_folder_read_only(self):
        # The lock after an engine exits holds the state lock itself (profiles._unmount_unless_taken), and so does an
        # unlock that takes away a volume its check refused: their own lock never keeps the folder writable.
        box, vault = self.new_container()
        box.mount(vault)
        with box._state_lock(wait=0):
            box.unmount()
        self.assertEqual(mode(box.mountpoint), 0o500)
        os.chmod(box.mountpoint, 0o700)  # left writable, as by a crash between fchmod and fusermount
        with box._state_lock(wait=0):
            box.unmount()
        self.assertEqual(mode(box.mountpoint), 0o500)
        os.chmod(box.mountpoint, 0o700)
        storage.Container(box.mountpoint).secure_if_locked()  # nothing holds the lock: made read-only, as before
        self.assertEqual(mode(box.mountpoint), 0o500)

    def test_a_change_that_holds_the_lock_leaves_the_folder_read_only_when_it_ends(self):
        # A launcher call or the end of a lock that finds the state lock held by a change to the unlock methods (not
        # an unlock) leaves the folder alone; the change makes it read-only before it lets the lock go. Here the
        # folder is writable, as a version before U-T23's handle left it underneath its volume (#926 review).
        box, vault = self.new_container()
        box.mount(vault)
        box.unmount()
        os.chmod(box.mountpoint, 0o700)
        with box.recording(vault) as record:
            storage.Container(box.mountpoint).secure_if_locked()
            storage.Container(box.mountpoint).unmount()
            self.assertEqual(mode(box.mountpoint), 0o700)  # left to the change, which holds the lock
            record()
        self.assertEqual(mode(box.mountpoint), 0o500)

    def test_a_lock_just_after_a_holder_looked_still_makes_the_folder_read_only(self):
        # A change to the unlock methods ends: it looks at the folder while the volume is still mounted (nothing to
        # repair), and `nulavio vault lock` unmounts before the change lets the lock go. The lock waits for it rather
        # than leave a folder writable underneath, as a version before U-T23's handle mounted it (#926 review, 2).
        box, vault = self.new_container()
        bare = os.open(box.mountpoint, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            box.mount(vault)
            os.chmod(f"/proc/self/fd/{bare}", 0o700)  # the bare folder underneath the volume, writable
        finally:
            os.close(bare)
        holder = storage.Container(box.mountpoint)
        holder._lock_bare_if_locked = lambda: None  # its look came while the volume was still mounted
        held, done = threading.Event(), threading.Event()

        def change() -> None:
            with holder._state_lock(wait=0):
                held.set()
                deadline = time.monotonic() + 20
                while box.mounted() and time.monotonic() < deadline:
                    time.sleep(0.02)
                time.sleep(0.3)  # the unmount below is done and has found the lock held
            done.set()

        thread = threading.Thread(target=change, daemon=True)
        thread.start()
        self.assertTrue(held.wait(10))
        storage.Container(box.mountpoint).unmount()
        thread.join(30)
        self.assertTrue(done.is_set())
        self.assertFalse(box.mounted())
        self.assertEqual(mode(box.mountpoint), 0o500)

    def test_the_repair_when_the_lock_goes_never_takes_the_holders_place(self):
        # The look at the mount table when the lock goes is a repair: what it raises does not replace what the holder
        # did, nor stop the AI Bridge closing its other engines (ProfileTarget.stop, #926 review, round 2).
        box, _vault = self.new_container()
        with mock.patch.object(storage, "mounted_paths", side_effect=UnicodeDecodeError("utf-8", b"\xe9", 0, 1, "bad")):
            with box._state_lock(wait=0):
                pass
            with self.assertRaises(KeyError), box._state_lock(wait=0):
                raise KeyError("the holder's own error")

    def test_a_mount_point_name_in_another_encoding_neither_raises_nor_hides_the_profile(self):
        # Another disk mounted under a name that is not UTF-8, or with a non-breaking space: the mount table is read
        # as paths are, and split on the spaces the kernel escapes only (#926 review, round 2).
        odd = Path(os.fsdecode(os.fsencode(str(self.tmp)) + b"/caf\xe9"))
        odd.mkdir()
        spaced = self.tmp / "a\xa0b c"
        spaced.mkdir()
        table = (
            b"36 35 98:0 / /mnt/disk\xe9 rw,noatime - ext4 /dev/sdb1 rw\n"
            + b"37 35 98:0 / " + mount_field(odd) + b" rw - fuse.gocryptfs /x\xff rw\n"
            + b"38 35 98:0 / " + mount_field(spaced) + b" rw - fuse.gocryptfs /y rw\n"
        )  # fmt: skip
        real = Path.read_bytes

        def read_bytes(path):
            return table if str(path) == "/proc/self/mountinfo" else real(path)

        with mock.patch.object(Path, "read_bytes", read_bytes):
            paths = storage.mounted_paths()
            self.assertIn(os.fsdecode(b"/mnt/disk\xe9"), paths)
            self.assertTrue(storage.Container(odd).mounted())
            self.assertTrue(storage.Container(spaced).mounted())
            self.assertFalse(storage.Container(self.tmp / "work").mounted())

    def test_an_escaped_byte_inside_a_multibyte_character_is_unescaped_before_decoding(self):
        # In a filesystem encoding whose second byte of a character may be a backslash (GBK, Big5, Shift-JIS: 83 5c),
        # the kernel escapes that byte as \134. Decoding the row first took the escape's backslash into the character
        # and left "134" in the name: a mounted profile and its volume's FUSE source were missed. The fields are
        # unescaped as bytes, then decoded (#951 review, round 2). The paths are synthetic, under a fixed ASCII
        # prefix, and resolve to themselves: the host's TMPDIR (an emoji, a space) and its filesystem encoding stay
        # out of the GBK rows (#951 review, round 3).
        def fsdecode(value):
            return value.decode("gbk", "surrogateescape") if isinstance(value, bytes) else value

        def escaped(path):
            return str(path).encode("gbk", "surrogateescape").replace(b"\\", b"\\134")

        prefix = "/nulavio-synthetic"
        box = storage.Container(Path(prefix + fsdecode(b"/\x83\\")))
        moved = storage.Container(Path(prefix + fsdecode(b"/\x83\\x")))
        table = (
            b"36 35 98:0 / " + escaped(box.mountpoint) + b" rw - fuse.gocryptfs " + escaped(box.cipher) + b" rw\n"
            + b"37 35 98:0 / /elsewhere rw - fuse.gocryptfs " + escaped(moved.cipher) + b" rw\n"
        )  # fmt: skip
        real_bytes, real_iterdir, real_resolve = Path.read_bytes, Path.iterdir, Path.resolve

        def read_bytes(path):
            return table if str(path) == "/proc/self/mountinfo" else real_bytes(path)

        def iterdir(path):
            return iter([]) if str(path) == "/proc" else real_iterdir(path)

        def resolve(path, strict=False):
            return path if str(path).startswith(prefix + "/") else real_resolve(path, strict)

        with (
            mock.patch.object(Path, "read_bytes", read_bytes),
            mock.patch.object(Path, "iterdir", iterdir),
            mock.patch.object(Path, "resolve", resolve),
            mock.patch("os.fsdecode", fsdecode),
        ):
            self.assertIn(str(box.mountpoint), storage.mounted_paths())
            self.assertTrue(box.mounted())
            self.assertTrue(storage._volume_in_use(moved))  # its volume served at another mount point
            self.assertFalse(storage._volume_in_use(storage.Container(Path(prefix) / "other")))

    def test_a_detached_volume_under_a_name_in_another_encoding_is_still_in_use(self):
        # A profile chosen by --path under a name that is not UTF-8, its volume detached with a file open (gone from
        # the mount table, still served by gocryptfs), and another disk with such a name: a new key still waits for
        # it. Before the mount table was read as paths are, that other disk stopped the new key with an error; the
        # gocryptfs command line must be read the same way, or nothing would stop it now (#926 review, round 3).
        box = storage.Container(Path(os.fsdecode(os.fsencode(str(self.tmp)) + b"/caf\xe9")))
        table = b"36 35 98:0 / /mnt/disk\xe9 rw,noatime - ext4 /dev/sdb1 rw\n"
        served = b"\0".join([b"/usr/bin/gocryptfs", b"-fg", os.fsencode(str(box.cipher)), os.fsencode(str(box.mountpoint))])
        fake = {"/proc/self/mountinfo": table, "/proc/4242/comm": b"gocryptfs\n", "/proc/4242/cmdline": served + b"\0"}
        real_bytes, real_text, real_iterdir = Path.read_bytes, Path.read_text, Path.iterdir

        def read_bytes(path):
            return fake[str(path)] if str(path) in fake else real_bytes(path)

        def read_text(path, *args, **kwargs):  # as the kernel's file reads in UTF-8
            return fake[str(path)].decode() if str(path) in fake else real_text(path, *args, **kwargs)

        def iterdir(path):
            return iter([Path("/proc/4242")]) if str(path) == "/proc" else real_iterdir(path)

        with (
            mock.patch.object(Path, "read_bytes", read_bytes),
            mock.patch.object(Path, "read_text", read_text),
            mock.patch.object(Path, "iterdir", iterdir),
        ):
            self.assertTrue(storage._volume_in_use(box))
            fake["/proc/4242/cmdline"] = served.replace(b"gocryptfs", b"sshfs", 1) + b"\0"
            self.assertFalse(storage._volume_in_use(box))

    def test_volume_in_use_skips_reading_cmdline_of_unrelated_processes(self):
        """#1476: _volume_in_use pre-filters on /proc/<pid>/comm and /proc/<pid>/exe so unrelated processes stuck on a
        hung mount never have their /proc/<pid>/cmdline read, while wrapped/renamed gocryptfs binaries and hung
        gocryptfs candidates still fail safe (in use)."""
        box = storage.Container(self.tmp / "rekey-proc")
        table = b"36 35 98:0 / / rw,noatime - ext4 /dev/sda1 rw\n"
        served = b"\0".join([b"/usr/bin/gocryptfs", b"-fg", os.fsencode(str(box.cipher)), os.fsencode(str(box.mountpoint))])
        real_bytes, real_iterdir, real_readlink = Path.read_bytes, Path.iterdir, os.readlink
        cmdline_reads: list[str] = []

        def read_bytes(path):
            s = str(path)
            if s == "/proc/self/mountinfo":
                return table
            if s == "/proc/1111/comm":
                return b"stuck-app\n"
            if s == "/proc/1111/cmdline":
                cmdline_reads.append(s)
                raise AssertionError("unrelated process cmdline must not be read")
            if s == "/proc/2222/comm":
                return b"gocryptfs\n"
            if s == "/proc/2222/cmdline":
                cmdline_reads.append(s)
                return served + b"\0"
            if s == "/proc/3333/comm":
                return b"gocryptfs-real\n"
            if s == "/proc/3333/cmdline":
                cmdline_reads.append(s)
                return served + b"\0"
            if s == "/proc/4444/comm":
                return b"custom-wrapper\n"
            if s == "/proc/4444/cmdline":
                cmdline_reads.append(s)
                raise AssertionError("wrapper detected via /dev/fuse + cipher fd needs no cmdline read")
            if s == "/proc/5555/comm":
                return b"sshfs\n"
            if s == "/proc/5555/cmdline":
                cmdline_reads.append(s)
                raise AssertionError("unrelated FUSE daemon cmdline must not be read")
            return real_bytes(path)

        def readlink(path):
            s = str(path)
            if s == "/proc/1111/exe":
                return "/usr/bin/stuck-app"
            if s == "/proc/3333/exe":
                return "/usr/libexec/gocryptfs-real"
            if s == "/proc/4444/exe":
                return "/opt/custom-wrapper"
            if s == "/proc/4444/fd/3":
                return "/dev/fuse"
            if s == "/proc/4444/fd/4":
                return str(box.cipher)
            if s == "/proc/5555/exe":
                return "/usr/bin/sshfs"
            if s == "/proc/5555/fd/3":
                return "/dev/fuse"
            if s == "/proc/5555/fd/4":
                return "/home/user/remote"
            return real_readlink(path)

        real_listdir = os.listdir

        def listdir(path):
            s = str(path)
            if s == "/proc/1111/fd":
                return []
            if s in ("/proc/4444/fd", "/proc/5555/fd"):
                return ["3", "4"]
            return real_listdir(path)

        def proc_entries(pids):
            return lambda p: iter([Path(f"/proc/{pid}") for pid in pids]) if str(p) == "/proc" else real_iterdir(p)

        with (
            self.subTest("skips-unrelated-reads-gocryptfs"),
            mock.patch.object(Path, "read_bytes", read_bytes),
            mock.patch.object(os, "readlink", readlink),
            mock.patch.object(os, "listdir", listdir),
            mock.patch.object(Path, "iterdir", proc_entries((1111, 2222))),
        ):
            self.assertTrue(storage._volume_in_use(box))
            self.assertEqual(cmdline_reads, ["/proc/2222/cmdline"])

        real_realpath = os.path.realpath

        def fake_realpath(p, *a, **kw):
            return "/usr/libexec/gocryptfs-real" if str(p) == "/usr/bin/gocryptfs" else real_realpath(p, *a, **kw)

        cmdline_reads.clear()
        with (
            self.subTest("matches-renamed-exe-target-of-which-gocryptfs"),
            mock.patch.object(storage.shutil, "which", return_value="/usr/bin/gocryptfs"),
            mock.patch.object(os.path, "realpath", fake_realpath),
            mock.patch.object(Path, "read_bytes", read_bytes),
            mock.patch.object(os, "readlink", readlink),
            mock.patch.object(os, "listdir", listdir),
            mock.patch.object(Path, "iterdir", proc_entries((1111, 3333))),
        ):
            self.assertTrue(storage._volume_in_use(box))
            self.assertEqual(cmdline_reads, ["/proc/3333/cmdline"])

        cmdline_reads.clear()
        with (
            self.subTest("matches-arbitrary-wrapper-holding-dev-fuse-and-cipher-fd"),
            mock.patch.object(Path, "read_bytes", read_bytes),
            mock.patch.object(os, "readlink", readlink),
            mock.patch.object(os, "listdir", listdir),
            mock.patch.object(Path, "iterdir", proc_entries((1111, 4444))),
        ):
            self.assertTrue(storage._volume_in_use(box))
            self.assertEqual(cmdline_reads, [])

        cmdline_reads.clear()
        with (
            self.subTest("skips-unrelated-fuse-daemon-like-sshfs"),
            mock.patch.object(Path, "read_bytes", read_bytes),
            mock.patch.object(os, "readlink", readlink),
            mock.patch.object(os, "listdir", listdir),
            mock.patch.object(Path, "iterdir", proc_entries((5555,))),
        ):
            self.assertFalse(storage._volume_in_use(box))
            self.assertEqual(cmdline_reads, [])

        with self.subTest("hung-candidate-fails-safe-without-accumulating-threads"):
            entered = threading.Event()
            release = threading.Event()
            calls: list[str] = []

            def blocked_read_bytes(path):
                s = str(path)
                if s == "/proc/2222/cmdline":
                    calls.append(s)
                    entered.set()
                    release.wait(5)
                    return served + b"\0"
                return read_bytes(path)

            try:
                with (
                    mock.patch.object(Path, "read_bytes", blocked_read_bytes),
                    mock.patch.object(os, "readlink", readlink),
                    mock.patch.object(os, "listdir", listdir),
                    mock.patch.object(Path, "iterdir", proc_entries((2222,))),
                    mock.patch.object(storage.profile, "LOOK_SECONDS", 0.05),
                ):
                    self.assertIsNone(storage._read_proc_cmdline_bounded(Path("/proc/2222/cmdline"), timeout=0.05))
                    self.assertTrue(entered.wait(1))
                    # Retries while the first thread is blocked must return None at once without spawning more threads.
                    self.assertTrue(storage._volume_in_use(box))
                    self.assertTrue(storage._volume_in_use(box))
                    self.assertEqual(len(calls), 1)
            finally:
                release.set()
                worker = storage._pending_cmdline_read
                if worker is not None:
                    worker.join(2)

    def test_a_second_unlock_waits_for_the_first_ones_generation_check(self):
        # The second request finds the volume mounted while the first is still checking its generation: it says
        # "unlocked" only after that check, and never of a volume the check then refuses and takes away (U-T21,
        # #783 review, round 2). Here the first one's check refuses; the second then mounts and checks on its own.
        box, vault = self.new_container()
        box.mount(vault)
        box.unmount()
        second = box.load_vault()
        second.unlock_password(PASSWORD)
        self.addCleanup(second.lock)
        checking, release, second_waits = threading.Event(), threading.Event(), threading.Event()
        order, failed = [], []
        real_check, real_lock = storage.Container._check_state, storage.Container._state_lock
        first_thread = []

        def check(box, *args, **kwargs):
            if threading.current_thread() is first_thread[0]:
                checking.set()
                release.wait(20)
                order.append("first refused")
                raise storage.StorageError("rollback", "the first request's check")
            return real_check(box, *args, **kwargs)

        def lock(box, *args, **kwargs):
            if threading.current_thread() is not first_thread[0]:
                second_waits.set()
            return real_lock(box, *args, **kwargs)

        def run(target) -> None:
            try:
                target()
            except storage.StorageError as exc:
                failed.append(exc.code)

        def second_unlock() -> None:
            run(lambda: box.mount(second))
            order.append("second returned")
            second_waits.set()

        with (mock.patch.object(storage.Container, "_check_state", check),
              mock.patch.object(storage.Container, "_state_lock", lock)):  # fmt: skip
            first = threading.Thread(target=run, args=(lambda: box.mount(vault),), daemon=True)
            first_thread.append(first)
            first.start()
            self.assertTrue(checking.wait(20))
            self.assertTrue(box.mounted())  # the first one's volume, not checked yet
            other = threading.Thread(target=second_unlock, daemon=True)
            other.start()
            self.assertTrue(second_waits.wait(20))  # at the state lock, or (before the fix) already returned
            release.set()
            first.join(30)
            other.join(30)
        self.assertEqual(order, ["first refused", "second returned"])
        self.assertEqual(failed, ["rollback"])
        self.assertTrue(box.mounted())  # mounted and checked by the second request itself
        box.unmount()

    def test_securing_a_locked_folder_needs_no_read_permission_on_it(self):
        # A locked profile's folder left writable and not readable (0300, after a restore): still made read-only, as
        # a chmod by path did (#783 review, round 2).
        box, vault = self.new_container()
        box.mount(vault)
        box.unmount()
        os.chmod(box.mountpoint, 0o300)
        box.secure_if_locked()
        self.assertEqual(mode(box.mountpoint), 0o500)

    def test_the_repair_never_follows_a_link_to_the_encrypted_folder(self):
        # P.vault is a link to another folder: the repair does not change a folder there (#783 review, round 2).
        box, vault = self.new_container()
        box.mount(vault)
        box.unmount()
        elsewhere = self.tmp / "elsewhere.vault"
        box.root.rename(elsewhere)
        box.root.symlink_to(elsewhere)
        os.chmod(elsewhere / "cipher", 0o500)
        box._restore_cipher_mode()
        self.assertEqual(mode(elsewhere / "cipher"), 0o500)
        box.root.unlink()
        elsewhere.rename(box.root)
        box._restore_cipher_mode()  # the real folder is still repaired
        self.assertEqual(mode(box.cipher), 0o700)

    def test_the_end_of_a_lock_never_reaches_a_volume_mounted_meanwhile(self):
        box, vault = self.new_container()
        box.mount(vault)
        with mock.patch.object(storage.Container, "mounted", return_value=False):  # mounted again after the unmount
            box.unmount()
        self.assertTrue(box.mounted())
        self.assertEqual(mode(box.cipher), 0o700)
        (box.mountpoint / "prefs.js").write_text("inside")
        box.unmount()
        self.assertEqual(mode(box.mountpoint), 0o500)


class InterruptedMigrationTest(StorageCase):
    # Audit V5: an interrupted migration left the whole profile in the clear next to it,
    # marked as protected, and nothing ever looked at it again.
    def plain_profile(self) -> Path:
        path = self.tmp / "work"
        path.mkdir()
        for index in range(10):
            (path / f"file{index}.txt").write_text(f"{MARKER} {index}")
        return path

    def interrupt(self, path: Path, how: str) -> subprocess.CompletedProcess:
        script = self.tmp / "migrate.py"
        script.write_text(INTERRUPTED_MIGRATION)
        args = [sys.executable, str(script), str(ROOT / "launcher"), str(path), how, PASSWORD]
        return subprocess.run(args, capture_output=True, text=True, timeout=120)

    def helper_status(self, path: Path) -> str:
        """The helper's answer to `status` for `path` (the chooser, the Shell's pages), as it writes it."""
        out = io.StringIO()
        request = io.StringIO(json.dumps({"op": "status", "path": str(path)}))
        with mock.patch.object(sys, "stdin", request), contextlib.redirect_stdout(out):
            vault_cli._api(argparse.Namespace())
        return out.getvalue()

    def staging(self, path: Path) -> Path:
        return path.with_name(path.name + ".plaintext-migrating")

    def protect_with_keyring(self, path: Path, how: str, store: Path, *, slow_store: bool = False) -> subprocess.Popen:
        tool = self.tmp / "secret-tool"
        tool.write_text(FAKE_SECRET_TOOL.format(python=sys.executable))
        tool.chmod(0o700)
        if slow_store:
            # A secret-tool store that makes the item and then does not return: as one stopped after the Secret
            # Service made it and before it answered. Every other command is FAKE_SECRET_TOOL's own.
            slow = self.tmp / "secret-tool-slow-store"
            slow.write_text(
                f"#!{sys.executable} -I\n"
                "import subprocess, sys, time\n"
                f"done = subprocess.run([{str(tool)!r}, *sys.argv[1:]]).returncode\n"
                "if sys.argv[1] == 'store':\n"
                "    time.sleep(60)\n"
                "sys.exit(done)\n"
            )
            slow.chmod(0o700)
            tool = slow
        script = self.tmp / "protect.py"
        script.write_text(_PROTECT_WITH_KEYRING)
        args = [sys.executable, "-I", str(script), str(ROOT / "launcher"), str(path), str(tool), how]
        env = {**os.environ, "NV_FAKE_KEYRING": str(store)}
        child = subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: child.poll() is not None or (child.kill(), child.wait(10)))
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.stderr.close)
        return child

    def fake_keyring(self, store: Path) -> Keyring:
        tool = self.tmp / "secret-tool"
        if not tool.exists():
            tool.write_text(FAKE_SECRET_TOOL.format(python=sys.executable))
            tool.chmod(0o700)
        return Keyring(str(tool))

    def test_a_sigterm_while_another_process_holds_the_migration_lock_takes_back_the_entry(self):
        # #974: the protection turned SIGTERM and SIGHUP into its clean-up only once it held the migration lock. One
        # while it waited for it (or while the recovery code's key was derived) ended the process: the computer-login
        # entry stayed in the keyring, with no key file. The clean-up takes it back now.
        path = self.plain_profile()
        store = self.tmp / "keyring.json"
        lock = os.open(path.with_name(path.name + ".migrating.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)  # another protection of the profile, in this process
        child = self.protect_with_keyring(path, "wait-lock", store)
        self.assertEqual(child.stdout.readline(), "waiting\n", child.stderr.read() if child.poll() is not None else "")
        wait_for(lambda: waits_for_flock(child.pid))
        self.assertEqual(len(json.loads(store.read_text())), 1)  # the entry is made
        os.kill(child.pid, signal.SIGTERM)
        child.wait(30)
        self.assertEqual(json.loads(store.read_text()), [])
        self.assertNotEqual(child.returncode, -signal.SIGTERM)
        self.assertFalse(storage.Container(path).root.exists())
        self.assertFalse(self.staging(path).exists())
        self.assertEqual(len(list(path.iterdir())), 10)

    def test_a_sigterm_while_secret_tool_store_runs_takes_back_the_entry_it_made(self):
        # #974 review: a SIGTERM while `secret-tool store` ran was raised inside subprocess.run(), which killed it,
        # after the Secret Service may have made the item; nothing named it (add_os_keyring() had not returned), and it
        # stayed in the keyring. It is taken back now.
        path = self.plain_profile()
        store = self.tmp / "keyring.json"
        child = self.protect_with_keyring(path, "none", store, slow_store=True)

        def made() -> bool:  # the fake secret-tool writes the file in place: read it once it is whole
            try:
                return len(json.loads(store.read_text())) == 1
            except (OSError, ValueError):
                return False

        wait_for(made)  # the item is made, and secret-tool store still runs
        os.kill(child.pid, signal.SIGTERM)
        child.wait(30)
        self.assertNotEqual(child.returncode, -signal.SIGTERM)
        self.assertIn("_Interrupted: SIGTERM", child.stderr.read())
        self.assertEqual(json.loads(store.read_text()), [])
        self.assertFalse(storage.Container(path).root.exists())
        self.assertEqual(len(list(path.iterdir())), 10)

    def test_the_undo_of_a_killed_protection_takes_back_its_computer_login_entry(self):
        # #974, third case: a protection killed during the copy never ran its clean-up, and the next use of the
        # profile undid it (recover_interrupted), removing the key file and leaving its computer-login entry, which
        # then opened nothing. The entries the removed key file named are taken back after the undo.
        path = self.plain_profile()
        store = self.tmp / "keyring.json"
        child = self.protect_with_keyring(path, "kill-mid-copy", store)
        child.wait(60)
        self.assertEqual(child.returncode, -signal.SIGKILL, child.stderr.read())
        self.assertTrue(storage.Container(path).vault_path.exists())
        self.assertEqual(len(json.loads(store.read_text())), 1)
        prof = profile.Profile(name="work", path=path)
        with (
            mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}),
            mock.patch.object(vault_cli, "keyring", return_value=self.fake_keyring(store)),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertFalse(profiles.is_encrypted(prof))  # undone
        self.assertEqual(json.loads(store.read_text()), [])
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])

    def test_the_undo_of_a_killed_protection_keeps_an_entry_another_saved_key_file_names(self):
        # A copy of another protected profile's key file put in the place of the killed protection's: the entry it
        # names is the other profile's, which still opens with it. Kept; and when a key file beside it cannot be read,
        # every entry stays, said in the log with its envelope.
        path = self.plain_profile()
        store = self.tmp / "keyring.json"
        child = self.protect_with_keyring(path, "kill-mid-copy", store)
        child.wait(60)
        self.assertEqual(child.returncode, -signal.SIGKILL, child.stderr.read())
        own = json.loads(store.read_text())
        with (
            mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}),
            mock.patch.object(vault_cli, "keyring", return_value=self.fake_keyring(store)),
        ):
            other, _ = self.encrypted_profile("other", keyring=self.fake_keyring(store))
            others = [item for item in json.loads(store.read_text()) if item not in own]
            self.assertEqual(len(others), 1)
            box = storage.Container(path)
            for name in ("vault.json", "vault.json.bak"):
                shutil.copy2(storage.Container(other.path).root / name, box.root / name)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertFalse(profiles.is_encrypted(profile.Profile(name="work", path=path)))
            self.assertEqual(json.loads(store.read_text()), own + others)  # the killed one's own entry: its key file
            profiles.unlock(other, keyring=self.fake_keyring(store)).lock()  # was replaced, so nothing names it
            profiles.lock(other)

    def test_the_undo_keeps_every_entry_while_another_key_file_cannot_be_read(self):
        path = self.plain_profile()
        store = self.tmp / "keyring.json"
        child = self.protect_with_keyring(path, "kill-mid-copy", store)
        child.wait(60)
        self.assertEqual(child.returncode, -signal.SIGKILL, child.stderr.read())
        own = json.loads(store.read_text())
        unreadable = self.tmp / "else.vault"
        unreadable.mkdir(mode=0o700)
        os.mkfifo(unreadable / "vault.json", 0o600)  # never blocks the look, never read as naming nothing
        events: list = []
        with (
            mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}),
            mock.patch.object(vault_cli, "keyring", return_value=self.fake_keyring(store)),
            mock.patch.object(log, "event", lambda name, **fields: events.append((name, fields))),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertFalse(profiles.is_encrypted(profile.Profile(name="work", path=path)))
        self.assertEqual(json.loads(store.read_text()), own)
        self.assertIn(("vault.keyring-left", {"code": "in-use-unknown", "envelope": own[0]["attrs"]["nulavio-envelope"]}), events)

    def test_sigterm_is_cleaned_up_at_once(self):
        path = self.plain_profile()
        self.assertNotEqual(self.interrupt(path, "term-mid-copy").returncode, 0)
        self.assertFalse(self.staging(path).exists())
        self.assertFalse(storage.Container(path).root.exists())
        self.assertEqual(len(list(path.iterdir())), 10)

    def test_a_killed_copy_is_undone_the_next_time(self):
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-mid-copy").returncode, -signal.SIGKILL)
        self.assertTrue(self.staging(path).exists())
        prof = profile.Profile(name="work", path=path)
        self.assertFalse(profiles.is_encrypted(prof))  # the profile is back as it was, unprotected
        self.assertFalse(self.staging(path).exists())
        self.assertFalse(storage.Container(path).mounted())
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])

    def test_a_stop_between_the_key_file_and_the_volume_is_undone_the_next_time(self):
        # #411: the key file was saved before the migration began, so a stop here left a key file with no
        # volume: a profile that said it was protected, could not be opened, and had its files in the clear.
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-before-volume").returncode, -signal.SIGKILL)
        box = storage.Container(path)
        self.assertTrue(box.vault_path.exists())  # the state the stop leaves: a key file,
        self.assertFalse(box.cipher.exists())  # no volume,
        self.assertTrue(self.staging(path).exists())  # and the files in staging, which is what makes it recoverable
        prof = profile.Profile(name="work", path=path)
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            self.assertFalse(profiles.is_encrypted(prof))
        self.assertIn("back as it was, not protected", said.getvalue())
        self.assertFalse(box.root.exists())  # the key file is gone with it
        self.assertFalse(self.staging(path).exists())
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])
        self.assertTrue(os.access(path, os.W_OK))
        again = self.interrupt(path, "none")  # and it can be protected again
        self.assertEqual(again.returncode, 0, again.stderr)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(profiles.is_encrypted(prof))

    def test_the_move_into_staging_is_on_disk_before_the_key_file_is_written(self):
        # A power cut must not keep the key file and lose the rename (the state #411 rules out).
        path = self.plain_profile()
        box = storage.Container(path)
        vault = Vault.create(box.vault_path)
        vault.add_password(PASSWORD, FAST)
        order: list[str] = []
        real_fsync_dir, real_save = storage._fsync_dir, Vault.save

        def fsync_dir(target):
            order.append(f"fsync {Path(target).name}")
            return real_fsync_dir(target)

        def save(self, **kwargs):
            order.append("save" if self.path == box.vault_path else "other save")
            return real_save(self, **kwargs)

        with mock.patch.object(storage, "_fsync_dir", fsync_dir), mock.patch.object(Vault, "save", save):
            storage.encrypt_existing(path, vault)
        self.assertIn("save", order)
        self.assertEqual(
            order[: order.index("save")],
            [f"fsync {box.root.name}", f"fsync {path.name}", f"fsync {path.parent.name}", f"fsync {path.parent.name}"],
        )
        vault.lock()

    def test_two_runs_at_once_protect_the_profile_once(self):
        # Both runs pass every check made before the lock. The one that waits for the lock must then
        # find the other's key file and stop: it used to write its own key file over it and, when making
        # the volume failed, remove the folder with the only copy of the profile's files.
        path = self.plain_profile()
        script = self.tmp / "migrate.py"
        script.write_text(INTERRUPTED_MIGRATION)
        go = self.tmp / "go"
        args = [sys.executable, str(script), str(ROOT / "launcher"), str(path), "none", PASSWORD, str(go)]
        runs = [subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
        try:
            wait_for(lambda: len(list(self.tmp.glob("go.*"))) == 2)  # both have their new vault in hand
            go.write_text("")
            errors = [run.communicate(timeout=120)[1] for run in runs]
        finally:
            for run in runs:
                if run.poll() is None:
                    run.kill()
        codes = [run.returncode for run in runs]
        self.assertEqual(sorted(code != 0 for code in codes), [False, True], errors)
        self.assertIn("exists", errors[codes.index(next(code for code in codes if code != 0))])
        box = storage.Container(path)
        self.assertTrue(box.exists())
        self.assertFalse(self.staging(path).exists())
        vault = Vault.load(box.vault_path)
        vault.unlock_password(PASSWORD)
        box.mount(vault)  # the key file on disk is the one the volume was made with
        self.assertEqual(
            sorted(p.name for p in path.iterdir() if p.name != storage.STATE_DIR), [f"file{i}.txt" for i in range(10)]
        )
        box.unmount()
        vault.lock()

    def chooser_status(self, path: Path) -> dict:
        """What the engine's chooser asks the Vault helper before it starts a profile with a staged protection (#1023)."""
        with contextlib.redirect_stderr(io.StringIO()):
            return vault_cli.api_request({"op": "status", "path": str(path)})

    def test_the_chooser_s_status_settles_a_protection_stopped_before_its_key_file(self):
        """#1023, window 1: the files moved to staging, no P and no key file, so the chooser read the profile as plain and
        started the engine on P. Its `status` call puts the profile back first, and the profile then reads as plain."""
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-after-rename").returncode, -signal.SIGKILL)
        box = storage.Container(path)
        self.assertTrue(self.staging(path).exists())
        self.assertFalse(path.exists())
        self.assertFalse(box.vault_path.exists())
        self.assertEqual(self.chooser_status(path), {"profile": "work", "encrypted": False})
        self.assertFalse(self.staging(path).exists())
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])

    def test_the_chooser_s_status_settles_a_protection_killed_during_its_copy(self):
        """#1023, window 2: a launcher killed during the copy leaves its volume mounted at P with the volume's record
        visible, so the chooser read the profile as unlocked and started the engine on the half-copied volume. Its
        `status` call unmounts it and puts the profile back first."""
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-mid-copy").returncode, -signal.SIGKILL)
        box = storage.Container(path)
        self.assertTrue(self.staging(path).exists())
        self.assertTrue(box.vault_path.exists())
        self.assertEqual(box.mount_kinds(), (True, False))  # the chooser's two reads: mounted, and state.json there
        self.assertTrue((path / storage.STATE_DIR / "state.json").exists())
        self.assertEqual(self.chooser_status(path), {"profile": "work", "encrypted": False})
        self.assertFalse(self.staging(path).exists())
        self.assertEqual(box.mount_kinds(), (False, False))
        self.assertFalse(box.root.exists())
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])

    def test_the_chooser_s_status_leaves_a_protection_that_is_still_running(self):
        """With the protection's lock held by the run that is copying, `status` settles nothing and the staged files stay:
        the chooser then refuses, since it finds them still there (browser/shell/chooser/chooser.mjs). Since #1191 the
        helper's `status` says so itself ("migrating", once it has waited for the lock), where it answered the half-copied
        volume as the profile open."""
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-mid-copy").returncode, -signal.SIGKILL)
        fd = storage._migration_lock(path, wait=False)  # as the copying run holds it
        self.assertIsNotNone(fd)
        try:
            with mock.patch.object(storage, "MIGRATION_WAIT", 0.2):
                with self.assertRaises(storage.MigrationRunning) as ctx:
                    self.chooser_status(path)
                self.assertEqual(json.loads(self.helper_status(path)), {"error": "migrating"})
        finally:
            storage._release(path, fd)
        self.assertEqual(ctx.exception.code, "migrating")
        self.assertEqual(storage.Container(path).mount_kinds(), (True, False))  # the copy's volume, left to that run
        self.assertTrue(self.staging(path).exists())
        self.assertEqual(self.chooser_status(path), {"profile": "work", "encrypted": False})  # settled once it is free
        self.assertFalse(self.staging(path).exists())

    def launcher_profile(self, name: str, how: str) -> Path:
        """A plain launcher profile (`nulavio run --profile <name>` finds it), its protection stopped as `how` says."""
        paths.ensure_private_dir(paths.profiles_root())
        path = paths.profiles_root() / name
        path.mkdir(mode=0o700)
        for index in range(10):
            (path / f"file{index}.txt").write_text(f"{MARKER} {index}")
        self.assertEqual(self.interrupt(path, how).returncode, -signal.SIGKILL)
        self.assertTrue(self.staging(path).is_dir())
        return path

    def test_nulavio_run_starts_no_engine_beside_a_staged_folder_while_another_process_holds_the_migration_lock(self):
        """#1191: while another process held the protection's lock (a protection copying now, another call's undo),
        recover_interrupted() returned None, as for nothing staged, and `nulavio run` went on: it unlocked and started
        the engine on a P whose key file was saved and whose volume was not made yet (kill-before-volume), or started it
        on the half-copied volume at P (kill-mid-copy), which the holder was still copying into or about to undo. It now
        waits for that lock a moment (MIGRATION_WAIT), then refuses ("migrating") and starts nothing; so does the
        helper's `unlock`. A holder that lets the lock go within that wait is waited for, and the profile settled."""
        from nulavio_launcher import cli as launcher_cli

        for how, engine in (("kill-before-volume", "_run_encrypted"), ("kill-mid-copy", "_run")):
            with self.subTest(how):
                name = how.replace("kill-", "")
                path = self.launcher_profile(name, how)
                box = storage.Container(path)
                mounted = box.mount_kinds()
                fd = storage._migration_lock(path, wait=False)  # as the copying run, or another call's undo, holds it
                self.assertIsNotNone(fd)
                stderr = io.StringIO()
                try:
                    with (
                        mock.patch.dict(os.environ, self.fake_engine()),
                        mock.patch.object(storage, "MIGRATION_WAIT", 0.3),
                        mock.patch.object(launcher_cli, "_run", return_value=0) as run,
                        mock.patch.object(launcher_cli, "_run_encrypted", return_value=0) as run_encrypted,
                        contextlib.redirect_stderr(stderr),
                    ):
                        started = time.monotonic()
                        code = launcher_cli.main(["run", "--profile", name])
                        waited = time.monotonic() - started
                        try:
                            vault_cli.api_request({"op": "unlock", "path": str(path), "method": "password", "secret": PASSWORD})
                            unlocked = "unlocked"
                        except VaultError as exc:
                            unlocked = exc.code
                finally:
                    storage._release(path, fd)
                self.assertEqual((code, run.call_count, run_encrypted.call_count), (1, 0, 0), (engine, stderr.getvalue()))
                self.assertEqual(unlocked, "migrating")  # the helper's `unlock`, which the unlock page opens after
                self.assertGreaterEqual(waited, 0.3)  # it waited for the holder before it refused
                self.assertIn(vault_cli.MESSAGES["migrating"], stderr.getvalue())
                self.assertEqual(sorted(p.name for p in self.staging(path).iterdir()), [f"file{i}.txt" for i in range(10)])
                self.assertTrue(box.vault_path.exists())
                self.assertEqual(box.mount_kinds(), mounted)  # nothing mounted or unmounted
        # A holder that lets the lock go within the wait: settled (undone), then started as the plain profile it is.
        path = paths.profiles_root() / "before-volume"
        fd = storage._migration_lock(path, wait=False)
        letting_go = threading.Timer(0.3, storage._release, (path, fd))
        letting_go.start()
        self.addCleanup(letting_go.cancel)
        with (
            mock.patch.dict(os.environ, self.fake_engine()),
            mock.patch.object(storage, "MIGRATION_WAIT", 30.0),
            mock.patch.object(launcher_cli, "_run", return_value=0) as run,
            mock.patch.object(launcher_cli, "_run_encrypted", return_value=0) as run_encrypted,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(launcher_cli.main(["run", "--profile", "before-volume"]), 0)
        letting_go.join(10)
        self.assertEqual((run.call_count, run_encrypted.call_count), (1, 0))
        self.assertFalse(os.path.lexists(self.staging(path)))
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])

    def test_files_written_into_the_profiles_folder_after_the_undo_looked_at_it_are_kept(self):
        """#1190: the undo looked at P once (_left_by_protection: absent, or the empty mount point once the copy's
        volume is unmounted), then deleted what is in P.vault (the key file and the protection's records) before its
        rename of the staged folder to P, which failed on a P that a process of the user's (a backup restore, a sync
        tool) wrote into after that look (ENOTEMPTY). P is now removed first, with a call that removes only an empty
        folder: such a P is refused ("staging-refused"), and what was written there, P.vault and the staged files are
        kept. Written here as the look returns, for P absent (kill-before-volume) and for the volume at P
        (kill-mid-copy)."""
        real = storage._left_by_protection
        for how in ("kill-before-volume", "kill-mid-copy"):
            with self.subTest(how):
                path = self.tmp / how.replace("kill-", "")
                path.mkdir()
                for index in range(10):
                    (path / f"file{index}.txt").write_text(f"{MARKER} {index}")
                self.assertEqual(self.interrupt(path, how).returncode, -signal.SIGKILL)
                box = storage.Container(path)
                written = path / "restored.txt"

                def look_then_write(folder: Path, staging: Path, path=path, written=written) -> None:
                    real(folder, staging)
                    if folder == path and not written.exists():
                        path.mkdir(mode=0o700, exist_ok=True)  # an absent P made again by the restore
                        os.chmod(path, 0o700)  # the mount point the unmount left is 0500: the restore makes it writable
                        written.write_text("written by a restore")

                with (
                    mock.patch.object(storage, "_left_by_protection", look_then_write),
                    self.assertRaises(storage.UnsafeStaging) as ctx,
                ):
                    storage.recover_interrupted(path)
                self.assertEqual((ctx.exception.code, ctx.exception.entry), ("staging-refused", self.staging(path)))
                self.assertEqual(written.read_text(), "written by a restore")
                self.assertEqual(sorted(p.name for p in path.iterdir()), ["restored.txt"])
                self.assertTrue(box.vault_path.exists())  # P.vault not deleted: its key file and records are there
                self.assertIsNotNone(storage._migration_id(box.root))
                self.assertEqual(sorted(p.name for p in self.staging(path).iterdir()), [f"file{i}.txt" for i in range(10)])
                self.assertEqual(box.mount_kinds(), (False, False))
                if how == "kill-mid-copy":
                    self.assertTrue((box.cipher / "gocryptfs.conf").exists())

    def engine_on(self, path: Path, pid: int | None = None) -> Path:
        """The engine's lock in P, "<ip>:+<pid>", as an engine on the profile makes it. By default it names this test's
        own process, which started before the lock was made, so it is taken for a live engine (Profile.running_pid)."""
        lock = path / "lock"
        lock.symlink_to(f"127.0.1.1:+{pid or os.getpid()}")
        return lock

    def assert_left(self, path: Path, written: Path, *, mounted: bool) -> None:
        """Nothing undone: the staged files, what the session wrote in P, P.vault, and the volume when there was one."""
        box = storage.Container(path)
        self.assertEqual(sorted(p.name for p in self.staging(path).iterdir()), [f"file{i}.txt" for i in range(10)])
        self.assertEqual(written.read_text(), "written by the session")
        self.assertEqual(box.mount_kinds(), (mounted, False))
        self.assertEqual(box.vault_path.exists(), mounted)

    def test_a_protection_stopped_before_its_key_file_is_not_undone_under_an_engine(self):
        """#1033, window 1: an engine started on P (the Shell's profile menus read it as plain) has it open. The undo
        would delete P under it; it refuses, under the migration lock, and leaves everything as it is. Once the
        engine is gone, P holds what the session wrote, which no protection leaves at P: refused too (#1131), and both
        are kept for the person. The undo deleted that session's files before. With what is at P moved away and kept,
        the next use undoes it."""
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-after-rename").returncode, -signal.SIGKILL)
        path.mkdir()  # the engine's new, empty profile
        written = path / "session.txt"
        written.write_text("written by the session")
        lock = self.engine_on(path)
        prof = profile.Profile(name="work", path=path)
        for attempt in (lambda: profiles.is_encrypted(prof), lambda: self.chooser_status(path)):
            with self.assertRaises(storage.StorageError) as ctx:
                attempt()
            self.assertEqual(ctx.exception.code, "in-use")
            self.assertIn("Close the profile's windows", str(ctx.exception))
            self.assert_left(path, written, mounted=False)
        self.assertFalse(path.with_name(path.name + ".migrating.lock").exists())  # the migration lock is let go
        said = self.nulavio("vault", "status", "--path", str(path))  # what a command says
        self.assertEqual(said.returncode, 1, said.stderr)
        self.assertIn(vault_cli.MESSAGES["in-use"], said.stderr)
        self.assert_left(path, written, mounted=False)
        lock.unlink()  # the engine is gone
        for attempt in (lambda: profiles.is_encrypted(prof), lambda: self.chooser_status(path)):
            with self.assertRaises(storage.UnsafeStaging) as ctx:
                attempt()
            self.assertEqual((ctx.exception.code, ctx.exception.entry), ("staging-refused", self.staging(path)))
            self.assert_left(path, written, mounted=False)
        kept = self.tmp / "session-kept"
        os.rename(path, kept)
        self.assertEqual(storage.recover_interrupted(path), "undone")
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])
        self.assertFalse(os.path.lexists(self.staging(path)))
        self.assertEqual((kept / "session.txt").read_text(), "written by the session")

    def test_a_refused_session_moved_away_lets_the_next_use_give_the_profile_its_files_back(self):
        """#1131 review: a genuine stop (P absent, or an empty P from inside init()/mount(): emptied here), then a
        session an engine wrote into P, is refused once that engine is gone. Once what is at P is moved away and kept
        (the folder, or only what it holds), the next use undoes the protection: P.vault, whose copy never completed,
        is deleted, and the profile's own files are P again. The words do not name this step (round 1: beside an older
        copy or a protected profile it is not safe, vault-and-unlock.md); the refusal keeps it possible. The key file
        written before the stop (kill-before-volume) is not left behind, where it would read the plain profile as
        protected."""
        for how in ("kill-after-rename", "kill-before-volume"):
            for move in ("the folder", "what it holds"):
                with self.subTest(how, move=move):
                    path = self.plain_profile()
                    self.assertEqual(self.interrupt(path, how).returncode, -signal.SIGKILL)
                    path.mkdir(exist_ok=True)
                    (path / "session.txt").write_text("written by the session")
                    with self.assertRaises(storage.UnsafeStaging):
                        storage.recover_interrupted(path)
                    kept = self.tmp / f"kept-{how}-{len(move)}"
                    if move == "the folder":
                        os.rename(path, kept)
                    else:
                        kept.mkdir()
                        os.rename(path / "session.txt", kept / "session.txt")
                    self.assertEqual(storage.recover_interrupted(path), "undone")
                    self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])
                    self.assertFalse(os.path.lexists(self.staging(path)))
                    self.assertFalse(storage.Container(path).root.exists())
                    self.assertEqual((kept / "session.txt").read_text(), "written by the session")
                    shutil.rmtree(path)

    def test_a_protection_killed_during_its_copy_is_not_undone_under_an_engine(self):
        """#1033, window 2: an engine started on the half-copied volume at P (read as unlocked) has it open. The undo
        would unmount it (a lazy detach when busy) and delete P.vault and P; it refuses instead. A lock request or the
        watcher (`closing`) goes on without settling anything, so the open profile can still be closed."""
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-mid-copy").returncode, -signal.SIGKILL)
        written = path / "session.txt"  # in the volume
        written.write_text("written by the session")
        lock = self.engine_on(path)
        prof = profile.Profile(name="work", path=path)
        with self.assertRaises(storage.StorageError) as ctx:
            profiles.is_encrypted(prof)
        self.assertEqual(ctx.exception.code, "in-use")
        self.assert_left(path, written, mounted=True)
        log_lines = []
        with mock.patch.object(log, "event", lambda name, **fields: log_lines.append((name, fields))):
            box = profiles.container(prof, closing=True)
        self.assertTrue(box.mounted())
        self.assertIn(("vault.migration-not-settled", {"profile": "work", "code": "in-use"}), log_lines)
        self.assert_left(path, written, mounted=True)
        lock.unlink()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(profiles.is_encrypted(prof))
        self.assertFalse(self.staging(path).exists())
        self.assertEqual(storage.Container(path).mount_kinds(), (False, False))
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])

    def test_a_protection_killed_during_its_copy_is_not_undone_under_an_engine_with_no_link_yet(self):
        """#1168: an engine takes its .parentlock lock before it makes its lock link (nsProfileLock::Lock), so one
        started outside the launcher on the half-copied volume at P has it with no link for a moment. running_pid()
        read the missing link as no engine, and the undo unmounted the volume under it and deleted P.vault and P. The
        undo reads the held lock as an engine now: "in-use", and everything is left as it is. Once that engine is gone
        (its lock free, still no link), the undo runs as before."""
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-mid-copy").returncode, -signal.SIGKILL)
        written = path / "session.txt"  # in the volume
        written.write_text("written by the session")
        _pid, engine_ends = hold_parentlock(self, path)  # the engine holds its .parentlock, and has made no link yet
        self.assertFalse(os.path.lexists(path / "lock"))
        with self.assertRaises(storage.EngineOnProfile) as ctx:
            storage.recover_interrupted(path)
        self.assertEqual(ctx.exception.code, "in-use")
        self.assert_left(path, written, mounted=True)
        self.assertFalse(path.with_name(path.name + ".migrating.lock").exists())  # the migration lock is let go
        engine_ends()
        self.assertEqual(storage.recover_interrupted(path), "undone")
        self.assertEqual(storage.Container(path).mount_kinds(), (False, False))
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])

    def test_an_engine_lock_that_cannot_be_read_is_not_taken_for_none(self):
        """#1043 review: an I/O error reading P/lock (a damaged volume, say) made Profile.running_pid() answer as for no
        lock, and the undo ran under whatever engine had P open. A lock that is there and cannot be read now refuses
        ("storage-failed"), and leaves everything as it is; a lock request or the watcher still goes on."""
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-after-rename").returncode, -signal.SIGKILL)
        path.mkdir()
        written = path / "session.txt"
        written.write_text("written by the session")
        lock = self.engine_on(path)
        real = os.readlink

        def readlink(target, *args, **kwargs):
            if names_lock(target, kwargs, lock):
                raise OSError(errno.EIO, os.strerror(errno.EIO), str(target))
            return real(target, *args, **kwargs)

        prof = profile.Profile(name="work", path=path)
        with mock.patch.object(os, "readlink", readlink):
            for attempt in (lambda: profiles.is_encrypted(prof), lambda: self.chooser_status(path)):
                with self.assertRaises(storage.StorageError) as ctx:
                    attempt()
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertIn("lock could not be read", str(ctx.exception))
                self.assert_left(path, written, mounted=False)
            log_lines = []
            with mock.patch.object(log, "event", lambda name, **fields: log_lines.append((name, fields))):
                profiles.container(prof, closing=True)
            self.assertIn(("vault.migration-not-settled", {"profile": "work", "code": "storage-failed"}), log_lines)
            self.assert_left(path, written, mounted=False)
            self.assertIsNone(prof.running_pid())  # unchanged without `strict`: an unreadable lock is still none there

    def test_a_lock_request_leaves_the_bare_folder_of_an_engine_writable(self):
        """#1054, the last comment: a protection stopped after mount() made the bare folder P writable (0700) for
        fusermount and before the volume was mounted, and an engine started on that P took its lock. A lock request
        goes on past the undo's refusal (`in-use`), and Container.secure_if_locked() made P 0500 under that engine,
        which could then no longer create or replace a file in its profile folder. Now the folder stays as it is while
        its lock names a live engine, and is made read-only once that engine is gone."""
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-mid-copy").returncode, -signal.SIGKILL)
        subprocess.run(["fusermount3", "-u", str(path)], check=True, capture_output=True)
        os.chmod(path, 0o700)  # as mount() leaves it for fusermount, before the volume is there
        written = path / "session.txt"
        written.write_text("written by the session")
        lock = self.engine_on(path)
        _pid, engine_ends = hold_parentlock(self, path)  # and holds its .parentlock, as an engine does
        prof = profile.Profile(name="work", path=path)
        events = []
        with mock.patch.object(log, "event", lambda name, **fields: events.append((name, fields))):
            requests = ((lambda: profiles.container(prof, closing=True), False), (lambda: profiles.lock(prof), True))
            for request, refused in requests:
                # The lock request is refused since #1073 (bare-folder-in-use), not said to have locked the profile.
                with self.assertRaises(profiles.EngineOnBareFolder) if refused else contextlib.nullcontext():
                    request()
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o700)
                self.assertEqual(written.read_text(), "written by the session")
                self.assertEqual(sorted(p.name for p in self.staging(path).iterdir()), [f"file{i}.txt" for i in range(10)])
                self.assertEqual(storage.Container(path).mount_kinds(), (False, False))
        self.assertIn(("vault.bare-folder-in-use", {}), events)
        lock.unlink()
        lock.symlink_to("127.0.1.1:+999999")  # the engine is gone, and its lock stays behind (a crash)
        engine_ends()  # and the kernel let go of its .parentlock
        with mock.patch.object(profiles, "recover_interrupted", return_value=None):  # the folder's mode alone
            box = profiles.container(prof, closing=True)
        self.assertEqual(stat.S_IMODE(os.stat(box.mountpoint).st_mode), 0o500)

    def engine_on_bare_folder(self) -> tuple[Path, Path, int]:
        """#1073: #1054's state. A protection stopped after mount() made the bare folder P writable (0700) for
        fusermount and before the volume was mounted, and an engine started on that P: its `+` lock link names it, and it
        holds P/.parentlock. Returns P, a file the session wrote there in the clear, and the engine's PID."""
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-mid-copy").returncode, -signal.SIGKILL)
        subprocess.run(["fusermount3", "-u", str(path)], check=True, capture_output=True)
        os.chmod(path, 0o700)  # as mount() leaves it for fusermount, before the volume is there
        written = path / "session.txt"
        written.write_text("written by the session")
        pid, _end = hold_parentlock(self, path)  # the engine holds its .parentlock...
        self.engine_on(path, pid)  # ...and its lock link names it, made after it started
        return path, written, pid

    def assert_bare_left(self, path: Path, written: Path, *, mode: int) -> None:
        """Nothing undone in #1073's state: the session's file in P, the staged files, nothing mounted, and P's mode."""
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), mode)
        self.assertEqual(written.read_text(), "written by the session")
        self.assertEqual(sorted(p.name for p in self.staging(path).iterdir()), [f"file{i}.txt" for i in range(10)])
        self.assertEqual(storage.Container(path).mount_kinds(), (False, False))

    def signals_sent(self) -> list:
        """os.kill for the rest of the test, each signal still sent: the (PID, signal) of each one, not the 0 that only
        asks whether a process is there."""
        sent: list = []
        real = os.kill

        def kill(target, sig):
            if sig != 0:
                sent.append((target, sig))
            return real(target, sig)

        patcher = mock.patch.object(os, "kill", kill)
        patcher.start()
        self.addCleanup(patcher.stop)
        return sent

    def test_a_lock_request_on_the_bare_folder_of_a_live_engine_does_not_say_locked(self):
        """#1073: `profiles.lock()` returned at its "not mounted" check, before any look at the engine's lock, so
        `nulavio vault lock` and the helper's `lock` answered as for a locked profile while an engine wrote its profile
        in P in the clear. It reads P/lock as for an open profile now, and refuses with "bare-folder-in-use": the
        command says so in its own words and fails, the helper answers the code, and nothing is signalled, unmounted
        or made read-only under that engine."""
        path, written, pid = self.engine_on_bare_folder()
        prof = profile.Profile(name="work", path=path)
        signalled = self.signals_sent()
        events = []
        with mock.patch.object(log, "event", lambda name, **fields: events.append((name, fields))):
            with self.assertRaises(profiles.EngineOnBareFolder) as caught:
                profiles.lock(prof)
            self.assertEqual((caught.exception.code, caught.exception.pid), ("bare-folder-in-use", pid))
            self.assert_bare_left(path, written, mode=0o700)

            stderr, stdout = io.StringIO(), io.StringIO()
            with (
                mock.patch.object(vault_cli, "no_core_dumps"),  # this test process, not a `nulavio vault` one
                contextlib.redirect_stderr(stderr),
                contextlib.redirect_stdout(stdout),
            ):
                code = vault_cli.cmd(argparse.Namespace(vault_cmd="lock", name=None, path=str(path), force=False))
            self.assertEqual((code, stdout.getvalue()), (1, ""))
            self.assertEqual(stderr.getvalue(), f"nulavio: {vault_cli.MESSAGES['bare-folder-in-use']}\n")
            self.assert_bare_left(path, written, mode=0o700)

            out = io.StringIO()
            request = io.StringIO(json.dumps({"op": "lock", "path": str(path)}))
            with mock.patch.object(sys, "stdin", request), contextlib.redirect_stdout(out):
                vault_cli._api(argparse.Namespace())
            self.assertEqual(json.loads(out.getvalue()), {"error": "bare-folder-in-use"})
            self.assert_bare_left(path, written, mode=0o700)
        self.assertEqual(signalled, [])
        self.assertEqual(prof.running_pid(), pid)  # the engine still runs
        self.assertEqual(events.count(("vault.lock-bare-folder-in-use", {"profile": "work"})), 3)
        self.assertNotIn("vault.lock", [name for name, _fields in events])

    def test_a_forced_lock_stops_the_engine_on_the_bare_folder_and_makes_it_read_only(self):
        """#1073: `nulavio vault lock --force` stops that engine as it stops an open profile's (SIGTERM, only to the
        process the engine's two marks name), then makes the bare folder read-only, as the end of an unmount does,
        and says the profile is locked. What the session wrote stays in P, and the staged files stay."""
        path, written, pid = self.engine_on_bare_folder()
        prof = profile.Profile(name="work", path=path)
        signalled = self.signals_sent()
        events = []
        stderr, stdout = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(log, "event", lambda name, **fields: events.append((name, fields))),
            mock.patch.object(vault_cli, "no_core_dumps"),  # this test process, not a `nulavio vault` one
            contextlib.redirect_stderr(stderr),
            contextlib.redirect_stdout(stdout),
        ):
            code = vault_cli.cmd(argparse.Namespace(vault_cmd="lock", name=None, path=str(path), force=True))
        self.assertEqual((code, stdout.getvalue(), stderr.getvalue()), (0, "Profile 'work' is locked.\n", ""))
        self.assertEqual(signalled, [(pid, signal.SIGTERM)])
        self.assertIsNone(prof.running_pid())
        self.assert_bare_left(path, written, mode=0o500)
        self.assertIn(("vault.lock", {"profile": "work", "forced": True, "bare": True}), events)
        self.assertNotIn("vault.lock-bare-folder-in-use", [name for name, _fields in events])

    def test_a_forced_lock_signals_no_holder_the_engines_lock_link_does_not_name(self):
        """#1073 with #1142 review: on the bare folder too, `--force` signals only the process both of the engine's
        marks name. A holder of P/.parentlock that the `+` link does not name is refused as for an open profile, and
        the folder stays as it is."""
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-mid-copy").returncode, -signal.SIGKILL)
        subprocess.run(["fusermount3", "-u", str(path)], check=True, capture_output=True)
        os.chmod(path, 0o700)
        written = path / "session.txt"
        written.write_text("written by the session")
        self.engine_on(path)  # names this test's process...
        holder, _end = hold_parentlock(self, path)  # ...and another one holds the lock
        prof = profile.Profile(name="work", path=path)
        signalled = self.signals_sent()
        with self.assertRaises(profile.ProfileInUse) as caught:
            profiles.lock(prof, force=True)
        self.assertIn(f"held by pid {holder}", str(caught.exception))
        self.assertEqual(signalled, [])
        self.assert_bare_left(path, written, mode=0o700)

    def test_a_lock_request_on_a_locked_profile_with_no_engine_still_locks(self):
        """#1073: the ordinary cases are as before. A locked profile with no engine lock, or only one a crash left
        (its .parentlock held by nobody), is locked, with or without --force, and nothing is signalled; an open profile
        whose engine runs is refused as open ("in-use" for the helper), not as an engine on the bare folder."""
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        signalled = self.signals_sent()
        events: list = []
        for crash in (False, True):
            if crash:
                os.chmod(prof.path, 0o700)
                (prof.path / "lock").symlink_to(f"127.0.1.1:+{os.getpid()}")  # left by an engine that crashed...
                (prof.path / ".parentlock").touch(0o600)  # ...whose .parentlock nobody holds now
                os.chmod(prof.path, 0o500)
            for force in (False, True):
                with self.subTest(crash=crash, force=force):
                    events.clear()
                    with mock.patch.object(log, "event", lambda name, **fields: events.append((name, fields))):
                        self.assertIsNone(profiles.lock(prof, force=force))
                    self.assertEqual(signalled, [])
                    self.assertEqual(events, [])  # nothing to lock: no event, as before
                    self.assertFalse(box.mounted())
                    self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o500)
        os.chmod(prof.path, 0o700)
        for name in ("lock", ".parentlock"):
            (prof.path / name).unlink()
        os.chmod(prof.path, 0o500)
        profiles.unlock(prof, password=PASSWORD).lock()
        self.engine_on(prof.path)  # an engine on the open volume, this test's own process
        with self.assertRaises(profile.ProfileInUse) as caught:
            profiles.lock(prof)
        self.assertNotIsInstance(caught.exception, storage.StorageError)
        self.assertIn("is open", str(caught.exception))
        out = io.StringIO()
        request = io.StringIO(json.dumps({"op": "lock", "path": str(prof.path)}))
        with mock.patch.object(sys, "stdin", request), contextlib.redirect_stdout(out):
            vault_cli._api(argparse.Namespace())
        self.assertEqual(json.loads(out.getvalue()), {"error": "in-use"})
        self.assertTrue(box.mounted())
        (prof.path / "lock").unlink()
        profiles.lock(prof)
        self.assertFalse(box.mounted())

    def test_a_volume_whose_daemon_died_is_undone_as_before(self):
        """#1043 review, round 3: the protection's volume left mounted at P and its gocryptfs daemon gone, P/lock reads
        ENOTCONN. That was taken for a lock that cannot be read and the undo refused, until the dead mount was removed
        by hand; on main the undo detached it. Nothing in such a mount can be used, so it is undone as on main; an
        ENOTCONN with no volume of the protection's at P still refuses."""
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-mid-copy").returncode, -signal.SIGKILL)
        self.assertEqual(storage.Container(path).mount_kinds(), (True, False))

        def daemons() -> list[int]:  # the gocryptfs serving this test's own folder: the one the killed run started
            found = []
            for entry in Path("/proc").iterdir():
                try:
                    argv = (entry / "cmdline").read_bytes().split(b"\0")
                except OSError:
                    continue
                if entry.name.isdigit() and Path(os.fsdecode(argv[0])).name == "gocryptfs" and os.fsencode(path) in argv:
                    found.append(int(entry.name))
            return found

        found = daemons()
        self.assertEqual(len(found), 1, found)
        # Killed through a handle on that process (a pidfd), checked again once it is held: a PID that another process
        # got after the daemon exited is never signalled (as test_profile_chooser.py does; #1043 review, round 4).
        handle = os.pidfd_open(found[0])
        try:
            self.assertEqual(daemons(), found)
            signal.pidfd_send_signal(handle, signal.SIGKILL)
        finally:
            os.close(handle)

        def disconnected() -> bool:
            try:
                os.readlink(path / "lock")
            except OSError as exc:
                return exc.errno == errno.ENOTCONN
            return False

        wait_for(disconnected)  # the mount stays in the table, and nothing serves it
        self.assertEqual(storage.Container(path).mount_kinds(), (True, False))
        prof = profile.Profile(name="work", path=path)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(profiles.is_encrypted(prof))
        self.assertFalse(self.staging(path).exists())
        self.assertEqual(storage.Container(path).mount_kinds(), (False, False))
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])

        other = self.tmp / "plain"  # ENOTCONN with nothing of the protection's mounted at P: refused as any unreadable lock
        other.mkdir()
        for index in range(10):
            (other / f"file{index}.txt").write_text(f"{MARKER} {index}")
        self.assertEqual(self.interrupt(other, "kill-after-rename").returncode, -signal.SIGKILL)
        other.mkdir()
        written = other / "session.txt"
        written.write_text("written by the session")
        lock = self.engine_on(other)
        real = os.readlink

        def readlink(target, *args, **kwargs):
            if names_lock(target, kwargs, lock):
                raise OSError(errno.ENOTCONN, os.strerror(errno.ENOTCONN), str(target))
            return real(target, *args, **kwargs)

        with mock.patch.object(os, "readlink", readlink), self.assertRaises(storage.StorageError) as ctx:
            profiles.is_encrypted(profile.Profile(name="plain", path=other))
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assert_left(other, written, mounted=False)

    def test_a_lock_whose_pid_another_process_got_does_not_hold_the_undo_back(self):
        """The engine crashed and a later process that is no engine got its PID (Profile.running_pid, audit V7): the
        lock is stale, and the undo goes on. On the protection's volume at P, where an engine's lock is all the undo
        reads (#1131: a plain P that holds a lock, or anything else, is no protection's)."""
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-mid-copy").returncode, -signal.SIGKILL)
        self.assertEqual(storage.Container(path).mount_kinds(), (True, False))
        other = subprocess.Popen(["sleep", "infinity"])  # never a zombie before it is looked at (#1043 review, round 3)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        lock = self.engine_on(path, other.pid)
        made = time.time() - 3600  # the lock was made an hour before that process started
        os.utime(lock, (made, made), follow_symlinks=False)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(profiles.is_encrypted(profile.Profile(name="work", path=path)))
        self.assertFalse(self.staging(path).exists())
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])

    def test_a_stop_before_the_files_are_moved_leaves_no_key_file(self):
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-before-rename").returncode, -signal.SIGKILL)
        box = storage.Container(path)
        self.assertFalse(box.vault_path.exists())
        self.assertFalse(self.staging(path).exists())
        prof = profile.Profile(name="work", path=path)
        self.assertFalse(profiles.is_encrypted(prof))
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])
        # The empty P.vault the stop left beside the plain profile is gone too: the engine's chooser refuses a plain
        # profile with a P.vault beside it ("a container without its key file", #1206 review).
        self.assertFalse(box.root.exists())

    def test_a_key_file_already_there_is_not_replaced(self):
        path = self.plain_profile()
        box = storage.Container(path)
        other = Vault.create(box.vault_path)
        other.add_password(PASSWORD, FAST)
        other.save()
        before = box.vault_path.read_bytes()
        vault = Vault.create(self.tmp / "elsewhere" / "vault.json")
        vault.add_password(PASSWORD, FAST)
        with self.assertRaises(storage.StorageError) as ctx:
            storage.encrypt_existing(path, vault)
        self.assertEqual(ctx.exception.code, "exists")
        self.assertEqual(box.vault_path.read_bytes(), before)
        self.assertEqual(len(list(path.iterdir())), 10)  # nothing was moved

    def test_a_complete_copy_is_finished_the_next_time(self):
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-after-copy").returncode, -signal.SIGKILL)
        self.assertTrue(self.staging(path).exists())
        prof = profile.Profile(name="work", path=path)
        self.assertTrue(profiles.is_encrypted(prof))
        self.assertFalse(self.staging(path).exists())  # the plaintext copy is gone
        self.assertFalse((storage.Container(path).root / storage.MIGRATED).exists())
        self.assertFalse(contains(self.tmp, MARKER.encode()))
        profiles.unlock(prof, password=PASSWORD).lock()
        self.assertEqual(len(list(path.iterdir())), 10 + 1)  # and the state directory
        profiles.lock(prof)

    # -- #1032: only a real folder at the staging path is settled ---------------------------------------------------

    KINDS = ("file", "link to a folder", "link that leads nowhere", "folder of another user's")

    def _beside(self, name: str, kind: str):
        """A plain profile `name` with `kind` at its P.plaintext-migrating. Returns the profile's folder, the entry, how
        to read the entry as it is, what that reads now (to compare after), and the context to call in (another user's
        folder is that user's by lstat inside it). A link's target folder holds a file of its own."""
        path = self.tmp / name
        path.mkdir()
        for index in range(10):
            (path / f"file{index}.txt").write_text(f"{MARKER} {index}")
        staging = self.staging(path)
        context = contextlib.nullcontext()
        if kind == "file":
            staging.write_text("a file a sync tool left")
            read = staging.read_text
        elif kind == "link to a folder":
            elsewhere = self.tmp / f"{name}-elsewhere"
            elsewhere.mkdir(mode=0o700)
            (elsewhere / "theirs.txt").write_text("another folder's file")
            staging.symlink_to(elsewhere)

            def read():
                return os.readlink(staging), sorted((p.name, p.read_text()) for p in elsewhere.iterdir())

        elif kind == "link that leads nowhere":
            staging.symlink_to(self.tmp / f"{name}-gone")

            def read():
                return os.readlink(staging)

        else:
            staging.mkdir(mode=0o700)
            (staging / "theirs.txt").write_text("another user's file")
            real_lstat = os.lstat

            def lstat(target, *args, **kwargs):
                st = real_lstat(target, *args, **kwargs)
                if os.fspath(target) != os.fspath(staging):
                    return st
                fields = list(st)
                fields[stat.ST_UID] = os.getuid() + 1
                return os.stat_result(fields)

            def read():
                return sorted((p.name, p.read_text()) for p in staging.iterdir())

            context = mock.patch.object(os, "lstat", lstat)
        return path, staging, read, read(), context

    def assert_kept(self, path: Path, staging: Path, read, before) -> None:
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])
        self.assertEqual((path / "file3.txt").read_text(), f"{MARKER} 3")
        self.assertTrue(os.path.lexists(staging))
        self.assertEqual(read(), before)

    def test_anything_but_a_folder_of_the_users_at_the_staging_path_is_refused_and_the_profile_kept(self):
        # #1032: the undo took whatever was at P.plaintext-migrating for the profile's files set aside by an interrupted
        # protection: a file or a link a restore or a sync tool left there had P deleted and put in its place by the
        # next `nulavio run`, unlock or `status`. encrypt_existing() only makes a folder of the user's there. Anything
        # else is refused under the migration lock ("staging-refused", #1069), and P and the entry are left as they are. A link
        # that leads nowhere is read with lstat, as the Shell's readers read it: refused too, not taken for nothing.
        calls = {
            "the settling itself": lambda path: storage.recover_interrupted(path),
            "the helper's status (the chooser, the Shell's menus, the unlock page)": lambda path: vault_cli.api_request(
                {"op": "status", "path": str(path)}
            ),
            "nulavio run": lambda path: profiles.is_encrypted(profile.Profile(name=path.name, path=path)),
        }
        number = 0
        for kind in self.KINDS:
            for call_name, call in calls.items():
                number += 1
                with self.subTest(kind, call=call_name):
                    path, staging, read, before, context = self._beside(f"kept-{number}", kind)
                    with context, self.assertRaises(storage.StorageError) as ctx, contextlib.redirect_stderr(io.StringIO()):
                        call(path)
                    # A code of its own since #1069, with the entry that is refused, for the person to move it away.
                    self.assertEqual(ctx.exception.code, "staging-refused")
                    self.assertIsInstance(ctx.exception, storage.UnsafeStaging)
                    self.assertEqual(ctx.exception.entry, staging)
                    self.assert_kept(path, staging, read, before)

    def test_anything_but_a_folder_of_the_users_is_not_finished_either(self):
        # With the marker of a complete copy in P.vault, the staged copy is deleted ("finished"): only a folder of the
        # user's is. Anything else is refused ("staging-refused") and left, and so is the marker. On main, rmtree failed on
        # a file or a link with an error that was not the Vault's own (deleting nothing), and a link that leads nowhere
        # was taken for nothing there.
        for number, kind in enumerate(self.KINDS):
            with self.subTest(kind):
                path, staging, read, before, context = self._beside(f"marked-{number}", kind)
                root = storage.Container(path).root
                root.mkdir(mode=0o700)
                (root / storage.MIGRATED).write_text("")
                with context, self.assertRaises(storage.StorageError) as ctx:
                    storage.recover_interrupted(path)
                self.assertEqual(ctx.exception.code, "staging-refused")
                self.assertTrue((root / storage.MIGRATED).exists())
                self.assert_kept(path, staging, read, before)

    def test_a_lock_request_goes_on_past_anything_but_a_folder_at_the_staging_path(self):
        # As for a refused P.vault or an open engine (profiles.container's `closing`): a lock request and the watcher
        # still go on to close the profile, and nothing at the staging path or at P is changed on the way.
        for number, kind in enumerate(self.KINDS):
            with self.subTest(kind):
                path, staging, read, before, context = self._beside(f"closing-{number}", kind)
                with context:
                    box = profiles.container(profile.Profile(name=path.name, path=path), closing=True)
                self.assertEqual(box.mountpoint, path)
                self.assert_kept(path, staging, read, before)

    def test_a_link_that_leads_nowhere_at_the_staging_path_does_not_start_a_protection(self):
        # encrypt_existing() looks at the staging path with lstat too: a link that leads nowhere there is "exists",
        # before anything is moved or written, as a folder there is (the rename onto it failed with ENOTDIR).
        path, staging, read, before, _context = self._beside("protect", "link that leads nowhere")
        vault = Vault.create(storage.Container(path).vault_path)
        vault.add_password(PASSWORD, FAST)
        with self.assertRaises(storage.StorageError) as ctx:
            storage.encrypt_existing(path, vault)
        self.assertEqual(ctx.exception.code, "exists")
        self.assertFalse(storage.Container(path).root.exists())
        self.assert_kept(path, staging, read, before)
        vault.lock()

    def test_a_staging_path_that_cannot_be_looked_up_is_refused_not_taken_for_nothing(self):
        # #1068 review, round 1: os.path.lexists() reads any failed look-up (EIO, a FUSE mount whose daemon is gone) as
        # nothing there, so `nulavio run` and `status` went on with the profile as plain, past _staged_folder()'s own
        # refusal of it. Only "not found" is nothing there now.
        calls = {
            "the settling itself": lambda path: storage.recover_interrupted(path),
            "the helper's status": lambda path: vault_cli.api_request({"op": "status", "path": str(path)}),
            "nulavio run": lambda path: profiles.is_encrypted(profile.Profile(name=path.name, path=path)),
        }
        for number, (call_name, call) in enumerate(calls.items()):
            with self.subTest(call_name):
                path, staging, read, before, _context = self._beside(f"eio-{number}", "link that leads nowhere")
                with self._failing_lookup(staging), self.assertRaises(storage.StorageError) as ctx:
                    call(path)
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assert_kept(path, staging, read, before)

    @contextlib.contextmanager
    def _failing_lookup(self, entry: Path):
        real_lstat = os.lstat

        def lstat(target, *args, **kwargs):
            if os.fspath(target) == os.fspath(entry):
                raise OSError(errno.EIO, "Input/output error", os.fspath(entry))
            return real_lstat(target, *args, **kwargs)

        with mock.patch.object(os, "lstat", lstat):
            yield

    def test_anything_but_a_folder_at_the_staging_path_is_refused_while_another_run_holds_the_lock(self):
        # #1068 review, round 1: the entry was checked only once the migration lock was taken. While another run held it
        # (`vault status` refusing the same entry, say), `nulavio run` returned "nothing to settle" and read the profile
        # as plain. It is checked before the lock is asked for now too; a protection's own folder still waits for it.
        path, staging, read, before, _context = self._beside("held", "link that leads nowhere")
        held = storage._migration_lock(path, wait=True)
        try:
            with self.assertRaises(storage.UnsafeStaging):
                storage.recover_interrupted(path)
            with self.assertRaises(storage.UnsafeStaging):
                profiles.is_encrypted(profile.Profile(name=path.name, path=path))
            self.assert_kept(path, staging, read, before)
            os.unlink(staging)
            os.mkdir(staging, 0o700)  # a protection's: left to the run that holds the lock, and refused meanwhile (#1191)
            with self.assertRaises(storage.MigrationRunning):
                storage.recover_interrupted(path)
            self.assertTrue(staging.is_dir())
        finally:
            storage._release(path, held)

    def test_a_staging_path_that_cannot_be_looked_up_does_not_start_a_protection(self):
        # #1068 review, round 1: encrypt_existing() read a failed look-up there as nothing there and went on to the rename,
        # which replaces an empty folder there. Refused ("storage-failed") before anything is moved or written.
        path, staging, read, before, _context = self._beside("protect-eio", "link that leads nowhere")
        vault = Vault.create(storage.Container(path).vault_path)
        vault.add_password(PASSWORD, FAST)
        with self._failing_lookup(staging), self.assertRaises(storage.StorageError) as ctx:
            storage.encrypt_existing(path, vault)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertFalse(storage.Container(path).root.exists())
        self.assert_kept(path, staging, read, before)
        vault.lock()

    def test_a_profile_folder_that_is_a_link_or_another_users_is_not_protected_in_place(self):
        # #1068 review, round 1: encrypt_existing() asked path.is_dir(), which follows a link, and then renamed P: the
        # link itself went to P.plaintext-migrating (and another user's folder stayed that user's), where an interrupted
        # protection is now refused (#1032) instead of put back. Read with lstat, both are refused before anything moves.
        for kind in ("link", "another user's"):
            with self.subTest(kind):
                folder = self.tmp / f"real-{kind[:4]}"
                folder.mkdir()
                (folder / "file0.txt").write_text(MARKER)
                path = self.tmp / f"source-{kind[:4]}"
                context = contextlib.nullcontext()
                if kind == "link":
                    path.symlink_to(folder)
                else:
                    os.rename(folder, path)
                    folder = path

                    def lstat(target, *args, _path=path, _real=os.lstat, **kwargs):
                        st = _real(target, *args, **kwargs)
                        if os.fspath(target) != os.fspath(_path):
                            return st
                        fields = list(st)
                        fields[stat.ST_UID] = os.getuid() + 1
                        return os.stat_result(fields)

                    context = mock.patch.object(os, "lstat", lstat)
                vault = Vault.create(storage.Container(path).vault_path)
                vault.add_password(PASSWORD, FAST)
                with context, self.assertRaises(storage.StorageError) as ctx:
                    storage.encrypt_existing(path, vault)
                vault.lock()
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertFalse(os.path.lexists(self.staging(path)))
                self.assertFalse(os.path.lexists(storage.Container(path).root))
                self.assertEqual(path.is_symlink(), kind == "link")
                self.assertEqual((folder / "file0.txt").read_text(), MARKER)

    def test_a_profile_folder_that_becomes_a_link_loop_is_refused_before_anything_is_made(self):
        # #1372: _start_migration() looked for P in the mount table through a lenient Path.resolve(). encrypt_existing()
        # refuses a link at P with lstat first (the "already" subtest), so only a loop made after that look reaches it:
        # here P is swapped for a real link to itself right after it, as the user's own process could (TB6). Python
        # 3.11 and 3.12 raise RuntimeError from that resolve (faked in the "py312" shape), which left the helper's
        # `encrypt` with no answer; from 3.13 it returns P as given, which no mount names, and P.vault was made before
        # the record on P failed. P is resolved by resolved_folder() now: "storage-failed" (UnresolvedFolder) on every
        # Python, before P.vault is made, the folder's files kept where they were moved.
        real_resolve = Path.resolve
        for when in ("already", "after the look"):
            for shape in ("host", "py312"):
                with self.subTest(when=when, shape=shape):
                    path = self.tmp / f"loop-{when[:5]}-{shape}"
                    path.mkdir()
                    (path / "file0.txt").write_text(MARKER)
                    aside = path.with_name(path.name + "-aside")

                    def swap(_path=path, _aside=aside):
                        os.rename(_path, _aside)
                        _path.symlink_to(_path.name)  # P -> P

                    def resolve(target, *args, _path=path, _shape=shape, **kwargs):  # as 3.11 and 3.12, strict or not
                        if _shape == "py312" and (target == _path or _path in target.parents):
                            raise RuntimeError(f"Symlink loop from {str(target)!r}")
                        return real_resolve(target, *args, **kwargs)

                    real_signals = storage._signals_as_exceptions

                    @contextlib.contextmanager
                    def signals(_swap=swap, _real=real_signals):
                        _swap()  # past encrypt_existing()'s lstat, before _start_migration()
                        with _real():
                            yield

                    if when == "already":
                        swap()
                    vault = Vault.create(storage.Container(path).vault_path)
                    vault.add_password(PASSWORD, FAST)
                    with (
                        mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve),
                        mock.patch.object(storage, "_signals_as_exceptions", signals if when != "already" else real_signals),
                        mock.patch.object(storage.Path, "mkdir", autospec=True, side_effect=Path.mkdir) as mkdir,
                        self.assertRaises(storage.StorageError) as ctx,
                    ):
                        storage.encrypt_existing(path, vault)
                    vault.lock()
                    self.assertEqual(ctx.exception.code, "storage-failed")
                    if when != "already":
                        self.assertIsInstance(ctx.exception, storage.UnresolvedFolder)
                        self.assertIn(f"could not check whether profile '{path.name}' is mounted", str(ctx.exception))
                    self.assertNotIn(storage.Container(path).root, [call.args[0] for call in mkdir.call_args_list])
                    self.assertFalse(os.path.lexists(storage.Container(path).root))
                    self.assertFalse(os.path.lexists(self.staging(path)))
                    self.assertTrue(path.is_symlink())
                    self.assertEqual((aside / "file0.txt").read_text(), MARKER)

    def test_an_unmarked_staged_folder_alone_is_kept_for_manual_recovery(self):
        path = self.plain_profile()
        staging = self.staging(path)
        os.rename(path, staging)
        with self.assertRaises(storage.UnsafeStaging) as ctx:
            self.chooser_status(path)
        self.assertEqual(ctx.exception.code, "staging-refused")
        self.assertFalse(path.exists())
        self.assertEqual(sorted(p.name for p in staging.iterdir()), [f"file{i}.txt" for i in range(10)])

    def test_an_unrelated_staged_folder_beside_a_protected_profile_keeps_both_copies(self):
        box, vault = self.new_container()
        box.mount(vault)
        (box.mountpoint / "current").write_text("newer session")
        box.unmount()
        staging = self.staging(box.mountpoint)
        staging.mkdir()
        (staging / "old").write_text("older session")
        key = box.vault_path.read_bytes()
        for opened in (False, True):
            if opened:
                box.mount(vault)
            for complete in (False, True):
                with self.subTest(opened=opened, complete=complete):
                    if complete:
                        (box.root / storage.MIGRATED).touch()  # legacy completion receipt
                    with self.assertRaises(storage.UnsafeStaging) as ctx:
                        self.chooser_status(box.mountpoint)
                    self.assertEqual(ctx.exception.code, "staging-refused")
                    self.assertEqual(box.mounted(), opened)
                    self.assertEqual(box.vault_path.read_bytes(), key)
                    self.assertEqual((staging / "old").read_text(), "older session")
                    self.assertEqual((box.root / storage.MIGRATED).exists(), complete)
                    if complete:
                        (box.root / storage.MIGRATED).unlink()
        self.assertEqual((box.mountpoint / "current").read_text(), "newer session")
        box.unmount()

    def test_a_stop_while_recording_keeps_the_plain_profile_and_can_be_retried(self):
        path = self.plain_profile()
        for how in ("kill-before-records", "kill-after-root-record", "kill-before-rename"):
            with self.subTest(how=how):
                self.assertEqual(self.interrupt(path, how).returncode, -signal.SIGKILL)
                self.assertFalse(self.staging(path).exists())
                self.assertEqual(self.chooser_status(path), {"profile": "work", "encrypted": False})
                self.assertEqual(len(list(path.iterdir())), 10)
                # No empty P.vault is left beside the plain profile for the engine's chooser to refuse (#1206 review).
                self.assertFalse(storage.Container(path).root.exists())
        self.assertEqual(self.interrupt(path, "kill-after-volume").returncode, -signal.SIGKILL)
        self.assertTrue(storage.Container(path).exists())
        self.assertEqual(storage.recover_interrupted(path), "undone")
        self.assertEqual(len(list(path.iterdir())), 10)

    def test_a_filesystem_without_migration_attributes_leaves_the_original_profile_in_place(self):
        path = self.plain_profile()
        box = storage.Container(path)
        vault = Vault.create(box.vault_path)
        try:
            with (
                mock.patch.object(os, "setxattr", side_effect=OSError(errno.ENOTSUP, "not supported")),
                self.assertRaises(storage.StorageError) as ctx,
            ):
                storage.encrypt_existing(path, vault)
            # Said as the file system's limit, with nothing changed: "storage-failed" read as a volume that could not be
            # opened, and the person was not told why every attempt failed (#1206 review).
            self.assertEqual(ctx.exception.code, "attributes-unsupported")
            said = vault_cli.refusal(ctx.exception, "fallback")
            self.assertIn("extended attributes", said)
            self.assertIn("nothing was changed", said)
            for locale in ("en", "pt_BR"):
                messages = json.loads((ROOT / "browser/shell/_locales" / locale / "messages.json").read_text("utf-8"))
                self.assertIn("err_attributes_unsupported", messages, locale)
            self.assertEqual(len(list(path.iterdir())), 10)
            self.assertFalse(self.staging(path).exists())
            self.assertFalse(box.vault_path.exists())
            # Nor the empty P.vault made for the records: the engine's chooser refuses a plain profile with a P.vault
            # beside it, and on such a file system every attempt failed this way (#1206 review).
            self.assertFalse(box.root.exists())
        finally:
            vault.lock()

    def test_a_start_that_fails_or_is_stopped_after_a_record_leaves_nothing_beside_the_plain_profile(self):
        # #1206 review: the empty P.vault, and the record on P, stayed beside the plain profile after a failure or a
        # SIGTERM between the first record and the rename, and the engine's chooser then refused to start the profile.
        real_setxattr = os.setxattr
        for name, failure, raised, recorded in (
            ("no attributes on P", OSError(errno.EACCES, "denied"), storage.StorageError, False),
            ("SIGTERM once both are recorded", storage._Interrupted("SIGTERM"), storage._Interrupted, True),
        ):
            with self.subTest(name):
                for left in (self.tmp / "work", self.tmp / "work.vault"):
                    shutil.rmtree(left, ignore_errors=True)
                path = self.plain_profile()
                box = storage.Container(path)
                vault = Vault.create(box.vault_path)

                def stamp(folder, *args, failure=failure, path=path, recorded=recorded, **kwargs):
                    if Path(folder) != path:
                        return real_setxattr(folder, *args, **kwargs)
                    if recorded:
                        real_setxattr(folder, *args, **kwargs)
                    raise failure

                try:
                    with mock.patch.object(os, "setxattr", stamp), self.assertRaises(raised):
                        storage.encrypt_existing(path, vault)
                finally:
                    vault.lock()
                self.assertEqual(len(list(path.iterdir())), 10)
                self.assertFalse(self.staging(path).exists())
                self.assertFalse(box.root.exists())  # before any later use of the profile could remove it
                self.assertIsNone(storage._migration_id(path))

    def test_a_rename_that_fails_leaves_nothing_beside_the_plain_profile(self):
        path = self.plain_profile()
        box = storage.Container(path)
        vault = Vault.create(box.vault_path)
        real_rename = os.rename

        def rename(source, target, *args, **kwargs):
            if str(target).endswith(".plaintext-migrating"):
                raise OSError(errno.EBUSY, "busy")
            return real_rename(source, target, *args, **kwargs)

        try:
            with mock.patch.object(storage.os, "rename", rename), self.assertRaises(OSError):
                storage.encrypt_existing(path, vault)
        finally:
            vault.lock()
        self.assertEqual(len(list(path.iterdir())), 10)
        self.assertFalse(self.staging(path).exists())
        self.assertFalse(box.root.exists())
        self.assertIsNone(storage._migration_id(path))

    def test_a_stop_after_the_undo_put_the_profile_back_leaves_no_empty_vault_folder(self):
        # #1206 review: the undo keeps the stamped P.vault until the profile is back at P, then removes it. A stop in
        # between left an empty P.vault beside the restored plain profile, which nothing removed.
        path = self.plain_profile()
        box = storage.Container(path)
        self.assertEqual(self.interrupt(path, "kill-before-volume").returncode, -signal.SIGKILL)
        with mock.patch.object(Path, "rmdir", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            storage.recover_interrupted(path)
        self.assertFalse(self.staging(path).exists())
        self.assertEqual(len(list(path.iterdir())), 10)
        self.assertEqual(list(box.root.iterdir()), [])  # the state that stop leaves
        self.assertEqual(self.chooser_status(path), {"profile": "work", "encrypted": False})
        self.assertFalse(box.root.exists())
        self.assertIsNone(storage._migration_id(path))
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])

    def test_an_empty_vault_folder_is_kept_while_a_protection_holds_its_lock_or_beside_no_profile(self):
        path = self.plain_profile()
        box = storage.Container(path)
        box.root.mkdir(mode=0o700)
        fd = storage._migration_lock(path, wait=False)
        try:
            self.assertIsNone(storage.recover_interrupted(path))  # a protection running now made it
            self.assertTrue(box.root.is_dir())
        finally:
            storage._release(path, fd)
        shutil.rmtree(path)
        self.assertIsNone(storage.recover_interrupted(path))  # no plain profile at P: not one a protection left
        self.assertTrue(box.root.is_dir())

    def test_a_vault_folder_that_holds_anything_is_never_removed_beside_a_plain_profile(self):
        path = self.plain_profile()
        box = storage.Container(path)
        box.root.mkdir(mode=0o700)
        (box.root / "note").write_text("kept")
        self.assertIsNone(storage.recover_interrupted(path))
        self.assertEqual((box.root / "note").read_text(), "kept")

    def test_a_matching_receipt_beside_an_incomplete_volume_keeps_the_staged_copy(self):
        # The staged folder is then the only copy that can be opened: a receipt is no proof without the key file and
        # the volume's own configuration (#1206 review: no test failed without this check).
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-after-copy").returncode, -signal.SIGKILL)
        box, staging = storage.Container(path), self.staging(path)
        receipt = (box.root / storage.MIGRATED).read_bytes()
        for missing in (box.vault_path, box.cipher / "gocryptfs.conf"):
            with self.subTest(missing=missing.name):
                aside = self.tmp / "aside"
                os.rename(missing, aside)
                with self.assertRaises(storage.UnsafeStaging) as ctx:
                    storage.recover_interrupted(path)
                self.assertIn("incomplete", str(ctx.exception))
                # Records that match: the words say to keep both folders, never that it was not recognized.
                self.assertEqual(
                    (ctx.exception.code, ctx.exception.what, ctx.exception.entry),
                    ("staging-unproven", "a folder beside an incomplete protected profile", staging),
                )
                self.assertEqual(len(list(staging.iterdir())), 10)
                self.assertEqual((box.root / storage.MIGRATED).read_bytes(), receipt)
                os.rename(aside, missing)
        self.assertEqual(storage.recover_interrupted(path), "finished")

    def test_finishing_refuses_another_file_system_at_the_profile_folder(self):
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-after-copy").returncode, -signal.SIGKILL)
        box, staging = storage.Container(path), self.staging(path)
        receipt = (box.root / storage.MIGRATED).read_bytes()
        # The mount table itself is faked (#1512): the check reads it through _look_at_mountpoint() now.
        sshfs = [b"36 35 0:99 / " + mount_field(path) + b" rw,nosuid - fuse.sshfs host:/home rw"]
        with (
            mock.patch.object(storage, "mountinfo_lines", return_value=sshfs),
            self.assertRaises(storage.StorageError) as ctx,
        ):
            storage.recover_interrupted(path)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertEqual(len(list(staging.iterdir())), 10)
        self.assertEqual((box.root / storage.MIGRATED).read_bytes(), receipt)
        self.assertEqual(storage.recover_interrupted(path), "finished")

    @contextlib.contextmanager
    def _row_added(self, row: bytes):
        """The real mount table, with `row` added to every read of it."""
        real_lines = storage.mountinfo_lines
        with mock.patch.object(storage, "mountinfo_lines", side_effect=lambda **kw: [*real_lines(**kw), row]):
            yield

    def test_a_file_system_mounted_inside_the_staged_folder_is_not_settled(self):
        # #991 (OpenCodeReview on #1068, round 3): only a mount at P.plaintext-migrating itself was refused. A file system
        # the user mounted at a folder inside it passed: with the marker of a complete copy, the "finished" branch
        # deleted the files on that mount (then failed on its mount point); without it, the undo moved the mount to
        # P/sub. Any mount point below the staged folder is now refused, from the mount table's mount point field alone,
        # by path components and strictly: "storage-failed", with the staged files, the files on that mount, P.vault
        # and the marker kept. A lock request still goes on past it (UnsafeStaging), as for a mount at the folder.
        for how in ("kill-after-copy", "kill-mid-copy"):
            with self.subTest(how):
                for left in (self.tmp / "work", self.tmp / "work.vault"):
                    unmount_under(left, storage.mounted_paths())
                    shutil.rmtree(left, ignore_errors=True)
                path = self.plain_profile()
                self.assertEqual(self.interrupt(path, how).returncode, -signal.SIGKILL)
                box, staging = storage.Container(path), self.staging(path)
                marker = box.root / storage.MIGRATED
                receipt = marker.read_bytes() if how == "kill-after-copy" else None
                (staging / "sub").mkdir()
                (staging / "sub" / "kept.txt").write_text(MARKER)
                below = b"36 35 0:99 / " + mount_field(staging / "sub") + b" rw,nosuid - fuse.sshfs host:/home rw"
                for call_name in ("the settling itself", "the helper's status"):
                    with self._row_added(below):
                        if call_name == "the settling itself":
                            with self.assertRaises(storage.StorageError) as ctx:
                                storage.recover_interrupted(path)
                            self.assertEqual(ctx.exception.code, "storage-failed")
                        else:
                            # With the entry and what it is beside the code since #1493, for the Shell's words.
                            answer = {"error": "storage-failed", "entry": str(staging), "what": storage.MOUNTED_INSIDE}
                            self.assertEqual(json.loads(self.helper_status(path)), answer)
                    self.assertEqual((staging / "sub" / "kept.txt").read_text(), MARKER)
                    self.assertEqual(len(list(staging.iterdir())), 11)
                    self.assertTrue(box.vault_path.exists())
                    self.assertEqual(marker.read_bytes() if receipt else marker.exists(), receipt or False)
                # By path components: a mount below a sibling whose name starts as the staged folder's is not below it.
                sibling = staging.with_name(staging.name + "-x") / "sub"
                with self._row_added(b"37 35 0:98 / " + mount_field(sibling) + b" rw,nosuid - fuse.sshfs host:/home rw"):
                    self.assertEqual(storage.recover_interrupted(path), "finished" if receipt else "undone")

    def test_the_undo_reads_the_mount_table_strictly(self):
        # #991 (OpenCodeReview on #1184, round 2): recover_interrupted() read the table strictly for its first look at
        # P, but _undo() read it again leniently, for the protection's volume and in its unmount. Unreadable by then
        # (ENOMEM), with a copy killed midway and its volume still at P, the undo read nothing at P: no unmount, and it
        # went on to remove P, which failed on the volume; the answer was the volume's files taken for a foreign
        # folder ("staging-refused", which a lock request goes on past). It reads strictly now, at its look for the
        # volume and at every look of its unmount, and stops before anything is removed: "storage-failed", with the
        # volume, P.vault and the staged files kept.
        for when in ("from the undo's look", "from its unmount"):
            with self.subTest(when):
                for left in (self.tmp / "work", self.tmp / "work.vault"):
                    unmount_under(left, storage.mounted_paths())
                    shutil.rmtree(left, ignore_errors=True)
                path = self.plain_profile()
                self.assertEqual(self.interrupt(path, "kill-mid-copy").returncode, -signal.SIGKILL)
                box, staging = storage.Container(path), self.staging(path)
                self.assertTrue(box.gocryptfs_mounted())  # the copy's volume, left mounted at P
                unreadable: list = []
                with self._unreadable_from(unreadable, when), self.assertRaises(storage.StorageError) as ctx:
                    storage.recover_interrupted(path)
                self.assertEqual(unreadable, [True])
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertIn(os.strerror(errno.ENOMEM), str(ctx.exception))
                self.assertTrue(box.gocryptfs_mounted())
                self.assertTrue(box.vault_path.exists())
                self.assertEqual(len(list(staging.iterdir())), 10)
                self.assertEqual(storage.recover_interrupted(path), "undone")

    def test_finishing_deletes_nothing_through_a_file_system_mounted_in_the_staged_folder_after_its_look(self):
        # #991: the "finished" branch refuses a mount below the staged folder at its strict look (#1500), but one mounted
        # there after it, before the deletion, was deleted through by shutil.rmtree. The staged folder is deleted through
        # handles now, never on another mount: "storage-failed", the files on that mount kept, and once it is gone the
        # next use finishes.
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-after-copy").returncode, -signal.SIGKILL)
        box, staging = storage.Container(path), self.staging(path)
        real_finish = storage._finish_migration
        late: list = []

        def finish(*args, **kwargs):
            late.append(self.mount_other(staging / "sub"))
            return real_finish(*args, **kwargs)

        with mock.patch.object(storage, "_finish_migration", side_effect=finish), self.assertRaises(storage.StorageError) as ctx:
            storage.recover_interrupted(path)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertEqual(late[0].read_text(), MARKER)
        self.assertTrue((box.root / storage.MIGRATED).exists())
        subprocess.run(["fusermount3", "-u", str(staging / "sub")], check=True, capture_output=True)
        self.assertEqual(storage.recover_interrupted(path), "finished")
        self.assertFalse(staging.exists())

    def test_the_helper_answers_the_code_alone_for_a_file_system_mounted_in_the_staged_folder_after_its_look(self):
        # #1493 review: the helper names the staged folder (`entry`, `what`) for a mount below it that its strict look
        # finds. One mounted there after that look stops the deletion with a plain StorageError (#991), which the helper
        # answers with the code alone, so the Shell says what it says for any "storage-failed", as the docs say. The next
        # use, with that mount still there, finds it at its look and names the folder.
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-after-copy").returncode, -signal.SIGKILL)
        box, staging = storage.Container(path), self.staging(path)
        real_finish = storage._finish_migration
        late: list = []

        def finish(*args, **kwargs):
            late.append(self.mount_other(staging / "sub"))
            return real_finish(*args, **kwargs)

        with mock.patch.object(storage, "_finish_migration", side_effect=finish):
            self.assertEqual(json.loads(self.helper_status(path)), {"error": "storage-failed"})
        self.assertEqual(len(late), 1)
        self.assertEqual(late[0].read_text(), MARKER)
        self.assertTrue((box.root / storage.MIGRATED).exists())
        named = {"error": "storage-failed", "entry": str(staging), "what": storage.MOUNTED_INSIDE}
        self.assertEqual(json.loads(self.helper_status(path)), named)
        self.assertEqual(late[0].read_text(), MARKER)
        subprocess.run(["fusermount3", "-u", str(staging / "sub")], check=True, capture_output=True)
        self.assertEqual(storage.recover_interrupted(path), "finished")
        self.assertFalse(staging.exists())

    def test_the_hold_before_an_engine_starts_names_a_file_system_mounted_in_the_staged_folder(self):
        # #1532: the hold before the Shell starts an engine on a profile it read as unlocked (the helper's
        # `hold-for-engine`, #1108) settles the profile too (profiles.container), and meets the same refusal as `status`
        # for a real file system mounted at a folder inside the staged folder. The detached `vault hold` and the helper's
        # spawn_hold passed on the code alone, so the Shell said what it says for any "storage-failed"; they say the
        # entry and what it is beside it now, as the helper's other answers do since #1493. Nothing is held, settled or
        # deleted: the staged files, the files on that mount, the marker of a complete copy and P.vault are kept.
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-after-copy").returncode, -signal.SIGKILL)
        box, staging = storage.Container(path), self.staging(path)
        kept = self.mount_other(staging / "sub")
        named = {"error": "storage-failed", "entry": str(staging), "what": storage.MOUNTED_INSIDE}
        result = self.nulavio("vault", "api", stdin=json.dumps({"op": "hold-for-engine", "path": str(path)}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), named)
        self.assertEqual(kept.read_text(), MARKER)
        self.assertTrue((box.root / storage.MIGRATED).exists())
        self.assertTrue(box.vault_path.exists())
        self.assertEqual(len(list(staging.iterdir())), 11)
        with box._state_lock(wait=0):  # nothing held
            pass
        subprocess.run(["fusermount3", "-u", str(staging / "sub")], check=True, capture_output=True)
        self.assertEqual(storage.recover_interrupted(path), "finished")
        self.assertFalse(staging.exists())

    def test_the_hold_passes_on_the_entry_only_for_a_file_system_mounted_in_the_staged_folder(self):
        # #1532: spawn_hold passes on what `vault hold` says beside "storage-failed" only for that refusal, and only as
        # text; every other answer of the hold stays as it was: the code alone for its refusals, "failed" for any other.
        entry = str(self.tmp / "work.plaintext-migrating")
        inside = storage.MOUNTED_INSIDE
        named = {"error": "storage-failed", "entry": entry, "what": inside}
        answers = (
            (named, named),
            ({**named, "detail": "more"}, named),
            ({"error": "storage-failed"}, {"error": "storage-failed"}),
            ({"error": "storage-failed", "what": inside}, {"error": "storage-failed"}),
            ({"error": "storage-failed", "entry": entry, "what": "a folder whose mounts cannot be checked (OSError)"},
             {"error": "storage-failed"}),
            ({"error": "storage-failed", "entry": 7, "what": inside}, {"error": "storage-failed"}),
            ({"error": "storage-failed", "entry": entry, "what": [inside]}, {"error": "storage-failed"}),
            ({"error": "busy", "entry": entry, "what": inside}, {"error": "busy"}),
            ({"error": "locked", "entry": entry, "what": inside}, {"error": "locked"}),
            ({"error": "staging-refused", "entry": entry, "what": inside}, {"error": "failed"}),
            ({"error": "failed"}, {"error": "failed"}),
            ({"held": True, "entry": entry, "what": inside}, {"held": True}),
        )  # fmt: skip
        prof = profile.Profile(name="work", path=self.tmp / "work")
        for answer, expected in answers:
            with self.subTest(answer=answer):
                read, write = os.pipe()
                os.write(write, json.dumps(answer).encode() + b"\n")
                os.close(write)
                holder = mock.Mock(stdout=os.fdopen(read, "rb"))
                with mock.patch.object(vault_cli.subprocess, "Popen", return_value=holder):
                    self.assertEqual(vault_cli.spawn_hold(prof, timeout=5.0), expected)
                holder.kill.assert_not_called()

    def test_the_undo_deletes_nothing_through_a_file_system_mounted_in_the_vault_folder_after_its_look(self):
        # #991: the undo's look at the mount table comes before it removes P and deletes what is in P.vault; a file
        # system mounted at a folder inside P.vault after it was walked, made writable and deleted through. P.vault is
        # emptied through handles now, never on another mount: "storage-failed", with the files on that mount and the
        # staged files kept, and once it is gone the next use undoes the protection.
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-before-volume").returncode, -signal.SIGKILL)
        box, staging = storage.Container(path), self.staging(path)
        real_remove = storage._remove_profile_folder
        late: list = []

        def remove_profile_folder(*args, **kwargs):
            real_remove(*args, **kwargs)
            late.append(self.mount_other(box.root / "extra"))

        with (
            mock.patch.object(storage, "_remove_profile_folder", side_effect=remove_profile_folder),
            self.assertRaises(storage.StorageError) as ctx,
        ):
            storage.recover_interrupted(path)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertEqual(late[0].read_text(), MARKER)
        self.assertEqual(len(list(staging.iterdir())), 10)
        subprocess.run(["fusermount3", "-u", str(box.root / "extra")], check=True, capture_output=True)
        self.assertEqual(storage.recover_interrupted(path), "undone")
        self.assertEqual(len(list(path.iterdir())), 10)

    def test_the_undo_refuses_a_file_system_mounted_in_the_vault_folder(self):
        # #991: the undo did not look for a file system mounted inside P.vault before it unmounted the protection's
        # volume, removed P and deleted what is in P.vault. A mount point at or below P.vault, read strictly from the
        # mount table's mount point field, is refused now before anything is unmounted or removed: "storage-failed",
        # with the volume, P.vault and the staged files kept.
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-mid-copy").returncode, -signal.SIGKILL)
        box, staging = storage.Container(path), self.staging(path)
        self.assertTrue(box.gocryptfs_mounted())
        for where in (box.root / "extra", box.root):
            with self.subTest(where.name):
                row = b"36 35 0:99 / " + mount_field(where) + b" rw,nosuid - fuse.sshfs host:/home rw"
                with self._row_added(row), self.assertRaises(storage.StorageError) as ctx:
                    storage.recover_interrupted(path)
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertIn("vault folder", str(ctx.exception))
                self.assertTrue(box.gocryptfs_mounted())
                self.assertTrue(box.vault_path.exists())
                self.assertEqual(len(list(staging.iterdir())), 10)
        self.assertEqual(storage.recover_interrupted(path), "undone")

    @contextlib.contextmanager
    def _unreadable_from(self, unreadable: list, when: str):
        """The mount table unreadable (ENOMEM, read as paths.mountinfo_lines reads it) once the undo starts, or once its
        look for the protection's volume has returned; `unreadable` gets True then."""
        real_lines, real_undo, real_volume = storage.mountinfo_lines, storage._undo, storage._protection_volume
        undoing: list = []

        def mountinfo_lines(*, strict=False):
            if unreadable:
                if strict:
                    raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), "/proc/self/mountinfo")
                return []
            return real_lines(strict=strict)

        def undo(*args, **kwargs):
            undoing.append(True)
            if when == "from the undo's look":
                unreadable.append(True)
            return real_undo(*args, **kwargs)

        def volume(*args, **kwargs):
            found = real_volume(*args, **kwargs)
            if undoing and when == "from its unmount":
                unreadable.append(True)
            return found

        with (
            mock.patch.object(storage, "mountinfo_lines", side_effect=mountinfo_lines),
            mock.patch.object(storage, "_undo", side_effect=undo),
            mock.patch.object(storage, "_protection_volume", side_effect=volume),
        ):
            yield

    def test_the_undo_refuses_files_under_the_volume_it_unmounted(self):
        # With the protection's volume at P, P is not looked at before the undo: what that volume concealed is read
        # once it is unmounted, before anything in P.vault is removed (#1206 review: no test failed without it).
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-before-volume").returncode, -signal.SIGKILL)
        box, staging = storage.Container(path), self.staging(path)
        key = box.vault_path.read_bytes()
        path.mkdir(mode=0o700)
        (path / "session").write_text("written under the volume")
        with (
            mock.patch.object(storage, "_protection_volume", return_value=True),
            mock.patch.object(storage.Container, "unmount"),
            self.assertRaises(storage.UnsafeStaging) as ctx,
        ):
            storage.recover_interrupted(path)
        self.assertIn("holds files", str(ctx.exception))
        self.assertEqual(box.vault_path.read_bytes(), key)
        self.assertEqual(len(list(staging.iterdir())), 10)
        self.assertEqual((path / "session").read_text(), "written under the volume")

    def test_a_mounted_profile_or_vault_folder_is_not_used_to_stage_a_protection(self):
        path = self.plain_profile()
        box = storage.Container(path)
        for mounted in (path, box.root):
            with self.subTest(mounted=mounted.name):
                vault = Vault.create(box.vault_path)
                try:
                    with (
                        mock.patch.object(storage, "mounted_paths", return_value={str(mounted.resolve())}),
                        self.assertRaises(storage.StorageError) as ctx,
                    ):
                        storage.encrypt_existing(path, vault)
                finally:
                    vault.lock()
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertIn("mounted directory", str(ctx.exception))
                self.assertEqual(len(list(path.iterdir())), 10)
                self.assertFalse(self.staging(path).exists())
                self.assertFalse(box.root.exists())
                self.assertIsNone(storage._migration_id(path))

    def test_nulavio_vault_encrypt_names_a_file_system_mounted_at_the_profile_or_its_vault_folder(self):
        # #1526: the refusal above reached `nulavio vault encrypt` as "storage-failed" alone, whose words ("the
        # profile's encrypted storage could not be opened or checked") are about storage a plain profile does not have
        # yet and named neither the mount nor its folder. They name the mount point now, in one line, and say that
        # nothing was moved or deleted. At P.vault they give the step: unmount it first, then try again. At P they give
        # none, P named first when both are mounts: what is mounted there may be the only copy that opens of its files,
        # the profile's own volume still open after its key file was lost, say (P.vault/cipher there and no
        # vault.json), whose unmount the old words asked for and whose retry was then refused as "exists" (#1526
        # review). The code and the detail stay as they were. The mount table is faked, as in the test above: the unit
        # suite has no real mount at P to make.
        prof = profile.create("mounted-at")
        (prof.path / "places.sqlite").write_text(MARKER)
        before = sorted(p.name for p in prof.path.iterdir())
        box = storage.Container(prof.path)
        real_code = Vault.add_recovery_code
        at_p = (
            "the profile was not protected: a file system is mounted at {mount}, the profile's folder itself, and a "
            "protection neither copies nor protects the files on it. Nothing was moved or deleted. Unmount nothing "
            "until you know what that file system is: unmounting it may close the only copy that opens of the files "
            "it shows"
        )
        at_vault = (
            "the profile was not protected: a file system is mounted at {mount}, the folder its encrypted files would "
            "be kept in. Nothing was moved or deleted. To protect it, unmount {mount} first, then try again"
        )
        p_real, vault_real = os.path.realpath(prof.path), os.path.realpath(box.root)

        def own_volume():  # what is left of the profile's own volume beside it once its key file is gone
            (box.cipher).mkdir(mode=0o700)
            (box.cipher / "gocryptfs.conf").write_text("{}")

        # (case, what is made first, the mount table, the mount point named, at_vault, the words)
        cases = (
            ("P", None, {p_real}, p_real, False, at_p),
            ("P.vault", lambda: box.root.mkdir(mode=0o700), {vault_real}, vault_real, True, at_vault),
            ("both", None, {p_real, vault_real}, p_real, False, at_p),
            ("own volume at P", own_volume, {p_real}, p_real, False, at_p),
        )
        for case, make, mounts, mount, vault_side, words in cases:
            with self.subTest(case=case):
                if make:
                    make()
                vault_before = sorted(str(p.relative_to(box.root)) for p in box.root.rglob("*")) if box.root.exists() else None
                stderr, stdout = io.StringIO(), io.StringIO()
                args = argparse.Namespace(
                    vault_cmd="encrypt", name=prof.name, path=None, no_password=True, password_stdin=False, keyring=True
                )
                with (
                    mock.patch.object(storage, "mounted_paths", return_value=set(mounts)),
                    mock.patch.object(vault_cli, "keyring", return_value=MemoryKeyring()),
                    mock.patch.object(
                        Vault, "add_recovery_code", autospec=True, side_effect=lambda v, p=None: real_code(v, FAST)
                    ),
                    mock.patch.object(vault_cli, "no_core_dumps"),  # this test process, not a `nulavio vault` one
                    mock.patch.object(storage, "MountedAtProfile", wraps=storage.MountedAtProfile) as raised,
                    contextlib.redirect_stderr(stderr),
                    contextlib.redirect_stdout(stdout),
                ):
                    code = vault_cli.cmd(args)
                quoted = profile.shell_quoted(Path(mount))  # as bash reads it back, in one line (#1140)
                said = words.format(mount=quoted)
                self.assertEqual((code, stdout.getvalue()), (1, ""))
                self.assertEqual(stderr.getvalue(), f"nulavio: {said}\n")
                self.assertEqual(said, vault_cli.MOUNTED_AT_PROFILE_WORDS[vault_side].format(mount=quoted))
                self.assertNotIn(vault_cli.MESSAGES["storage-failed"], stderr.getvalue())
                if not vault_side:  # no step at P: neither unmount it nor try again
                    self.assertNotIn(f"unmount {quoted}", said)
                    self.assertNotIn("try again", said)
                raised.assert_called_once_with(mount, at_vault=vault_side)
                # Nothing was moved or deleted: the files at P, no staged folder, no key file, no record, P.vault as it
                # was (one that was not there is not made).
                self.assertEqual((prof.path / "places.sqlite").read_text(), MARKER)
                self.assertEqual(sorted(p.name for p in prof.path.iterdir()), before)
                self.assertFalse(self.staging(prof.path).exists())
                self.assertFalse(box.vault_path.exists())
                self.assertIsNone(storage._migration_id(prof.path))
                self.assertEqual(
                    sorted(str(p.relative_to(box.root)) for p in box.root.rglob("*")) if box.root.exists() else None,
                    vault_before,
                )
                if box.cipher.exists():
                    self.assertEqual((box.cipher / "gocryptfs.conf").read_text(), "{}")
                with (
                    mock.patch.object(storage, "mounted_paths", return_value=set(mounts)),
                    self.assertRaises(storage.MountedAtProfile) as ctx,
                ):
                    storage._start_migration(prof.path, box.root)
                self.assertEqual(
                    (ctx.exception.code, str(ctx.exception), ctx.exception.mount, ctx.exception.at_vault),
                    ("storage-failed", "a mounted directory cannot be used to stage a protection", mount, vault_side),
                )

    def test_finishing_keeps_the_receipt_until_the_staged_folder_is_gone_on_disk(self):
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-after-copy").returncode, -signal.SIGKILL)
        box, staging = storage.Container(path), self.staging(path)
        order: list[str] = []
        real_fsync_dir, real_remove, real_removexattr = storage._fsync_dir, storage._remove_tree, os.removexattr

        def fsync_dir(target):
            order.append(f"fsync {Path(target).name}")
            return real_fsync_dir(target)

        def remove_tree(target, *args, **kwargs):  # the staged folder's deletion, never through a mount (#991)
            order.append(f"remove {Path(target).name}")
            return real_remove(target, *args, **kwargs)

        def removexattr(target, *args, **kwargs):
            order.append(f"removexattr {Path(target).name}")
            return real_removexattr(target, *args, **kwargs)

        with (
            mock.patch.object(storage, "_fsync_dir", fsync_dir),
            mock.patch.object(storage, "_remove_tree", remove_tree),
            mock.patch.object(storage.os, "removexattr", removexattr),
        ):
            self.assertEqual(storage.recover_interrupted(path), "finished")
        self.assertEqual(
            order,
            [
                f"fsync {box.root.name}",  # the receipt, before anything it vouches for is deleted
                f"remove {staging.name}",
                f"fsync {path.parent.name}",  # the staged folder gone on disk before the receipt goes
                f"removexattr {box.root.name}",
                f"fsync {box.root.name}",
            ],
        )

    def test_the_undo_keeps_the_stamped_vault_folder_until_the_profile_is_back_on_disk(self):
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-before-volume").returncode, -signal.SIGKILL)
        box, staging = storage.Container(path), self.staging(path)
        order: list[str] = []
        real_fsync_dir, real_rename, real_rmdir = storage._fsync_dir, os.rename, Path.rmdir

        def fsync_dir(target):
            order.append(f"fsync {Path(target).name}")
            return real_fsync_dir(target)

        def rename(source, target, *args, **kwargs):
            order.append(f"rename {Path(source).name}")
            return real_rename(source, target, *args, **kwargs)

        def rmdir(self):
            order.append(f"rmdir {self.name}")
            return real_rmdir(self)

        with (
            mock.patch.object(storage, "_fsync_dir", fsync_dir),
            mock.patch.object(storage.os, "rename", rename),
            mock.patch.object(Path, "rmdir", rmdir),
        ):
            self.assertEqual(storage.recover_interrupted(path), "undone")
        self.assertEqual(
            order,
            [
                f"fsync {box.root.name}",  # P.vault emptied on disk before the profile moves back
                f"rename {staging.name}",
                f"fsync {path.parent.name}",  # the profile back at P on disk before the stamped P.vault goes
                f"rmdir {box.root.name}",
            ],
        )

    def test_an_older_staging_folder_beside_a_different_interrupted_volume_is_preserved(self):
        path = self.plain_profile()
        staging = self.staging(path)
        self.assertEqual(self.interrupt(path, "kill-after-rename").returncode, -signal.SIGKILL)
        older = self.tmp / "older"
        os.rename(staging, older)
        storage.Container(path).root.rmdir()
        self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-before-volume").returncode, -signal.SIGKILL)
        current = self.tmp / "current"
        os.rename(staging, current)
        os.rename(older, staging)
        box = storage.Container(path)
        key = box.vault_path.read_bytes()
        with self.assertRaises(storage.UnsafeStaging):
            self.chooser_status(path)
        self.assertEqual(box.vault_path.read_bytes(), key)
        self.assertFalse(path.exists())
        self.assertEqual(len(list(staging.iterdir())), 10)
        os.rename(staging, older)
        os.rename(current, staging)
        self.assertEqual(storage.recover_interrupted(path), "undone")

    def test_an_interruption_during_recovery_keeps_the_proof_for_its_retry(self):
        path = self.plain_profile()
        box, staging = storage.Container(path), self.staging(path)
        self.assertEqual(self.interrupt(path, "kill-before-volume").returncode, -signal.SIGKILL)
        with mock.patch.object(storage.os, "rename", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            storage.recover_interrupted(path)
        self.assertEqual(list(box.root.iterdir()), [])
        self.assertEqual(storage.recover_interrupted(path), "undone")
        self.assertEqual(len(list(path.iterdir())), 10)
        self.assertEqual(self.interrupt(path, "kill-after-copy").returncode, -signal.SIGKILL)

        def stop_cleaning(folder, **_kwargs):  # the staged folder's deletion (_remove_tree since #991)
            (folder / "file0.txt").unlink()
            raise InterruptedError

        with mock.patch.object(storage, "_remove_tree", stop_cleaning), self.assertRaises(InterruptedError):
            storage.recover_interrupted(path)
        self.assertEqual(len(list(staging.iterdir())), 9)
        self.assertEqual(storage.recover_interrupted(path), "finished")
        vault = box.load_vault()
        vault.unlock_password(PASSWORD)
        box.mount(vault)
        self.assertEqual((path / "file0.txt").read_text(), f"{MARKER} 0")
        box.unmount()
        vault.lock()

    def test_mismatched_or_missing_records_preserve_even_a_completed_copy(self):
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-after-copy").returncode, -signal.SIGKILL)
        box, staging = storage.Container(path), self.staging(path)
        receipt = (box.root / storage.MIGRATED).read_bytes()
        original_key = box.vault_path.read_bytes()
        for location in (staging, box.root):
            for value in (None, b"not a v1 ID", b"0" * 32):
                with self.subTest(location=location, value=value):
                    if value is None:
                        os.removexattr(location, storage.MIGRATION_ATTR)
                    else:
                        os.setxattr(location, storage.MIGRATION_ATTR, value)
                    with self.assertRaises(storage.UnsafeStaging):
                        self.chooser_status(path)
                    self.assertEqual((box.root / storage.MIGRATED).read_bytes(), receipt)
                    self.assertEqual(box.vault_path.read_bytes(), original_key)
                    self.assertEqual(len(list(staging.iterdir())), 10)
                    os.setxattr(location, storage.MIGRATION_ATTR, receipt)
        (box.root / storage.MIGRATED).write_bytes(b"1" * 32)
        with self.assertRaises(storage.UnsafeStaging):
            self.chooser_status(path)
        self.assertEqual(len(list(staging.iterdir())), 10)
        self.assertEqual(box.vault_path.read_bytes(), original_key)
        (box.root / storage.MIGRATED).write_bytes(receipt)

    def test_a_receipt_that_is_not_this_operation_s_own_file_keeps_the_staged_copy(self):
        # Each check of the completion receipt alone (#1206 review, round 3): a receipt in the same form as a real one
        # but another operation's, the receipt with a second link, one whose owner is another user, and a link of the
        # receipt's length to a file that holds it. The records on both folders match, so the refusal is the one that
        # says to keep both folders ("staging-unproven"). Put right, the same copy is finished.
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-after-copy").returncode, -signal.SIGKILL)
        box, staging = storage.Container(path), self.staging(path)
        marker = box.root / storage.MIGRATED
        receipt = marker.read_bytes()
        original_key = box.vault_path.read_bytes()
        inode = receipt.split(b":")[1]
        other = os.urandom(16).hex().encode("ascii") + b":" + inode
        self.assertNotEqual(other, receipt)
        aside, held = self.tmp / "receipt-aside", self.tmp / ("r" * (len(receipt) - 3))
        paths.write_private_file(held, receipt)
        real_lstat = type(marker).lstat

        def foreign_lstat(self_, *args, **kwargs):
            st = real_lstat(self_, *args, **kwargs)
            if self_ != marker:
                return st
            fields = list(st)
            fields[stat.ST_UID] = os.getuid() + 1
            return os.stat_result(fields)

        def another_operation():
            marker.write_bytes(other)
            return contextlib.nullcontext(), lambda: marker.write_bytes(receipt)

        def a_second_link():
            os.link(marker, self.tmp / "receipt-link")
            return contextlib.nullcontext(), lambda: (self.tmp / "receipt-link").unlink()

        def another_owner():
            return mock.patch.object(type(marker), "lstat", foreign_lstat), lambda: None

        def a_link():
            os.rename(marker, aside)
            os.symlink(f"../{held.name}", marker)  # the receipt's length, to a file that holds the receipt
            self.assertEqual((marker.lstat().st_size, marker.read_bytes()), (len(receipt), receipt))

            def put_back():
                marker.unlink()
                os.rename(aside, marker)

            return contextlib.nullcontext(), put_back

        for name, make in (
            ("another operation's", another_operation),
            ("a second link", a_second_link),
            ("another owner", another_owner),
            ("a link", a_link),
        ):
            with self.subTest(name):
                patch, put_back = make()
                with patch, self.assertRaises(storage.UnsafeStaging) as ctx:
                    storage.recover_interrupted(path)
                put_back()
                self.assertEqual(
                    (ctx.exception.code, ctx.exception.what, ctx.exception.entry),
                    ("staging-unproven", "a folder without a matching completion record", staging),
                )
                self.assertEqual(len(list(staging.iterdir())), 10)
                self.assertEqual(box.vault_path.read_bytes(), original_key)
                self.assertEqual(marker.read_bytes(), receipt)
        self.assertEqual(storage.recover_interrupted(path), "finished")

    def test_a_staged_folder_put_back_from_a_copy_with_its_records_is_not_settled(self):
        # #1206 review: the records are copied with the folders. A backup taken during a copy, restored with its
        # attributes once the protection was done ("rsync -aX --ignore-existing"), put back the staged folder and wrote
        # the old ID on the newer P.vault: the undo then deleted that volume, the only copy of the newer data, and put
        # the old files at P. The records also name the staged folder's inode, which a rename and a power cut keep and a
        # copy does not.
        for how, settled in (("kill-mid-copy", "undone"), ("kill-after-copy", "finished")):
            with self.subTest(how):
                for left in (self.tmp / "work", self.tmp / "work.vault", self.tmp / "aside"):
                    shutil.rmtree(left, ignore_errors=True)
                path = self.plain_profile()
                self.assertEqual(self.interrupt(path, how).returncode, -signal.SIGKILL)
                box, staging = storage.Container(path), self.staging(path)
                if box.mounted():
                    box.unmount()
                key = box.vault_path.read_bytes()
                aside = self.tmp / "aside"
                os.rename(staging, aside)
                shutil.copytree(aside, staging, symlinks=True)  # "cp -a": the files, the modes and the record
                os.setxattr(staging, storage.MIGRATION_ATTR, os.getxattr(aside, storage.MIGRATION_ATTR))
                with self.assertRaises(storage.UnsafeStaging) as ctx:
                    storage.recover_interrupted(path)
                self.assertEqual(ctx.exception.what, "a folder whose protection records were made on another folder")
                self.assertEqual(box.vault_path.read_bytes(), key)
                self.assertTrue((box.cipher / "gocryptfs.conf").exists())
                self.assertEqual(len(list(staging.iterdir())), 10)
                shutil.rmtree(staging)
                os.rename(aside, staging)  # the folder the protection set aside, renamed back: settled as before
                self.assertEqual(storage.recover_interrupted(path), settled)

    def test_a_stop_or_a_failure_before_the_receipt_is_in_place_is_undone_at_once(self):
        # #1206 review: the receipt was written outside the undo, so a SIGTERM or Ctrl-C during the sync after a long
        # copy, or a full disk writing the receipt, left the plain profile in staging until the next use, and the new
        # computer-login entry kept (vault.profiles.entry_unused) for a key file the deferred undo then deleted.
        real_write = paths.write_private_file

        def fail_writing(target, *args, **kwargs):
            if Path(target).name == storage.MIGRATED:
                raise OSError(errno.ENOSPC, "no space")
            return real_write(target, *args, **kwargs)

        def fail_after_writing(target, *args, **kwargs):
            real_write(target, *args, **kwargs)
            if Path(target).name == storage.MIGRATED:
                raise storage._Interrupted("SIGTERM")

        for name, patch, raised in (
            (
                "SIGTERM during the sync",
                mock.patch.object(storage.os, "sync", side_effect=storage._Interrupted("SIGTERM")),
                storage._Interrupted,
            ),
            ("Ctrl-C during the sync", mock.patch.object(storage.os, "sync", side_effect=KeyboardInterrupt), KeyboardInterrupt),
            ("a full disk writing the receipt", mock.patch.object(storage.paths, "write_private_file", fail_writing), OSError),
        ):
            with self.subTest(name):
                for left in ("work", "work.vault", "work.plaintext-migrating"):  # each case on its own
                    shutil.rmtree(self.tmp / left, ignore_errors=True)
                path = self.plain_profile()
                box = storage.Container(path)
                vault = Vault.create(box.vault_path)
                vault.add_password(PASSWORD, FAST)
                try:
                    with patch, self.assertRaises(raised):
                        storage.encrypt_existing(path, vault)
                finally:
                    vault.lock()
                self.assertFalse(self.staging(path).exists())
                self.assertFalse(box.root.exists())  # the key file too
                self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])
                self.assertIsNone(storage._migration_id(path))
        # Once the receipt is in place, a stop is left to recovery, which finishes it: never undone over it.
        for left in ("work", "work.vault", "work.plaintext-migrating"):
            shutil.rmtree(self.tmp / left, ignore_errors=True)
        path = self.plain_profile()
        box = storage.Container(path)
        vault = Vault.create(box.vault_path)
        vault.add_password(PASSWORD, FAST)
        try:
            with (
                mock.patch.object(storage.paths, "write_private_file", fail_after_writing),
                self.assertRaises(storage._Interrupted),
            ):
                storage.encrypt_existing(path, vault)
        finally:
            vault.lock()
        self.assertEqual(len(list(self.staging(path).iterdir())), 10)
        self.assertTrue(box.vault_path.exists())
        self.assertEqual(storage.recover_interrupted(path), "finished")

    def test_the_copy_is_on_disk_before_its_receipt_is_written(self):
        # #1206 review: no test failed without the sync. A receipt on disk before the volume's data, then a power cut
        # once the finish deleted the staged folder, lost the only complete copy of the profile.
        path = self.plain_profile()
        box = storage.Container(path)
        vault = Vault.create(box.vault_path)
        vault.add_password(PASSWORD, FAST)
        order: list[str] = []
        real_sync, real_write = os.sync, paths.write_private_file

        def sync():
            order.append("sync")
            return real_sync()

        def write(target, *args, **kwargs):
            order.append(f"write {Path(target).name}")
            return real_write(target, *args, **kwargs)

        try:
            with mock.patch.object(storage.os, "sync", sync), mock.patch.object(storage.paths, "write_private_file", write):
                storage.encrypt_existing(path, vault)
        finally:
            vault.lock()
        self.assertIn(f"write {storage.MIGRATED}", order)
        self.assertEqual(order[order.index(f"write {storage.MIGRATED}") - 1], "sync")
        self.assertFalse(self.staging(path).exists())

    def test_a_vault_folder_that_holds_a_volume_but_no_key_file_is_not_used_for_a_protection(self):
        # #1206 review: no test failed without this check. A P.vault that holds an encrypted volume and no key file (a
        # partial restore) passed the key file's check; the protection then stamped it and moved the profile, making
        # the volume failed on its cipher/, and the undo deleted everything in P.vault, that volume with it.
        path = self.plain_profile()
        box = storage.Container(path)
        box.cipher.mkdir(parents=True, mode=0o700)
        (box.cipher / "gocryptfs.conf").write_text("another volume's configuration")
        (box.cipher / "data").write_text("another volume's files")
        vault = Vault.create(box.vault_path)
        vault.add_password(PASSWORD, FAST)
        try:
            with self.assertRaises(storage.StorageError) as ctx:
                storage.encrypt_existing(path, vault)
        finally:
            vault.lock()
        self.assertEqual(ctx.exception.code, "exists")
        self.assertEqual((box.cipher / "gocryptfs.conf").read_text(), "another volume's configuration")
        self.assertEqual((box.cipher / "data").read_text(), "another volume's files")
        self.assertFalse(box.vault_path.exists())
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])
        self.assertFalse(self.staging(path).exists())
        self.assertIsNone(storage._migration_id(path))
        self.assertIsNone(storage._migration_id(box.root))

    # -- #1131: only a P that an interrupted protection can have left is undone over ------------------------------------

    def test_a_folder_of_the_users_beside_a_profile_folder_that_holds_files_is_refused_and_both_kept(self):
        # #1131: a folder of the user's at P.plaintext-migrating that no protection made (left under an unmounted file
        # system, made by a restore, a sync tool or a script) was taken for a protection's staged files. With no marker,
        # the undo deleted P and put that folder in its place: the profile's files were gone for good. A protection never
        # leaves a P that holds files and is no mount beside its staged files (after its rename, P is absent, the volume's
        # empty mount point, or the volume): refused ("staging-refused", the entry named), and both are left as they are.
        # The second case: an older staging folder beside a plain profile restored from a newer backup.
        calls = {
            "the settling itself": lambda path: storage.recover_interrupted(path),
            "the helper's status (the chooser, the Shell's menus, the unlock page)": lambda path: vault_cli.api_request(
                {"op": "status", "path": str(path)}
            ),
            "nulavio run": lambda path: profiles.is_encrypted(profile.Profile(name=path.name, path=path)),
        }
        for case in ("an empty folder of the user's", "an older copy of the profile"):
            for number, (call_name, call) in enumerate(calls.items()):
                with self.subTest(case, call=call_name):
                    path = self.tmp / f"kept-{len(case)}-{number}"
                    path.mkdir(mode=0o700)
                    for index in range(10):
                        (path / f"file{index}.txt").write_text(f"{MARKER} {index}")
                    staging = self.staging(path)
                    staging.mkdir(mode=0o700)
                    if case == "an older copy of the profile":
                        (staging / "file3.txt").write_text("older")
                    before = sorted((p.name, p.read_text()) for p in staging.iterdir())
                    with self.assertRaises(storage.UnsafeStaging) as ctx, contextlib.redirect_stderr(io.StringIO()):
                        call(path)
                    self.assertEqual((ctx.exception.code, ctx.exception.entry), ("staging-refused", staging))
                    self.assertEqual(ctx.exception.what, "a folder, while the profile's own folder holds files")
                    self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])
                    self.assertEqual((path / "file3.txt").read_text(), f"{MARKER} 3")
                    self.assertEqual(sorted((p.name, p.read_text()) for p in staging.iterdir()), before)
                    self.assertFalse(os.path.lexists(storage.Container(path).root))
                    self.assertFalse(path.with_name(path.name + ".migrating.lock").exists())  # the lock is let go

    def test_a_folder_of_the_users_beside_a_file_or_a_link_at_the_profiles_folder_is_refused(self):
        # Nor a file or a link at P: the undo's walk made the folder a link leads to 0700 throughout before its rmtree
        # and rename failed. Refused, and what the link leads to is left as it is. #1192: with a code of its own
        # ("profile-folder-refused"), whose `what` says what P is: moving the staging entry away is no fix for a P that
        # is a file, and for a link it let `nulavio run` open the folder the link leads to.
        for kind, what in (("file", "a file"), ("link to a folder", "a link"), ("link that leads nowhere", "a link")):
            with self.subTest(kind):
                path = self.tmp / f"odd-{kind[:4]}-{len(kind)}"
                elsewhere = self.tmp / f"elsewhere-{kind[:4]}-{len(kind)}"
                if kind == "file":
                    path.write_text(MARKER)
                else:
                    if kind == "link to a folder":
                        elsewhere.mkdir(mode=0o500)
                    path.symlink_to(elsewhere)
                staging = self.staging(path)
                staging.mkdir(mode=0o700)
                with self.assertRaises(storage.UnsafeStaging) as ctx:
                    storage.recover_interrupted(path)
                self.assertEqual(
                    (ctx.exception.code, ctx.exception.entry, ctx.exception.what), ("profile-folder-refused", staging, what)
                )
                self.assertEqual(json.loads(self.helper_status(path)), {"error": "profile-folder-refused"})
                self.assertEqual(path.is_symlink(), kind != "file")
                if kind == "file":
                    self.assertEqual(path.read_text(), MARKER)
                elif kind == "link to a folder":
                    self.assertEqual(stat.S_IMODE(os.stat(elsewhere).st_mode), 0o500)
                self.assertTrue(staging.is_dir())

    def test_a_link_at_the_profiles_folder_to_a_mounted_folder_is_refused_before_the_undo(self):
        # #1189: the mount table names the folder a link at P leads to (_mounts_at_mountpoint resolves P). A gocryptfs
        # volume mounted there from P.vault/cipher was taken for the protection's own, and the undo tried to unmount it
        # at P (fusermount looks up P itself in the mount table, so it refused: "busy" after 15 s). A link at P is no
        # protection's: what is mounted where it leads is refused at once ("storage-failed", the refusal of another
        # file system at P), so a lock request does not go on past it to try that unmount either. No unmount is tried;
        # P.vault, the staged folder, the link and the folder it leads to stay as they were. A real mount at P, a file
        # bind-mounted there included, is still refused as another file system.
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-before-volume").returncode, -signal.SIGKILL)
        box, staging = storage.Container(path), self.staging(path)
        self.assertFalse(os.path.lexists(path))
        key = box.vault_path.read_bytes()
        staged = sorted((p.name, p.read_text()) for p in staging.iterdir())
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        (elsewhere / "kept.txt").write_text(MARKER)
        own = b"fuse.gocryptfs " + escape_mount_field(os.fsencode(str(box.cipher)))
        another = b"fuse.gocryptfs " + escape_mount_field(os.fsencode(str(self.tmp / "other.vault" / "cipher")))
        cases = {  # what is at P, what is mounted, and where
            ("a link", "a volume from this profile's P.vault/cipher"): (elsewhere, own),
            ("a link", "a volume of another encrypted folder"): (elsewhere, another),
            ("a link", "SSHFS"): (elsewhere, b"fuse.sshfs host:/home"),
            ("a file", "a bind mount of a file"): (path, b"ext4 /dev/sda1"),
        }
        calls = {
            "the settling itself": lambda: storage.recover_interrupted(path),
            "the helper's status": lambda: vault_cli.api_request({"op": "status", "path": str(path)}),
            "a lock request": lambda: profiles.lock(profile.Profile(name=path.name, path=path)),
        }
        real_run = subprocess.run
        for (at_p, what), (mounted, fields) in cases.items():
            for call_name, call in calls.items():
                with self.subTest(at_p, mounted=what, call=call_name):
                    # A lock refuses the link itself before looking up any mount (#1459). Recovery and
                    # status still report the mount at the destination (#1189).
                    lock_on_link = at_p == "a link" and call_name == "a lock request"
                    if at_p == "a link":
                        path.symlink_to(elsewhere)
                        words = "is a link to a folder where a file system is mounted"
                    else:
                        path.write_text(MARKER)
                        words = "another file system is mounted at the profile's folder"
                    table = [b"40 35 0:98 / " + mount_field(mounted) + b" rw,nosuid - " + fields + b" rw"]
                    unmounts = []

                    def run(argv, *args, _real=real_run, _unmounts=unmounts, **kwargs):
                        if Path(argv[0]).name.startswith("fusermount"):
                            _unmounts.append(argv)
                            return subprocess.CompletedProcess(argv, 0, b"", b"")
                        return _real(argv, *args, **kwargs)

                    try:
                        with (
                            mock.patch.object(storage, "mountinfo_lines", side_effect=lambda _t=table, **_kw: list(_t)) as mounts,
                            mock.patch.object(storage.subprocess, "run", side_effect=run),
                            contextlib.redirect_stderr(io.StringIO()),
                            self.assertRaises(storage.StorageError) as ctx,
                        ):
                            call()
                        self.assertEqual(ctx.exception.code, "storage-failed")
                        if lock_on_link:
                            mounts.assert_not_called()
                            self.assertEqual(
                                str(ctx.exception), f"profile folder '{path.name}' is a link; nothing was unmounted or changed"
                            )
                        else:
                            self.assertIn(words, str(ctx.exception))
                        self.assertEqual(unmounts, [])
                        self.assertEqual(box.vault_path.read_bytes(), key)
                        self.assertEqual(sorted((p.name, p.read_text()) for p in staging.iterdir()), staged)
                        if at_p == "a link":
                            self.assertEqual(os.readlink(path), str(elsewhere))
                        else:
                            self.assertEqual(path.read_text(), MARKER)
                        self.assertEqual([p.name for p in elsewhere.iterdir()], ["kept.txt"])
                        self.assertEqual(stat.S_IMODE(os.stat(elsewhere).st_mode), 0o700)
                    finally:
                        with contextlib.suppress(FileNotFoundError):
                            os.unlink(path)
        # With nothing mounted where it leads, the link itself is refused, as before (#1192).
        path.symlink_to(elsewhere)
        with self.assertRaises(storage.UnsafeStaging) as ctx:
            storage.recover_interrupted(path)
        self.assertEqual((ctx.exception.code, ctx.exception.what), ("profile-folder-refused", "a link"))
        self.assertEqual(box.vault_path.read_bytes(), key)
        self.assertEqual(sorted((p.name, p.read_text()) for p in staging.iterdir()), staged)

    def test_an_empty_profile_folder_of_another_users_is_not_undone_over(self):
        # #1131 review, round 2: an empty P was taken for the mount point a protection leaves, whoever owned it. The
        # mount point is the launcher user's (Container.init() makes it), so an empty P of another user's (root's, put
        # back by a restore) is no protection's: the undo deleted P.vault and then failed on chmod (PermissionError), the
        # undo half done. Refused before anything is deleted, and P, P.vault and the entry are left as they are.
        path = self.plain_profile()
        os.rename(path, self.staging(path))
        path.mkdir(mode=0o700)
        root = storage.Container(path).root
        root.mkdir(mode=0o700)
        (root / "kept.txt").write_text(MARKER)  # what a key file written before the volume stands for here

        def lstat(target, *args, _real=os.lstat, **kwargs):
            st = _real(target, *args, **kwargs)
            if os.fspath(target) != os.fspath(path):
                return st
            fields = list(st)
            fields[stat.ST_UID] = os.getuid() + 1
            return os.stat_result(fields)

        with mock.patch.object(os, "lstat", lstat), self.assertRaises(storage.UnsafeStaging) as ctx:
            storage.recover_interrupted(path)
        # #1192: its own code, with what P is, as for a file or a link at P.
        self.assertEqual(
            (ctx.exception.code, ctx.exception.entry, ctx.exception.what),
            ("profile-folder-refused", self.staging(path), "a folder of another user's"),
        )
        with mock.patch.object(os, "lstat", lstat):
            self.assertEqual(json.loads(self.helper_status(path)), {"error": "profile-folder-refused"})
        self.assertEqual(list(path.iterdir()), [])
        self.assertEqual((root / "kept.txt").read_text(), MARKER)
        self.assertEqual(sorted(p.name for p in self.staging(path).iterdir()), [f"file{i}.txt" for i in range(10)])

    def test_a_profile_folder_that_cannot_be_listed_is_not_undone_over(self):
        # What cannot be read is never taken for an empty folder: "storage-failed", and both are left as they are.
        path = self.tmp / "unlisted"
        path.mkdir(mode=0o700)
        (path / "file0.txt").write_text(MARKER)
        staging = self.staging(path)
        staging.mkdir(mode=0o700)
        real_scandir = os.scandir

        def scandir(target=".", *args, **kwargs):
            if not isinstance(target, int) and os.fspath(target) == os.fspath(path):
                raise OSError(errno.EIO, "Input/output error", os.fspath(path))
            return real_scandir(target, *args, **kwargs)

        with mock.patch.object(os, "scandir", scandir), self.assertRaises(storage.StorageError) as ctx:
            storage.recover_interrupted(path)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertNotIsInstance(ctx.exception, storage.UnsafeStaging)
        self.assertEqual((path / "file0.txt").read_text(), MARKER)
        self.assertTrue(staging.is_dir())

    def test_the_mount_point_a_protection_leaves_is_still_undone_over(self):
        # The states encrypt_existing() leaves at P after its rename, beside the other stops of this class (P absent:
        # kill-after-rename, kill-before-volume; the volume mounted: kill-mid-copy; its daemon gone: ENOTCONN). Here the
        # volume's mount point once the volume is gone (unmounted by hand, a reboot): an empty folder, 0500. Undone.
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-mid-copy").returncode, -signal.SIGKILL)
        tool = shutil.which("fusermount3") or shutil.which("fusermount") or "fusermount3"  # as storage finds it (review)
        subprocess.run([tool, "-u", str(path)], check=True, capture_output=True)  # by hand, not through storage
        self.assertEqual((list(path.iterdir()), stat.S_IMODE(os.stat(path).st_mode)), ([], 0o500))
        self.assertEqual(storage.recover_interrupted(path), "undone")
        self.assertFalse(os.path.lexists(self.staging(path)))
        self.assertFalse(storage.Container(path).root.exists())
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])

    def test_a_mount_table_that_cannot_be_read_at_the_undo_is_no_reason_to_take_the_copy_for_another_folder(self):
        # #1131 review: the look for the protection's volume read the mount table leniently, so a table that could not be
        # read there (ENOMEM) was taken for nothing at P. With the volume of a copy killed midway at P, the copied files
        # then read as a P that holds files beside a foreign folder: "staging-refused", whose words say to move away the
        # genuine staged copy. Read strictly, it is "storage-failed", and everything is left as it is.
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-mid-copy").returncode, -signal.SIGKILL)
        self.assertEqual(storage.Container(path).mount_kinds(), (True, False))
        table = storage.mounted_paths(strict=True)  # the staging path's own looks read it as it is

        def mountinfo_lines(*, strict=False):
            if strict:
                raise OSError(errno.ENOMEM, "Cannot allocate memory")
            return []  # as paths.mountinfo_lines() reads a table it cannot read, leniently

        def mounted_paths(*, strict=False):
            return table

        patched = mock.patch.multiple(storage, mounted_paths=mounted_paths, mountinfo_lines=mountinfo_lines)
        with patched, self.assertRaises(storage.StorageError) as ctx:
            storage.recover_interrupted(path)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertNotIsInstance(ctx.exception, storage.UnsafeStaging)
        self.assertIn("could not check whether profile 'work' is mounted", str(ctx.exception))
        self.assertEqual(storage.Container(path).mount_kinds(), (True, False))
        self.assertEqual(sorted(p.name for p in self.staging(path).iterdir()), [f"file{i}.txt" for i in range(10)])
        self.assertTrue(storage.Container(path).vault_path.exists())
        self.assertEqual(storage.recover_interrupted(path), "undone")  # with the table read again
        self.assertEqual(sorted(p.name for p in path.iterdir()), [f"file{i}.txt" for i in range(10)])

    def test_a_mount_table_read_that_fails_once_under_an_engine_still_lets_the_watcher_close_the_profile(self):
        # #1131 review, round 3: the strict look of round 1 raised "storage-failed" before the engine's lock was read.
        # On main that read was lenient and the look went on to the engine's "in-use", which a lock request and the
        # lock-on-exit watcher (`closing`) go on past; "storage-failed" stopped them, so the watcher never followed the
        # engine and the volume stayed unlocked once it was gone. A table that cannot be read is said after that lock
        # now: "in-use" under an engine, and still never an undo.
        path = self.plain_profile()
        self.assertEqual(self.interrupt(path, "kill-mid-copy").returncode, -signal.SIGKILL)
        written = path / "session.txt"  # in the volume
        written.write_text("written by the session")
        lock = self.engine_on(path)
        prof = profile.Profile(name="work", path=path)
        real_lines, real_mounted, failed = storage.mountinfo_lines, storage.mounted_paths, []

        def mountinfo_lines(*, strict=False):
            if strict and not failed:  # a passing failure (ENOMEM), at the look for the protection's volume alone
                failed.append(True)
                raise OSError(errno.ENOMEM, "Cannot allocate memory")
            return real_lines(strict=strict)

        def mounted_paths(*, strict=False):  # the staging path's own looks read the table as it is
            with mock.patch.object(storage, "mountinfo_lines", real_lines):
                return real_mounted(strict=strict)

        failing = mock.patch.multiple(storage, mountinfo_lines=mountinfo_lines, mounted_paths=mounted_paths)
        log_lines = []
        with (
            failing,
            mock.patch.object(log, "event", lambda name, **fields: log_lines.append((name, fields))),
            mock.patch.object(profiles, "_covered", return_value=False),  # the settling's look fails, not #1496's before it
        ):
            box = profiles.container(prof, closing=True)
        self.assertEqual(failed, [True])
        self.assertTrue(box.mounted())
        self.assertIn(("vault.migration-not-settled", {"profile": "work", "code": "in-use"}), log_lines)
        self.assert_left(path, written, mounted=True)
        failed.clear()
        with failing, self.assertRaises(storage.EngineOnProfile):
            storage.recover_interrupted(path)
        self.assert_left(path, written, mounted=True)
        lock.unlink()
        failed.clear()
        with failing, self.assertRaises(storage.StorageError) as ctx:
            storage.recover_interrupted(path)  # no engine: the failed read is no undo
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assert_left(path, written, mounted=True)

    def test_the_refusal_of_a_folder_beside_a_profile_that_holds_files_is_said_in_one_line(self):
        # `nulavio run` and `nulavio vault status` name the entry and what it is (#1069), for the person to move it away.
        entry = self.tmp / "work.plaintext-migrating"
        said = vault_cli.staging_refused(entry, "a folder, while the profile's own folder holds files")
        self.assertNotIn("\n", said)
        self.assertIn("is a folder, while the profile's own folder holds files, so it was not recognized as", said)
        self.assertTrue(said.startswith("nothing was deleted: "), said)
        # #1163: "both" promised a profile's folder that may not be there (a link that leads nowhere at the staging path,
        # with no P and no P.vault): everything is left as it is, whatever is there.
        self.assertIn("Nulavio left everything as it is", said)
        self.assertNotIn("both", said)
        # #1131 review, round 2: minimal and safe. The steps (move away and keep, try again) are given only for an entry
        # no protection made; for an interrupted protection the words say to move nothing and point to the docs, with no
        # recipe: retrying, comparing the folders or putting one in place of the other each opened a way to lose the
        # profile's files or P.vault (a stale undo over an older copy, a key file with no volume, #1181). #1163: the
        # launcher knows that nothing is mounted on this entry (a mount is "a mounted file system"), so no unmounting is
        # said, least of all after the move, and "try again" promises no profile that opens.
        quoted = profile.shell_quoted(entry)
        self.assertIn(f"If no protection of this profile was interrupted, move {quoted} away, keep it, and try again. ", said)
        for words in ("mount", "unless", "can be used again", "opens again"):
            self.assertNotIn(words, said)
        interrupted = said[said.index("If one was") :]
        self.assertEqual(
            interrupted,
            'If one was, or you do not know, move nothing and see "An interrupted protection" in Nulavio\'s Vault documentation '
            "(https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection)",
        )
        for words in ("not this profile's files", "place of the other", "which of the two", "can be used again"):
            self.assertNotIn(words, said)

    def test_a_folder_whose_records_match_is_said_as_this_profile_s_with_both_to_keep(self):
        # #1206 review, round 3: a staged folder whose records match this profile's protection, refused because the
        # protected copy cannot be shown to be complete, was said as "not recognized as this profile's files", with a
        # step to move it away, while it may hold the only copy that opens. Its words say what is true and to keep both;
        # an entry that is not recognized keeps its own words.
        entry = self.tmp / "work.plaintext-migrating"
        quoted = profile.shell_quoted(entry)
        docs = (
            'See "An interrupted protection" in Nulavio\'s Vault documentation '
            "(https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection)"
        )
        for what in ("a folder without a matching completion record", "a folder beside an incomplete protected profile"):
            with self.subTest(what):
                exc = storage.UnsafeStaging(what, entry, recognized=True)
                self.assertEqual(exc.code, "staging-unproven")
                said = vault_cli.refusal(exc, "fallback")
                self.assertEqual(said, vault_cli.staging_refused(entry, what, "staging-unproven"))
                self.assertNotIn("\n", said)
                self.assertTrue(said.startswith("nothing was deleted: "), said)
                self.assertIn(f"the records on {quoted} match this profile's interrupted protection", said)
                self.assertIn("could not be shown to be complete, so Nulavio left both as they are", said)
                self.assertIn(f"Keep both folders and move neither: {quoted} may hold the only copy", said)
                self.assertTrue(said.endswith(docs), said)
                for words in ("not recognized", f"move {quoted} away", "If no protection", "try again", "nulavio vault"):
                    self.assertNotIn(words, said)

                out = io.StringIO()
                listed = profile.Profile(name="work", path=self.tmp / "work")
                with (
                    mock.patch.object(vault_cli.profile, "list_profiles", return_value=[listed]),
                    mock.patch.object(vault_cli.profile, "refused_folders", return_value=[]),
                    mock.patch.object(vault_cli.profiles, "status", side_effect=exc),
                    contextlib.redirect_stdout(out),
                ):
                    self.assertEqual(vault_cli.cmd(argparse.Namespace(vault_cmd="status", name=None, path=None, json=False)), 1)
                    self.assertEqual(out.getvalue(), f"{'work':16} {said}\n")
                    out.seek(0)
                    out.truncate()
                    vault_cli.cmd(argparse.Namespace(vault_cmd="status", name=None, path=None, json=True))
                listing = [{"profile": "work", "error": "staging-unproven", "entry": str(entry), "what": what}]
                self.assertEqual(json.loads(out.getvalue()), listing)
        refused = vault_cli.refusal(storage.UnsafeStaging("a link", entry), "fallback")
        self.assertEqual(refused, vault_cli.staging_refused(entry, "a link"))
        self.assertIn("so it was not recognized as this profile's files", refused)

    # -- #1069: the refusal names the entry, for the person to move it away ------------------------------------------

    def test_nulavio_run_and_vault_status_name_the_refused_entry_in_one_line(self):
        # #1069: since #1032 a plain profile with a link that leads nowhere (or a file) at P.plaintext-migrating is
        # refused, and `nulavio run` and `nulavio vault status` said only "the profile's encrypted storage could not be
        # opened or checked": nothing told the person which entry to move away. They say it now, in one line, with the
        # entry as bash reads it back and what it is; the helper answers the code of its own, which the Shell words.
        from nulavio_launcher import cli as launcher_cli

        for kind, what in (("link that leads nowhere", "a link"), ("file", "a file")):
            with self.subTest(kind):
                name = "dangling" if kind.startswith("link") else "filed"
                prof = profile.create(name)
                staging = self.staging(prof.path)
                if kind == "file":
                    staging.write_text("a file a sync tool left")
                else:
                    staging.symlink_to(self.tmp / f"{name}-gone")
                said = vault_cli.staging_refused(staging, what)
                self.assertNotIn("\n", said)
                self.assertIn(f"{profile.shell_quoted(staging)} is {what}", said)
                self.assertIn(f"move {profile.shell_quoted(staging)} away, keep it, and try again", said)

                stderr = io.StringIO()
                with (
                    mock.patch.dict(os.environ, self.fake_engine()),
                    mock.patch.object(launcher_cli, "_run", return_value=0) as run,
                    contextlib.redirect_stderr(stderr),
                ):
                    code = launcher_cli.main(["run", "--profile", name])
                self.assertEqual((code, run.call_count), (1, 0))
                self.assertEqual(stderr.getvalue(), f"nulavio: {said}\n")

                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    code = vault_cli.cmd(argparse.Namespace(vault_cmd="status", name=name, path=None, json=False))
                self.assertEqual((code, stderr.getvalue()), (1, f"nulavio: {said}\n"))

                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    code = vault_cli.cmd(argparse.Namespace(vault_cmd="status", name=None, path=None, json=False))
                self.assertEqual(code, 1)
                self.assertIn(f"{name:16} {said}\n", out.getvalue())

                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    vault_cli.cmd(argparse.Namespace(vault_cmd="status", name=None, path=None, json=True))
                item = next(i for i in json.loads(out.getvalue()) if i["profile"] == name)
                self.assertEqual(item, {"profile": name, "error": "staging-refused", "entry": str(staging), "what": what})

                out = io.StringIO()
                request = io.StringIO(json.dumps({"op": "status", "path": str(prof.path)}))
                with mock.patch.object(sys, "stdin", request), contextlib.redirect_stdout(out):
                    vault_cli._api(argparse.Namespace())
                self.assertEqual(json.loads(out.getvalue()), {"error": "staging-refused"})
                self.assertTrue(os.path.lexists(staging))
                staging.unlink()

    def test_a_file_system_mounted_inside_the_staged_folder_is_named_with_no_step_but_to_move_nothing(self):
        # #991 review: a mount point below P.plaintext-migrating is refused as "storage-failed" (it may be the
        # protection's own folder, whose rename moved the mount along), and `nulavio run` and `nulavio vault status`
        # said only that code's words, "could not be opened or checked", which named neither the entry nor what to do:
        # the profile stayed refused at every use. They name the entry now, in one line, and give no step but to move
        # nothing, the mount included, and see the docs (round 2: "unmount it and try again" would let the "finished"
        # branch delete files the mount had hidden, the recipe the #1131 policy forbids). The code stays "storage-failed", in
        # the helper's answer too; the listing's JSON names the entry beside it, and so does the helper's answer since
        # #1493, so that the Shell can say it in words of its own. A folder whose mounts cannot be checked keeps the
        # code's own words, and the helper answers the code alone for it.
        from nulavio_launcher import cli as launcher_cli

        prof = profile.create("below")
        staging = self.staging(prof.path)
        (staging / "sub").mkdir(parents=True)
        (staging / "sub" / "kept.txt").write_text(MARKER)
        row = b"36 35 0:99 / " + mount_field(staging / "sub") + b" rw,nosuid - fuse.sshfs host:/home rw"

        def first_phone_answer(kind: str) -> dict:
            """The first line of `vault phone-session` (phone_session.main, in this process) for a pairing's or a phone
            unlock's start on this profile: the answer the helper's `phone-pair-start` or `phone-unlock-start` gives."""
            request = io.StringIO(json.dumps({"kind": kind, "path": str(prof.path), "current": "a secret"}))
            read, write = os.pipe()
            with (
                os.fdopen(read) as answer,
                mock.patch.object(sys, "stdin", request),
                mock.patch.object(sys, "stdout", os.fdopen(write, "w")),  # main() closes it after its first line
                mock.patch.object(phone_session, "_serve", return_value=mock.Mock()),
                mock.patch.object(phone_session, "socket_path", return_value=self.tmp / "phone.sock"),
                mock.patch.object(phone_session, "LINGER", 0),
            ):
                self.assertEqual(phone_session.main(), 0)
                return json.loads(answer.readline())

        quoted = profile.shell_quoted(staging)
        said = vault_cli.staging_refused(staging, storage.MOUNTED_INSIDE, "storage-failed")
        self.assertNotIn("\n", said)
        self.assertTrue(said.startswith(f"nothing was deleted: {quoted} has a file system mounted at a folder inside it"))
        step = 'Nulavio left everything as it is. Move nothing, the mount included, and see "An interrupted protection"'
        self.assertIn(step, said)
        self.assertNotIn("unmount", said)
        self.assertNotIn("try again", said)
        self.assertNotIn("If you", said)
        self.assertNotIn("move it away", said)
        self.assertNotIn("nothing was changed", said)

        with self._row_added(row):
            stderr = io.StringIO()
            with (
                mock.patch.dict(os.environ, self.fake_engine()),
                mock.patch.object(launcher_cli, "_run", return_value=0) as run,
                contextlib.redirect_stderr(stderr),
            ):
                code = launcher_cli.main(["run", "--profile", "below"])
            self.assertEqual((code, run.call_count), (1, 0))
            self.assertEqual(stderr.getvalue(), f"nulavio: {said}\n")

            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = vault_cli.cmd(argparse.Namespace(vault_cmd="status", name="below", path=None, json=False))
            self.assertEqual((code, stderr.getvalue()), (1, f"nulavio: {said}\n"))

            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = vault_cli.cmd(argparse.Namespace(vault_cmd="status", name=None, path=None, json=False))
            self.assertEqual(code, 1)
            self.assertIn(f"{'below':16} {said}\n", out.getvalue())

            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                vault_cli.cmd(argparse.Namespace(vault_cmd="status", name=None, path=None, json=True))
            item = next(i for i in json.loads(out.getvalue()) if i["profile"] == "below")
            expected = {"profile": "below", "error": "storage-failed", "entry": str(staging), "what": storage.MOUNTED_INSIDE}
            self.assertEqual(item, expected)

            out = io.StringIO()
            request = io.StringIO(json.dumps({"op": "status", "path": str(prof.path)}))
            with mock.patch.object(sys, "stdin", request), contextlib.redirect_stdout(out):
                vault_cli._api(argparse.Namespace())
            self.assertEqual(
                json.loads(out.getvalue()), {"error": "storage-failed", "entry": str(staging), "what": storage.MOUNTED_INSIDE}
            )

            # #1532: and the hold before an engine starts (`vault hold`, which the helper's `hold-for-engine` starts),
            # which answered the code alone.
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                vault_cli._hold(argparse.Namespace(path=str(prof.path), name=None))
            self.assertEqual(
                json.loads(out.getvalue()), {"error": "storage-failed", "entry": str(staging), "what": storage.MOUNTED_INSIDE}
            )

            # #1544 review: and the phone session's first answer, which the helper's `phone-pair-start` and
            # `phone-unlock-start` pass on as they get it: it settles the profile too (profiles.container) and answered
            # the code alone, so the phone page said what it says for any "storage-failed".
            for kind in ("pair", "unlock"):
                with self.subTest(phone_session=kind):
                    self.assertEqual(
                        first_phone_answer(kind),
                        {"error": "storage-failed", "entry": str(staging), "what": storage.MOUNTED_INSIDE},
                    )
        self.assertEqual((staging / "sub" / "kept.txt").read_text(), MARKER)
        self.assertEqual(sorted(os.listdir(staging)), ["sub"])

        unchecked = storage.UnsafeStaging("a folder whose mounts cannot be checked (OSError)", staging, known=False)
        self.assertFalse(vault_cli.names_entry(unchecked))
        self.assertEqual(vault_cli.refusal(unchecked, "fallback"), vault_cli.MESSAGES["storage-failed"])
        for refused in (unchecked, storage.StorageError("storage-failed", "the profile's folder could not be checked")):
            with self.subTest(refused=str(refused)):
                out = io.StringIO()
                request = io.StringIO(json.dumps({"op": "status", "path": str(prof.path)}))
                with (
                    mock.patch.object(vault_cli, "api_request", side_effect=refused),
                    mock.patch.object(sys, "stdin", request),
                    contextlib.redirect_stdout(out),
                ):
                    vault_cli._api(argparse.Namespace())
                self.assertEqual(json.loads(out.getvalue()), {"error": "storage-failed"})
                out = io.StringIO()
                with (
                    mock.patch.object(profiles, "hold_for_engine", side_effect=refused),
                    contextlib.redirect_stdout(out),
                ):
                    vault_cli._hold(argparse.Namespace(path=str(prof.path), name=None))
                self.assertEqual(json.loads(out.getvalue()), {"error": "storage-failed"})
                for kind in ("pair", "unlock"):
                    with mock.patch.object(phone_session.profiles, "container", side_effect=refused):
                        self.assertEqual(first_phone_answer(kind), {"error": "storage-failed"})

    @unittest.skipUnless(sys.getfilesystemencoding() == "utf-8", "only a UTF-8 file system encoding gives a lone surrogate")
    def test_the_listings_json_names_an_entry_under_a_path_that_is_not_utf8_as_text(self):
        # #1121 review, round 3: with a byte that is not UTF-8 in NULAVIO_HOME, the entry came into the JSON listing as
        # a lone surrogate ("\udcff"), which a parser that wants text refuses, and every other profile of the listing
        # with it; `main` said "storage-failed" there, with no path. It is \xNN now, as `doctor` writes it (#963); the
        # text listing still quotes the real path, as bash reads it back.
        home = Path(os.fsdecode(bytes(self.home) + b"-\xff"))
        with mock.patch.dict(os.environ, {"NULAVIO_HOME": str(home)}):
            prof = profile.create("odd")
            staging = self.staging(prof.path)
            staging.symlink_to(self.tmp / "gone")

            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = vault_cli.cmd(argparse.Namespace(vault_cmd="status", name=None, path=None, json=True))
            listing = json.loads(out.getvalue())
            self.assertEqual(code, 1)
            shown = str(staging).replace(os.fsdecode(b"\xff"), "\\xff")
            self.assertEqual(listing, [{"profile": "odd", "error": "staging-refused", "entry": shown, "what": "a link"}])
            self.assertTrue(paths.is_text(listing[0]["entry"]))

            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                vault_cli.cmd(argparse.Namespace(vault_cmd="status", name=None, path=None, json=False))
            self.assertIn(f"{'odd':16} {vault_cli.staging_refused(staging, 'a link')}\n", out.getvalue())
            self.assertIn("-\\xff/", profile.shell_quoted(staging))

    def test_an_entry_that_cannot_be_looked_up_is_not_said_to_be_moved_away(self):
        # #1069: only an entry that is known not to be a protection's is named for moving away. One whose look-up fails
        # (EIO) may be the protection's own folder: the generic words stay, as the helper's "storage-failed" does.
        from nulavio_launcher import cli as launcher_cli

        prof = profile.create("eio")
        staging = self.staging(prof.path)
        staging.symlink_to(self.tmp / "eio-gone")
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, self.fake_engine()),
            mock.patch.object(launcher_cli, "_run", return_value=0) as run,
            self._failing_lookup(staging),
            contextlib.redirect_stderr(stderr),
        ):
            code = launcher_cli.main(["run", "--profile", "eio"])
        self.assertEqual((code, run.call_count), (1, 0))
        self.assertEqual(stderr.getvalue(), f"nulavio: {vault_cli.MESSAGES['storage-failed']}\n")

    def test_the_refusal_never_says_that_unmounting_alone_is_enough(self):
        # #1121 review: "move it away (or unmount it)" told the person that unmounting a file system mounted there was
        # enough. The folder under it is a folder of the user's, which recover_interrupted() takes for a protection's
        # files: without the marker of a complete copy, the next use deleted P (and P.vault) and put that folder in its
        # place. The words say to unmount it first and then move the entry away and keep it. Nor do they say that nothing
        # was changed: Container.check_root() may have made P.vault 0700 first.
        entry = self.tmp / "work.plaintext-migrating"
        said = vault_cli.staging_refused(entry, "a mounted file system")
        self.assertNotIn("\n", said)
        # #1163: a mount point cannot be renamed while it is mounted (EBUSY), so the words said a step that fails before
        # the one that makes it work ("move it away ... (if something is mounted there, unmount it first)"). The launcher
        # knows this entry is mounted: unmount it first, then move it away, in that order, still only when no protection
        # of this profile was interrupted.
        quoted = profile.shell_quoted(entry)
        self.assertIn(
            f"If no protection of this profile was interrupted, first unmount {quoted}; then move it away, keep it, and "
            "try again. If one was",
            said,
        )
        self.assertLess(said.index("unmount"), said.index("move it away"))
        self.assertNotIn("or unmount it", said)
        self.assertNotIn("nothing was changed", said)

    def test_a_refused_profile_folder_is_named_with_no_step_to_move_the_entry(self):
        # #1192: since #1184 a folder of the user's at P.plaintext-migrating is refused when P itself is a file, a link or
        # an empty folder of another user's, with the words for an entry no protection made: move it away, keep it, and
        # try again. That is no fix there: P still cannot be opened, and through a link at P `nulavio run` then opened
        # the folder it leads to (another profile's). Its own code, whose words name P and what it is, say that moving
        # the entry does not fix it, and say to move nothing and see the docs (leave everything, ask for help).
        entry = self.tmp / "work.plaintext-migrating"
        folder = self.tmp / "work"
        quoted, named = profile.shell_quoted(entry), profile.shell_quoted(folder)
        docs = (
            'see "An interrupted protection" in Nulavio\'s Vault documentation '
            "(https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection)"
        )
        for what in ("a file", "a link", "a folder of another user's"):
            with self.subTest(what):
                exc = storage.UnsafeStaging(what, entry, profile_folder=True)
                self.assertEqual((exc.code, exc.what, exc.entry), ("profile-folder-refused", what, entry))
                said = vault_cli.refusal(exc, "fallback")
                self.assertEqual(said, vault_cli.staging_refused(entry, what, "profile-folder-refused"))
                self.assertNotIn("\n", said)
                self.assertTrue(said.startswith(f"nothing was deleted: the profile's own folder {named} is {what}, "), said)
                self.assertIn(f"which no protection leaves there, so {quoted} beside it was not taken for", said)
                self.assertIn("Nulavio left everything as it is", said)
                self.assertIn(f"Moving {quoted} away does not fix {named}: move nothing, and {docs}", said)
                self.assertTrue(said.endswith(docs), said)
                for words in (f"move {quoted} away", "keep it", "try again", "If no protection", "unmount", "both"):
                    self.assertNotIn(words, said)

                out = io.StringIO()
                listed = profile.Profile(name="work", path=folder)
                with (
                    mock.patch.object(vault_cli.profile, "list_profiles", return_value=[listed]),
                    mock.patch.object(vault_cli.profile, "refused_folders", return_value=[]),
                    mock.patch.object(vault_cli.profiles, "status", side_effect=exc),
                    contextlib.redirect_stdout(out),
                ):
                    self.assertEqual(vault_cli.cmd(argparse.Namespace(vault_cmd="status", name=None, path=None, json=False)), 1)
                    self.assertEqual(out.getvalue(), f"{'work':16} {said}\n")
                    out.seek(0)
                    out.truncate()
                    vault_cli.cmd(argparse.Namespace(vault_cmd="status", name=None, path=None, json=True))
                listing = [{"profile": "work", "error": "profile-folder-refused", "entry": str(entry), "what": what}]
                self.assertEqual(json.loads(out.getvalue()), listing)

    def test_nulavio_run_says_a_refused_profile_folder_in_its_own_words(self):
        # #1192, end to end: a folder of the user's at P.plaintext-migrating beside a file or a link at P, through
        # `nulavio run` (which starts nothing) and `nulavio vault status --path`: the words name P and what it is.
        from nulavio_launcher import cli as launcher_cli

        for kind, what in (("file", "a file"), ("link", "a link")):
            with self.subTest(kind):
                name = f"odd{kind}"
                prof = profile.create(name)
                staging = self.staging(prof.path)
                os.rename(prof.path, staging)
                elsewhere = self.tmp / f"elsewhere-{kind}"
                if kind == "file":
                    prof.path.write_text(MARKER)
                else:
                    elsewhere.mkdir(mode=0o700)
                    (elsewhere / "prefs.js").write_text(MARKER)
                    prof.path.symlink_to(elsewhere)
                said = "nulavio: " + vault_cli.staging_refused(staging, what, "profile-folder-refused")
                stderr = io.StringIO()
                with (
                    mock.patch.dict(os.environ, self.fake_engine()),
                    mock.patch.object(launcher_cli, "_run", return_value=0) as run,
                    contextlib.redirect_stderr(stderr),
                ):
                    code = launcher_cli.main(["run", "--profile", name])
                self.assertEqual((code, run.call_count, stderr.getvalue()), (1, 0, f"{said}\n"))
                if kind == "file":  # --path resolves a link to the folder it leads to, as on main
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr):
                        code = vault_cli.cmd(argparse.Namespace(vault_cmd="status", name=None, path=str(prof.path), json=False))
                    self.assertEqual((code, stderr.getvalue()), (1, f"{said}\n"))
                    self.assertEqual(prof.path.read_text(), MARKER)
                else:
                    self.assertTrue(prof.path.is_symlink())
                    self.assertEqual(sorted(p.name for p in elsewhere.iterdir()), ["prefs.js"])
                self.assertTrue(staging.is_dir())

    def test_nulavio_run_does_not_ask_for_the_password_past_an_entry_refused_beside_the_profile(self):
        # #1121 review: an entry put at P.plaintext-migrating between `nulavio run`'s first look and the keyring's
        # unlock was said, then "asking for the password instead": the password was read, then refused at the same
        # check, and with no terminal the run ended with a second message to unlock in a terminal. Said once now. So is
        # a file system mounted inside the staged folder ("storage-failed", named with its words since the #991 review).
        prof = profile.create("keyed")
        envelope = mock.Mock(method="os-keyring")
        password = mock.Mock(method="password")
        box = mock.Mock()
        box.load_vault.return_value.envelopes.return_value = [envelope, password]
        for refused in (
            storage.UnsafeStaging("a link", self.staging(prof.path)),
            storage.UnsafeStaging(storage.MOUNTED_INSIDE, self.staging(prof.path), known=False),
        ):
            with self.subTest(refused.what):
                stderr = io.StringIO()
                with (
                    mock.patch.object(vault_cli.profiles, "container", return_value=box),
                    mock.patch.object(vault_cli.profiles, "unlock", side_effect=refused) as unlock,
                    mock.patch.object(vault_cli, "keyring"),
                    mock.patch.object(vault_cli, "read_secret") as read_secret,
                    contextlib.redirect_stderr(stderr),
                    self.assertRaises(storage.UnsafeStaging) as ctx,
                ):
                    vault_cli.unlock_for_run(prof)
                self.assertIs(ctx.exception, refused)
                self.assertEqual((unlock.call_count, read_secret.call_count, stderr.getvalue()), (1, 0, ""))

    def test_nulavio_run_does_not_ask_for_the_password_past_an_unlock_left_unlocked(self):
        # #1570 review: a keyring unlock whose failed check left the volume mounted (a refused clean-up) was said, then
        # "asking for the password instead": a password cannot pass that check, and its own try, refused before any
        # check with the volume still there, ended with words that said nothing was changed. Raised as it is now.
        prof = profile.create("keyed-left")
        box = mock.Mock()
        box.load_vault.return_value.envelopes.return_value = [mock.Mock(method="os-keyring"), mock.Mock(method="password")]
        for left_open in (True, False):
            with self.subTest(left_open=left_open):
                refused = storage.StorageError("rollback", "vault.json is older than the profile it protects")
                refused.left_open = left_open
                stderr = io.StringIO()
                with (
                    mock.patch.object(vault_cli.profiles, "container", return_value=box),
                    mock.patch.object(vault_cli.profiles, "unlock", side_effect=[refused, "unlocked"]) as unlock,
                    mock.patch.object(vault_cli, "keyring"),
                    mock.patch.object(vault_cli, "read_secret", return_value="secret") as read_secret,
                    contextlib.redirect_stderr(stderr),
                ):
                    if left_open:
                        with self.assertRaises(storage.StorageError) as ctx:
                            vault_cli.unlock_for_run(prof)
                        self.assertIs(ctx.exception, refused)
                        self.assertEqual((unlock.call_count, read_secret.call_count, stderr.getvalue()), (1, 0, ""))
                    else:  # the usual failed check still falls back to the password, as before
                        self.assertEqual(vault_cli.unlock_for_run(prof), "unlocked")
                        self.assertEqual((unlock.call_count, read_secret.call_count), (2, 1))
                        self.assertIn("asking for the password instead", stderr.getvalue())


INTERRUPTED_REKEY = """
import os, signal, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from nulavio_launcher import profile
from nulavio_launcher.vault import profiles, storage
path, how, password = Path(sys.argv[2]), sys.argv[3], sys.argv[4]
stop = lambda: os.kill(os.getpid(), signal.SIGTERM if how.startswith("term") else signal.SIGKILL)
real_copy, real_finish, real_rename, real_replace = storage._copy_checked, storage._rekey_finish, os.rename, os.replace
calls = {"rename": 0, "replace": 0}
def copy(source, target):
    real_copy(source, target)
    if how in ("kill-mid-copy", "term-mid-copy"):
        stop()
def finish(box):
    if how == "kill-before-switch":
        stop()
    real_finish(box)
def rename(a, b, *args, **kwargs):
    real_rename(a, b, *args, **kwargs)
    if str(b).endswith(("cipher.old", "cipher")):
        calls["rename"] += 1
        if how == f"kill-after-rename-{calls['rename']}":
            stop()
def replace(a, b, *args, **kwargs):
    real_replace(a, b, *args, **kwargs)
    if "rekey" in str(a) and "rekey" not in str(b):  # into place, not the new key file's own save
        calls["replace"] += 1
        if how == f"kill-after-key-file-{calls['replace']}":
            stop()
storage._copy_checked, storage._rekey_finish = copy, finish
storage.os.rename, storage.os.replace = rename, replace
profiles.rekey(profile.Profile(name=path.name, path=path), current=password)
"""


class MemoryKeyring:
    """The system keyring, in memory: what the launcher's Keyring gives, without a program to run."""

    def __init__(self):
        self.items: dict[tuple, bytes] = {}

    def available(self) -> bool:
        return True

    def store(self, label: str, attributes: dict[str, str], value) -> None:
        self.items[tuple(sorted(attributes.items()))] = bytes(value)

    def lookup(self, attributes: dict[str, str]) -> bytearray | None:
        found = self.items.get(tuple(sorted(attributes.items())))
        return None if found is None else bytearray(found)

    def clear(self, attributes: dict[str, str]) -> None:
        self.items.pop(tuple(sorted(attributes.items())), None)


class MigrationLockTest(unittest.TestCase):
    """#434: the lock between two protections of one profile is on a file that is removed when it is released.

    Three runs: one holds the lock, one waits for it, one starts when the first ends. The one that waited got
    its lock on the removed file, and the one that started made the file anew and locked that: both went on.
    That is harmless when the first run succeeded (both see its key file and stop), and not when it failed and
    was undone: then both protect the profile at once, which is what the lock is there to rule out (#433).
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nv-lock-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = self.tmp / "work"
        self.name = self.tmp / "work.migrating.lock"

    def holds_the_named_file(self, fd: int) -> bool:
        try:
            named = os.stat(self.name)
        except FileNotFoundError:
            return False
        held = os.fstat(fd)
        return (named.st_dev, named.st_ino) == (held.st_dev, held.st_ino)

    def test_a_run_that_waited_and_a_run_that_starts_then_never_both_hold_the_lock(self):
        first = storage._migration_lock(self.path, wait=True)
        self.assertTrue(self.holds_the_named_file(first))
        got: list[int | None] = []
        asked: list[int] = []
        waiting = threading.Event()
        real = storage.fcntl.flock

        def flock(fd, how):
            if threading.current_thread() is second:
                asked.append(fd)
                waiting.set()  # its file is open: from here on it waits on the file the first run holds
            return real(fd, how)

        second = threading.Thread(target=lambda: got.append(storage._migration_lock(self.path, wait=True)))
        with mock.patch.object(storage.fcntl, "flock", flock):
            second.start()
            self.assertTrue(waiting.wait(10))
            storage._release(self.path, first)  # the first run ends: its lock file is removed, then let go
            second.join(10)
            self.assertFalse(second.is_alive())
        self.assertTrue(self.holds_the_named_file(got[0]), "the run that waited holds a file the name does not point to")
        # A third run, starting now, finds the lock taken (as recover_interrupted asks: without waiting).
        self.assertIsNone(storage._migration_lock(self.path, wait=False))
        # And the run that waited really waited on the first run's file, then asked for the new one: otherwise
        # this test would pass without having met the case.
        self.assertEqual(len(asked), 2)
        storage._release(self.path, got[0])
        self.assertFalse(self.name.exists())
        third = storage._migration_lock(self.path, wait=False)
        self.assertIsNotNone(third)
        self.assertTrue(self.holds_the_named_file(third))
        storage._release(self.path, third)
        self.assertFalse(self.name.exists())

    def test_a_lock_that_is_refused_leaves_the_holders_file_alone(self):
        first = storage._migration_lock(self.path, wait=True)
        self.assertIsNone(storage._migration_lock(self.path, wait=False))
        self.assertTrue(self.holds_the_named_file(first))
        storage._release(self.path, first)
        self.assertFalse(self.name.exists())


class RekeyTest(StorageCase):
    """ADR 0015 (#204): a new key for a profile's volume. After it, a key file kept from before opens
    nothing, with any secret; before it, a removed secret still opens the files with that key file (R70)."""

    LEAKED = "leaked password 9"

    def profile_with_files(self, keyring: Keyring | None = None) -> tuple[profile.Profile, str]:
        prof, code = self.encrypted_profile(keyring=keyring)
        profiles.unlock(prof, password=PASSWORD).lock()
        (prof.path / "places.sqlite").write_bytes(os.urandom(300_000))
        (prof.path / "storage" / "default").mkdir(parents=True)
        (prof.path / "storage" / "default" / "site.txt").write_text(MARKER)
        os.symlink("places.sqlite", prof.path / "link")
        profiles.lock(prof)
        return prof, code

    def files(self, prof: profile.Profile, **how) -> dict:
        """The profile's files as an unlock with `how` shows them (without the launcher's own record)."""
        profiles.unlock(prof, **how).lock()
        try:
            return {
                str(p.relative_to(prof.path)): (os.readlink(p) if p.is_symlink() else p.read_bytes())
                for p in sorted(prof.path.rglob("*"))
                if (p.is_file() or p.is_symlink()) and storage.STATE_DIR not in p.parts
            }
        finally:
            profiles.lock(prof)

    def api(self, prof: profile.Profile, op: str, **fields) -> dict:
        return vault_cli.api_request({"op": op, "path": str(prof.path), **fields})

    def kept(self, prof: profile.Profile) -> dict:
        """What someone who kept "the key file" has: the small files next to the encrypted ones."""
        box = profiles.container(prof)
        return {"vault.json": box.vault_path.read_bytes(), "gocryptfs.conf": (box.cipher / "gocryptfs.conf").read_bytes()}

    def test_removing_what_a_new_key_left_deletes_nothing_through_a_file_system_mounted_there(self):
        # #991: undoing a new key (_rekey_remove_staging, rekey/cipher) and finishing one (_rekey_finish, cipher.old)
        # made every folder there writable by path and deleted it with shutil.rmtree, through a file system mounted in
        # it. They delete through handles now (_remove_tree) and stop at that mount ("busy", which recover_rekey()
        # leaves for the next time), with the mount and its files kept.
        cases = {
            "undo": (lambda box: box.root / storage.REKEY / "cipher", storage._rekey_remove_staging),
            "finish": (lambda box: box.root / "cipher.old", storage._rekey_finish),
        }
        for number, (name, (folder, step)) in enumerate(cases.items()):
            with self.subTest(name):
                box, _vault = self.new_container(f"rekey-left-{number}")
                where = folder(box) / "sub"
                where.mkdir(parents=True)
                kept = self.mount_other(where, f"rekey-other-{number}")
                locked = kept.parent / "locked"
                locked.mkdir()
                (locked / "inside.txt").write_text(MARKER)
                os.chmod(locked, 0o500)
                with self.assertRaises(storage.StorageError) as ctx:
                    step(box)
                self.assertEqual(ctx.exception.code, "busy", str(ctx.exception))
                self.assertIn(os.path.realpath(where), storage.mounted_paths())
                self.assertEqual(kept.read_text(), MARKER)
                self.assertEqual(mode(locked), 0o500)
                self.assertEqual((locked / "inside.txt").read_text(), MARKER)
                self.assertTrue(box.exists())
                unmount_under(where, storage.mounted_paths())
                step(box)  # once it is gone, the folder is removed
                self.assertFalse(folder(box).exists())

    def reads_the_files(self, prof: profile.Profile, kept: dict, secret: str, *, their_conf: bool) -> bool:
        """Whether `kept` and `secret` read the profile's files as they are now, outside Nulavio (gocryptfs alone)."""
        work = Path(tempfile.mkdtemp(prefix="outside-", dir=self.tmp))
        (work / "vault.json").write_bytes(kept["vault.json"])
        vault = Vault.load(work / "vault.json")
        vault.unlock_password(secret)
        password = storage.storage_password(vault)
        vault.lock()
        cipher = work / "cipher"
        shutil.copytree(profiles.container(prof).cipher, cipher, symlinks=True)  # the encrypted files as they are now
        if their_conf:
            (cipher / "gocryptfs.conf").unlink()  # read-only, as gocryptfs makes it
            (cipher / "gocryptfs.conf").write_bytes(kept["gocryptfs.conf"])
        (work / "mnt").mkdir()
        # Not pipes for the output: the mounting daemon inherits them and would keep them open.
        mounted = subprocess.run(
            ["gocryptfs", "-q", "-nosyslog", str(cipher), str(work / "mnt")],
            input=(password + "\n").encode(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
        )
        if mounted.returncode != 0:
            return False
        try:
            return contains(work / "mnt", MARKER.encode())
        except OSError:
            return False
        finally:
            subprocess.run(["fusermount3", "-u", "-z", str(work / "mnt")], check=False, capture_output=True)

    def remove_a_leaked_password(self, prof: profile.Profile) -> dict:
        """A second password added and removed again; returns what was kept from while it was valid."""
        self.api(prof, "add-password", current=PASSWORD, password=self.LEAKED)
        kept = self.kept(prof)
        leaked = next(
            m["id"] for m in profiles.status(prof)["methods"] if m["method"] == "password" and m["id"] != self.first_password
        )
        self.api(prof, "remove-method", current=PASSWORD, envelope=leaked)
        return kept

    def setUp(self):
        super().setUp()
        self.prof, self.code = self.profile_with_files()
        self.first_password = next(m["id"] for m in profiles.status(self.prof)["methods"] if m["method"] == "password")
        self.before = self.files(self.prof, password=PASSWORD)

    def test_after_a_new_key_the_old_key_file_and_secret_open_nothing(self):
        prof = self.prof
        self.assertEqual(profiles.status(prof)["key"]["last_removal"], None)
        kept = self.remove_a_leaked_password(prof)
        key = profiles.status(prof)["key"]
        self.assertTrue(key["tracked"] and key["last_removal"], key)
        # The limit this closes (R70): the removed password still reads the files with the key file from before.
        self.assertTrue(self.reads_the_files(prof, kept, self.LEAKED, their_conf=False))
        result = self.api(prof, "rekey", current=PASSWORD)
        self.assertEqual(result["done"], True)
        self.assertEqual([m["method"] for m in result["carried"]], ["password"])
        self.assertEqual([m["method"] for m in result["dropped"]], ["recovery-code"])
        # Now neither that key file nor it together with the volume's own key file of then reads anything.
        self.assertFalse(self.reads_the_files(prof, kept, self.LEAKED, their_conf=False))
        self.assertFalse(self.reads_the_files(prof, kept, self.LEAKED, their_conf=True))
        self.assertFalse(self.reads_the_files(prof, kept, PASSWORD, their_conf=True))  # nor a secret that is still valid
        # Put back in place, the key file from before opens nothing through Nulavio either.
        box = profiles.container(prof)
        current = box.vault_path.read_bytes()
        for name in ("vault.json", "vault.json.bak"):
            (box.root / name).write_bytes(kept["vault.json"])
        for secret in (self.LEAKED, PASSWORD):
            with self.assertRaises(VaultError) as ctx:
                profiles.unlock(prof, password=secret)
            self.assertEqual(ctx.exception.code, "wrong-key")
            self.assertFalse(box.mounted())
        for name in ("vault.json", "vault.json.bak"):
            (box.root / name).write_bytes(current)
        # The profile itself: every file as it was, opened by the password that was typed; the code is gone.
        self.assertEqual(self.files(prof, password=PASSWORD), self.before)
        with self.assertRaises(VaultError) as ctx:
            profiles.unlock(prof, recovery_code=self.code)
        self.assertEqual(ctx.exception.code, "no-such-method")
        after = profiles.status(prof)
        self.assertEqual([m["method"] for m in after["methods"]], ["password"])
        self.assertEqual(after["key"]["last_removal"], None)
        self.assertFalse((box.root / storage.REKEY).exists() or (box.root / "cipher.old").exists())
        # Its record inside the new volume is the new key file's: the next unlock checks it and passes.
        profiles.unlock(prof, password=PASSWORD).lock()
        state = json.loads(box.state_path.read_text())
        self.assertEqual(state["generation"], json.loads(box.vault_path.read_text())["generation"])
        profiles.lock(prof)
        # A first recovery code is made the usual way afterwards.
        new_code = self.api(prof, "new-recovery-code", current=PASSWORD)["recovery_code"]
        self.assertEqual(self.api(prof, "confirm-recovery-code", current=new_code), {"done": True})

    def test_the_recovery_code_typed_is_the_one_carried(self):
        result = self.api(self.prof, "rekey", current=self.code)
        self.assertEqual([m["method"] for m in result["carried"]], ["recovery-code"])
        self.assertEqual([m["method"] for m in result["dropped"]], ["password"])
        self.assertEqual(self.files(self.prof, recovery_code=self.code), self.before)
        with self.assertRaises(VaultError):
            profiles.unlock(self.prof, password=PASSWORD)

    def test_this_computers_login_is_carried_with_a_new_keyring_key(self):
        keyring = MemoryKeyring()
        with mock.patch.object(vault_cli, "keyring", return_value=keyring):
            self.api(self.prof, "add-keyring", current=PASSWORD)
            before = dict(keyring.items)
            result = self.api(self.prof, "rekey", current=PASSWORD)
            self.assertEqual(sorted(m["method"] for m in result["carried"]), ["os-keyring", "password"])
            self.assertEqual(len(keyring.items), 1)  # the key of before is gone from the keyring: it wraps nothing now
            self.assertFalse(set(keyring.items) & set(before))
            self.assertEqual(self.files(self.prof, keyring=keyring), self.before)

    def test_refused_before_anything_changes(self):
        prof, box = self.prof, profiles.container(self.prof)
        untouched = lambda: (box.vault_path.read_bytes(), sorted(p.name for p in box.root.iterdir()))  # noqa: E731
        was = untouched()
        cases = {"wrong-secret": {"current": "not the password"}, "no-space": {"current": PASSWORD}}
        for code, fields in cases.items():
            enough = code != "no-space"
            space = {"size": 1, "free": 0, "enough": enough}
            with self.subTest(code=code), mock.patch.object(storage, "rekey_space", return_value=space):
                with self.assertRaises(VaultError) as ctx:
                    self.api(prof, "rekey", **fields)
                self.assertEqual(ctx.exception.code, code)
                self.assertEqual(untouched(), was)
        profiles.unlock(prof, password=PASSWORD).lock()  # open: its files are in use
        with self.assertRaises(VaultError) as ctx:
            self.api(prof, "rekey", current=PASSWORD)
        self.assertEqual(ctx.exception.code, "unlocked")
        profiles.lock(prof)
        self.assertEqual(untouched()[0], was[0])
        check = self.api(prof, "rekey-check")
        self.assertTrue(check["enough"] and check["locked"] and not check["running"], check)
        self.assertGreater(check["size"], 300_000)

    def test_a_record_larger_than_any_nulavio_writes_is_refused_before_anything_changes(self):
        # #1079: a new key read the old volume's record whole (Container._refuse_older with no bound). A record over
        # RECORD_READ_LIMIT is refused now ("storage-failed", with a message), and what the new key made is removed.
        prof, box = self.prof, profiles.container(self.prof)
        profiles.unlock(prof, password=PASSWORD).lock()
        record = prof.path / storage.STATE_DIR / "state.json"
        record.write_text(" " * (1 << 20) + record.read_text())  # valid JSON, in step with the key file
        profiles.lock(prof)
        key_file = box.vault_path.read_bytes()
        with self.assertRaises(VaultError) as ctx:
            self.api(prof, "rekey", current=PASSWORD)
        too_large = ("storage-failed", "the record is larger than any Nulavio writes")
        self.assertEqual((ctx.exception.code, str(ctx.exception)), too_large)
        self.assertEqual(box.vault_path.read_bytes(), key_file)
        self.assertFalse((box.root / storage.REKEY).exists())
        self.assertFalse(any(m.startswith(str(box.root)) for m in storage.mounted_paths()), "a volume stayed mounted")

    def interrupt(self, how: str) -> subprocess.CompletedProcess:
        script = self.tmp / "rekey.py"
        script.write_text(INTERRUPTED_REKEY)
        args = [sys.executable, str(script), str(ROOT / "launcher"), str(self.prof.path), how, PASSWORD]
        return subprocess.run(args, capture_output=True, text=True, timeout=120)

    def assert_as_before(self) -> None:
        box = storage.Container(self.prof.path)
        self.assertEqual(sorted(m["method"] for m in profiles.status(self.prof)["methods"]), ["password", "recovery-code"])
        self.assertFalse((box.root / storage.REKEY).exists())
        self.assertFalse(any(m.startswith(str(box.root)) for m in storage.mounted_paths()), "a volume stayed mounted")
        self.assertEqual(self.files(self.prof, password=PASSWORD), self.before)
        self.assertEqual(self.files(self.prof, recovery_code=self.code), self.before)

    def test_an_interruption_before_the_copy_is_whole_is_undone(self):
        box = storage.Container(self.prof.path)
        # Stopped (SIGTERM, a closed terminal): cleaned up at once, before anything looks at the profile again.
        self.assertNotEqual(self.interrupt("term-mid-copy").returncode, 0)
        self.assertFalse((box.root / storage.REKEY).exists())
        self.assertFalse(any(m.startswith(str(box.root)) for m in storage.mounted_paths()), "a volume stayed mounted")
        self.assert_as_before()
        # Killed: what it left (the staging directory, two mounted volumes) is undone by the next use of the profile.
        self.assertEqual(self.interrupt("kill-mid-copy").returncode, -signal.SIGKILL)
        self.assertTrue((box.root / storage.REKEY).exists())
        self.assert_as_before()

    def test_an_interruption_after_the_copy_is_whole_is_finished(self):
        box = storage.Container(self.prof.path)
        for how in (
            "kill-before-switch",
            "kill-after-rename-1",
            "kill-after-rename-2",
            "kill-after-key-file-1",
            "kill-after-key-file-2",
        ):
            with self.subTest(how=how):
                self.assertEqual(self.interrupt(how).returncode, -signal.SIGKILL)
                self.assertTrue((box.root / storage.REKEY / storage.REKEY_COMPLETE).exists())
                status = profiles.status(self.prof)  # any use of the profile finishes it
                self.assertEqual([m["method"] for m in status["methods"]], ["password"])
                self.assertFalse((box.root / storage.REKEY).exists() or (box.root / "cipher.old").exists())
                self.assertEqual(self.files(self.prof, password=PASSWORD), self.before)
                with self.assertRaises(VaultError):
                    profiles.unlock(self.prof, recovery_code=self.code)
                # For the next round: a recovery code again, as the page makes one right after.
                self.code = self.api(self.prof, "new-recovery-code", current=PASSWORD)["recovery_code"]
                self.api(self.prof, "confirm-recovery-code", current=self.code)

    def test_the_command_line_says_what_a_removal_leaves_and_what_the_new_key_did(self):
        self.api(self.prof, "add-password", current=PASSWORD, password=self.LEAKED)
        leaked = next(
            m["id"] for m in profiles.status(self.prof)["methods"] if m["method"] == "password" and m["id"] != self.first_password
        )
        removed = self.nulavio(
            "vault", "remove-method", "--path", str(self.prof.path), leaked, "--password-stdin", stdin=PASSWORD + "\n"
        )
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertIn("nulavio vault rekey", removed.stdout)
        listed = self.nulavio("vault", "status", "--path", str(self.prof.path))
        self.assertIn("a method was removed or replaced on", listed.stdout)
        done = self.nulavio("vault", "rekey", "--path", str(self.prof.path), "--password-stdin", stdin=PASSWORD + "\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("has a new key. Still opens it: password.", done.stdout)
        self.assertIn("No longer opens it: recovery code.", done.stdout)
        self.assertIn("vault new-recovery-code", done.stdout)
        self.assertNotIn("a method was removed", self.nulavio("vault", "status", "--path", str(self.prof.path)).stdout)
        self.assertNotIn(PASSWORD, done.stdout + done.stderr)
        self.assertEqual(self.files(self.prof, password=PASSWORD), self.before)

    # -- review of #275 ------------------------------------------------------------------------------

    def test_a_volume_detached_during_the_copy_is_still_the_one_copied(self):
        # The copy went by the mount points' paths: with the old volume detached under it, it "copied" the empty
        # directory beneath, the two empty listings matched, and the old volume was deleted. Every file was lost.
        box, real = profiles.container(self.prof), storage._copy_checked
        tool = shutil.which("fusermount3") or "fusermount"

        def detached(source, target):
            for name in ("old", "new"):
                subprocess.run([tool, "-u", "-z", str(box.root / storage.REKEY / name)], check=True, capture_output=True)
            real(source, target)

        with mock.patch.object(storage, "_copy_checked", detached):
            self.assertEqual(self.api(self.prof, "rekey", current=PASSWORD)["done"], True)
        self.assertFalse((box.root / storage.REKEY).exists())
        self.assertEqual(self.files(self.prof, password=PASSWORD), self.before)

    def test_a_volume_without_its_record_is_not_copied(self):
        # What is mounted where the old volume should be is checked to be the profile's: an empty directory is not.
        with mock.patch.object(storage, "_listing", return_value={}), self.assertRaises(VaultError) as ctx:
            self.api(self.prof, "rekey", current=PASSWORD)
        self.assertEqual(ctx.exception.code, "copy-mismatch")
        self.assert_as_before()

    def test_an_unlock_that_waited_does_not_open_the_old_volume_under_a_new_key_about_to_take_its_place(self):
        # An unlock that read the key file, then waited for the state lock while a new key was made and killed
        # after its copy was whole: it mounted the old volume, and the next use of the profile "finished" the
        # new key under it, deleting the encrypted files of the profile that was open.
        box = profiles.container(self.prof)
        waiting = box.load_vault()
        waiting.unlock_password(PASSWORD)
        self.assertEqual(self.interrupt("kill-before-switch").returncode, -signal.SIGKILL)
        with self.assertRaises(VaultError) as ctx:
            box.mount(waiting)  # as that unlock, once it has the lock
        waiting.lock()
        self.assertEqual(ctx.exception.code, "changed")
        self.assertFalse(box.mounted())
        self.assertFalse((box.root / storage.REKEY).exists())  # finished first, under the same lock
        self.assertEqual(self.files(self.prof, password=PASSWORD), self.before)

    def test_a_new_key_is_not_put_in_place_under_a_mounted_volume(self):
        box = profiles.container(self.prof)
        vault = box.load_vault()
        vault.unlock_password(PASSWORD)
        password = storage.storage_password(vault)
        vault.lock()
        self.assertEqual(self.interrupt("kill-before-switch").returncode, -signal.SIGKILL)
        # The old volume mounted by something that did not settle the new key first (an older launcher).
        os.chmod(self.prof.path, 0o700)
        box._gocryptfs(["-q", "-nosyslog", str(box.cipher), str(self.prof.path)], password)
        self.assertIsNone(storage.recover_rekey(self.prof.path))
        self.assertTrue((box.root / storage.REKEY / storage.REKEY_COMPLETE).exists())
        self.assertEqual((self.prof.path / "storage" / "default" / "site.txt").read_text(), MARKER)  # still there, still readable
        box.unmount()
        self.assertEqual(storage.recover_rekey(self.prof.path), "finished")
        self.assertEqual(self.files(self.prof, password=PASSWORD), self.before)

    def test_a_new_key_at_its_marker_is_left_while_the_profiles_folder_is_a_link_loop(self):
        # #1071: every launcher path on a protected profile settles an interrupted new key first (container() ->
        # recover_rekey()). At its last stage it asks whether the volume is in use, which resolved P leniently: with P
        # a link loop, Python 3.11 and 3.12 raised RuntimeError through every caller (a traceback for `nulavio vault
        # lock`, the end of a supervised run, the helper's lock and `nulavio run`), and from 3.13 the new key was put
        # in place through the loop. It is left for the next time now, on every Python: each caller gives its own one
        # line (storage-failed, or the run's "could not check the folder"), P.vault and the marker stay as they are,
        # and once P is put right the next use finishes it.
        from nulavio_launcher import cli as launcher_cli

        box = storage.Container(self.prof.path)
        self.assertEqual(self.interrupt("kill-before-switch").returncode, -signal.SIGKILL)
        os.chmod(self.prof.path, 0o700)
        self.prof.path.rmdir()
        self.prof.path.symlink_to(self.prof.path.name)  # P -> P
        staging = box.root / storage.REKEY

        def left() -> tuple:
            names = sorted(p.name for p in box.root.iterdir()), sorted(p.name for p in staging.iterdir())
            return *names, box.vault_path.read_bytes()

        was = left()
        self.assertIn(storage.REKEY_COMPLETE, was[1])
        real_resolve = Path.resolve

        def resolve(path, *args, **kwargs):  # as Python 3.11 and 3.12 resolve a link loop, strictly or not
            if path == self.prof.path:
                raise RuntimeError(f"Symlink loop from {str(path)!r}")
            return real_resolve(path, *args, **kwargs)

        def python(which: str):
            if which == "this one":
                return contextlib.nullcontext()
            return mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve)

        requests = {
            "nulavio vault lock": lambda: profiles.lock(self.prof),
            "the end of a supervised run": lambda: profiles.lock(self.prof, after_exit=True),
            "the helper's lock": lambda: vault_cli.api_request({"op": "lock", "path": str(self.prof.path)}),
        }
        for which in ("this one", "3.11 and 3.12"):
            for name, request in requests.items():
                with self.subTest(python=which, caller=name):
                    with python(which), self.assertRaises(VaultError) as ctx:
                        request()
                    self.assertEqual(ctx.exception.code, "storage-failed")
                    # The lock detects the link before looking for a mount or attempting recovery (#1459).
                    self.assertEqual(
                        str(ctx.exception), f"profile folder '{self.prof.name}' is a link; nothing was unmounted or changed"
                    )
                    self.assertEqual(left(), was)
            with self.subTest(python=which, caller="nulavio run"):
                stderr, stdout = io.StringIO(), io.StringIO()
                with (
                    python(which),
                    mock.patch.dict(os.environ, self.fake_engine()),
                    mock.patch.object(sys, "stdin", io.StringIO(PASSWORD + "\n")),
                    contextlib.redirect_stderr(stderr),
                    contextlib.redirect_stdout(stdout),
                ):
                    code = launcher_cli.main(["run", "--profile", self.prof.name, "--password-stdin", "--engine-output"])
                self.assertEqual((code, stdout.getvalue()), (1, ""))
                message = stderr.getvalue().strip().splitlines()
                self.assertEqual(len(message), 1, message)
                self.assertIn("could not check the folder", message[0])
                self.assertEqual(left(), was)
        done = self.nulavio("vault", "lock", self.prof.name)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(len(done.stderr.strip().splitlines()), 1, done.stderr)
        self.assertEqual(left(), was)
        # P put right (the empty folder of a locked profile): the next use finishes the new key.
        self.prof.path.unlink()
        self.prof.path.mkdir(mode=storage.LOCKED_MODE)
        self.assertEqual(storage.recover_rekey(self.prof.path), "finished")
        self.assertFalse(staging.exists())
        self.assertEqual(self.files(self.prof, password=PASSWORD), self.before)

    def test_a_switch_that_fails_says_the_new_key_was_made_and_is_finished_next_time(self):
        # After the copy is marked whole nothing is undone: the answer is not "nothing was changed".
        box = profiles.container(self.prof)
        failing = mock.patch.object(storage, "_rekey_finish", side_effect=OSError(5, "Input/output error"))
        with failing, self.assertRaises(VaultError) as ctx:
            self.api(self.prof, "rekey", current=PASSWORD)
        self.assertEqual(ctx.exception.code, "rekey-unfinished")
        self.assertTrue((box.root / storage.REKEY / storage.REKEY_COMPLETE).exists())
        self.assertEqual([m["method"] for m in profiles.status(self.prof)["methods"]], ["password"])  # finished by this use
        self.assertFalse((box.root / storage.REKEY).exists())
        self.assertEqual(self.files(self.prof, password=PASSWORD), self.before)

    def test_what_an_undone_new_key_left_does_not_stop_the_profile(self):
        # Something in rekey/ that cannot be removed (here: a file where a mount point was) with no marker: the
        # profile is untouched by it and keeps working; it is removed once it can be.
        box = profiles.container(self.prof)
        left = box.root / storage.REKEY / "new"
        left.mkdir(parents=True)
        (left / "left-behind").write_text("x")
        self.assertIsNone(storage.recover_rekey(self.prof.path))
        self.assertEqual(sorted(m["method"] for m in profiles.status(self.prof)["methods"]), ["password", "recovery-code"])
        self.assertEqual(self.files(self.prof, password=PASSWORD), self.before)
        (left / "left-behind").unlink()
        self.assertEqual(storage.recover_rekey(self.prof.path), "undone")
        self.assert_as_before()

    def test_the_method_that_was_typed_is_carried_or_nothing_changes(self):
        # With this computer's login also on the profile, a failure to wrap the typed password again used to
        # save a profile that the secret just typed no longer opened.
        keyring = MemoryKeyring()
        real = Vault.add_password

        def add_password(vault, password, *args, **kwargs):
            if "rekey" in str(vault.path):
                raise VaultError("damaged-envelope")
            return real(vault, password, *args, **kwargs)

        with mock.patch.object(vault_cli, "keyring", return_value=keyring):
            self.api(self.prof, "add-keyring", current=PASSWORD)
            before = dict(keyring.items)
            with mock.patch.object(Vault, "add_password", add_password), self.assertRaises(VaultError) as ctx:
                self.api(self.prof, "rekey", current=PASSWORD)
            self.assertEqual(ctx.exception.code, "failed")
            self.assertEqual(keyring.items, before)  # no new keyring key left behind
        methods = sorted(m["method"] for m in profiles.status(self.prof)["methods"])
        self.assertEqual(methods, ["os-keyring", "password", "recovery-code"])
        self.assertEqual(self.files(self.prof, password=PASSWORD), self.before)

    def test_a_volume_detached_with_a_file_open_is_still_in_use(self):
        # Review of #275, round 2: a volume detached while a file in it is open is gone from the mount table and
        # still written to. The switch waits for the process that serves it, not only for the mount table.
        box = profiles.container(self.prof)
        profiles.unlock(self.prof, password=PASSWORD).lock()
        with open(self.prof.path / "places.sqlite", "rb"):
            tool = shutil.which("fusermount3") or "fusermount"
            subprocess.run([tool, "-u", "-z", str(self.prof.path)], check=True, capture_output=True)
            self.assertFalse(box.mounted())
            self.assertTrue(storage._volume_in_use(box))
        wait_for(lambda: not storage._volume_in_use(box))

    def test_with_the_new_key_in_place_what_is_left_to_clean_does_not_stop_the_profile(self):
        # Round 2: only the old volume's directory is left to delete, and that fails: the volume and the key file
        # match, so the profile is used; the clean-up is tried again each time.
        box = profiles.container(self.prof)
        real = storage._remove_tree  # shutil.rmtree before #991, which deletes through handles now

        def remove_tree(target, *args, **kwargs):
            if str(target).endswith("cipher.old"):
                raise OSError(5, "Input/output error")
            return real(target, *args, **kwargs)

        with mock.patch.object(storage, "_remove_tree", remove_tree):
            with self.assertRaises(VaultError) as ctx:
                self.api(self.prof, "rekey", current=PASSWORD)
            self.assertEqual(ctx.exception.code, "rekey-unfinished")
            self.assertEqual(self.files(self.prof, password=PASSWORD), self.before)  # used, with the clean-up still failing
            self.assertTrue((box.root / "cipher.old").exists())
        self.assertEqual([m["method"] for m in profiles.status(self.prof)["methods"]], ["password"])
        self.assertFalse((box.root / "cipher.old").exists() or (box.root / storage.REKEY).exists())

    def test_the_new_key_is_wiped_from_memory_when_it_fails(self):
        # Review of #275 (Codex): the new vault was locked only by the caller, which never got it when the new
        # key failed; the new DEK then stayed in memory, unwiped. Before the marker, after it, and at the switch.
        made = []
        real = Vault.create.__func__

        def create(cls, path, profile_id=None):
            made.append(real(cls, path, profile_id))
            return made[-1]

        failures = {
            "copy-mismatch": mock.patch.object(storage, "_listing", return_value={}),
            "storage-failed": mock.patch.object(storage, "_copy_checked", side_effect=OSError(5, "Input/output error")),
            "rekey-unfinished": mock.patch.object(storage, "_rekey_finish", side_effect=OSError(5, "Input/output error")),
        }
        for code, failing in failures.items():
            with self.subTest(code=code):
                made.clear()
                with mock.patch.object(Vault, "create", classmethod(create)), failing, self.assertRaises(VaultError) as ctx:
                    self.api(self.prof, "rekey", current=PASSWORD)
                self.assertEqual(ctx.exception.code, code)
                self.assertEqual(len(made), 1)
                self.assertIsNone(made[0].dek, "the new key stayed in memory")
                profiles.status(self.prof)  # whatever was left is settled before the next round

    def test_an_unfinished_switch_does_not_say_the_recovery_code_that_was_typed_stopped_working(self):
        # Review of #275 (Codex): authorized with the recovery code, and the switch fails after the marker. The
        # words said the recovery code no longer worked, when it was the one method carried.
        failing = mock.patch.object(storage, "_rekey_finish", side_effect=OSError(5, "Input/output error"))
        with failing, self.assertRaises(VaultError) as ctx:
            self.api(self.prof, "rekey", current=self.code)
        self.assertEqual(ctx.exception.code, "rekey-unfinished")
        self.assertNotIn("recovery code no longer", vault_cli.MESSAGES["rekey-unfinished"])
        self.assertEqual([m["method"] for m in profiles.status(self.prof)["methods"]], ["recovery-code"])  # finished by this use
        self.assertEqual(self.files(self.prof, recovery_code=self.code), self.before)


class CoreDumpTest(unittest.TestCase):
    def test_vault_commands_and_gocryptfs_write_no_core_dumps(self):
        # Threat model U-T13, audit V8: a crash would write the password, the DEK or the volume key.
        script = (
            "import resource, sys\n"
            f"sys.path.insert(0, {str(ROOT / 'launcher')!r})\n"
            "from nulavio_launcher.vault import cli\n"
            "cli.no_core_dumps()\n"
            "print(resource.getrlimit(resource.RLIMIT_CORE)[0])\n"
            "import subprocess\n"
            "print(subprocess.run(['sh', '-c', 'ulimit -c'], capture_output=True, text=True).stdout.strip())\n"
        )
        out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30, check=True)
        lines = out.stdout.split()
        self.assertEqual(lines[0], "0")  # no core file from this process
        self.assertEqual(lines[-1], "0")  # nor from gocryptfs, which it starts
        dumpable = script.replace(
            "print(resource", "import ctypes\nprint(ctypes.CDLL(None).prctl(3, 0, 0, 0, 0))\nprint(resource"
        )
        out = subprocess.run([sys.executable, "-c", dumpable], capture_output=True, text=True, timeout=30, check=True)
        self.assertEqual(out.stdout.split()[0], "0")  # PR_GET_DUMPABLE: no debugger from other processes either


class EncryptedProfileTest(StorageCase):
    def test_create_unlock_lock(self):
        prof, code = self.encrypted_profile()
        self.assertTrue(profiles.is_encrypted(prof))
        self.assertFalse(prof.exists())  # settings live inside the locked volume
        state = profiles.status(prof)
        self.assertEqual((state["locked"], sorted(m["method"] for m in state["methods"])), (True, ["password", "recovery-code"]))
        with self.assertRaises(VaultError):
            profiles.unlock(prof, password="not it")
        profiles.unlock(prof, password=PASSWORD).lock()
        self.assertTrue(prof.exists())
        self.assertEqual(prof.load_settings()["provider"], "builtin")
        profiles.lock(prof)
        self.assertFalse(prof.exists())
        profiles.unlock(prof, recovery_code=code).lock()
        profiles.lock(prof)

    def test_a_volume_that_ended_without_a_lock_is_read_only_again(self):
        # Audit V6: a crash, a killed gocryptfs or its -idle timer left the empty mount point
        # writable (0700); an engine started on it would write a new profile in the clear.
        # The mount point is read-only underneath the volume now, so such an end leaves it 0500
        # by itself; a volume mounted by an earlier version still leaves it 0700, which the next
        # launcher call on the profile puts right.
        prof, _ = self.encrypted_profile()
        profiles.unlock(prof, password=PASSWORD).lock()
        box = profiles.container(prof)
        subprocess.run(["fusermount3", "-u", "-z", str(box.mountpoint)], check=True, capture_output=True)  # not unmount()
        self.assertFalse(box.mounted())
        self.assertEqual(os.stat(box.mountpoint).st_mode & 0o777, 0o500)
        os.chmod(box.mountpoint, 0o700)  # as a volume mounted by an earlier version left it
        self.assertTrue(profiles.status(prof)["locked"])
        self.assertEqual(os.stat(box.mountpoint).st_mode & 0o777, 0o500)
        with self.assertRaises(PermissionError):
            (box.mountpoint / "prefs.js").write_text("plaintext")

    def test_keyring_profile(self):
        tool = self.tmp / "secret-tool"
        tool.write_text(FAKE_SECRET_TOOL.format(python=sys.executable))
        tool.chmod(0o700)
        with mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(self.tmp / "keyring.json")}):
            prof, _ = self.encrypted_profile(keyring=Keyring(str(tool)))
            self.assertIn("os_user_protected", profiles.status(prof)["protection"])
            profiles.unlock(prof, keyring=Keyring(str(tool))).lock()
            profiles.lock(prof)

    def keyring_left_events(self, *names: str) -> tuple[list, mock._patch]:
        events: list = []
        names = names or ("vault.keyring-left",)
        record = lambda name, **fields: events.append((name, fields)) if name in names else None  # noqa: E731
        return events, mock.patch.object(log, "event", record)

    def test_the_computer_login_is_removed_when_the_keyring_will_not_let_its_key_go(self):
        # #968: a keyring that refused to clear (the Secret Service gone for good) kept the computer login for good:
        # only a new key could drop it. The key file is now saved without it first, and the key the keyring keeps then
        # opens nothing Nulavio keeps (neither vault.json nor its .bak holds its envelope): the removal stands, and the
        # key left is said (its own field, never `warning`) and logged with its code and envelope (#1323 review).
        tool, refusing = refusing_secret_tool(self.tmp)
        store = self.tmp / "keyring.json"
        with mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}):
            prof, _ = self.encrypted_profile(keyring=Keyring(str(tool)))
            method = next(m for m in profiles.status(prof)["methods"] if m["method"] == "os-keyring")
            request = {"op": "remove-method", "path": str(prof.path), "current": PASSWORD, "envelope": method["id"]}
            events, logged = self.keyring_left_events()
            with mock.patch.object(vault_cli, "keyring", return_value=Keyring(str(refusing))), logged:
                self.assertEqual(vault_cli.api_request(request), {"done": True, "keyring_left": "keyring-clear-failed"})
            self.assertEqual(events, [("vault.keyring-left", {"code": "keyring-clear-failed", "envelope": method["id"]})])
            self.assertNotIn(method["id"], [m["id"] for m in profiles.status(prof)["methods"]])
            box = profiles.container(prof)
            for saved in (box.vault_path, box.vault_path.with_suffix(".json.bak")):
                self.assertNotIn(method["id"], saved.read_text())
            self.assertEqual(len(json.loads(store.read_text())), 1)  # still in the keyring, and it opens nothing
            with self.assertRaises(VaultError) as ctx:
                profiles.unlock(prof, keyring=Keyring(str(tool)))
            self.assertEqual(ctx.exception.code, "no-such-method")
            profiles.unlock(prof, password=PASSWORD).lock()  # the profile still opens with what it has
            profiles.lock(prof)

    def test_removing_the_computer_login_whose_key_is_already_gone_says_nothing_of_the_keyring(self):
        tool, _refusing = refusing_secret_tool(self.tmp)
        store = self.tmp / "keyring.json"
        with mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}):
            prof, _ = self.encrypted_profile(keyring=Keyring(str(tool)))
            method = next(m for m in profiles.status(prof)["methods"] if m["method"] == "os-keyring")
            store.write_text("[]")  # removed from the keyring by hand: secret-tool clear finds nothing, which is no error
            events, logged = self.keyring_left_events()
            with mock.patch.object(vault_cli, "keyring", return_value=Keyring(str(tool))), logged:
                request = {"op": "remove-method", "path": str(prof.path), "current": PASSWORD, "envelope": method["id"]}
                self.assertEqual(vault_cli.api_request(request), {"done": True})
            self.assertEqual(events, [])
            self.assertNotIn(method["id"], [m["id"] for m in profiles.status(prof)["methods"]])

    def test_a_removal_that_cannot_be_saved_leaves_the_computer_login_and_its_key(self):
        # The key goes only once the key file no longer holds the method: a save that fails changes nothing, and the
        # keyring is not asked to remove anything (nor is anything logged as left).
        tool, _refusing = refusing_secret_tool(self.tmp)
        store = self.tmp / "keyring.json"
        with mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}):
            prof, _ = self.encrypted_profile(keyring=Keyring(str(tool)))
            method = next(m for m in profiles.status(prof)["methods"] if m["method"] == "os-keyring")
            events, logged = self.keyring_left_events()
            request = {"op": "remove-method", "path": str(prof.path), "current": PASSWORD, "envelope": method["id"]}
            with (
                mock.patch.object(vault_cli, "keyring", side_effect=AssertionError("keyring asked")),
                mock.patch.object(Vault, "save", side_effect=OSError(errno.ENOSPC, "no space")),
                logged,
                self.assertRaises(OSError),
            ):
                vault_cli.api_request(request)
            self.assertEqual(events, [])
            self.assertIn(method["id"], [m["id"] for m in profiles.status(prof)["methods"]])
            self.assertEqual(len(json.loads(store.read_text())), 1)
            profiles.unlock(prof, keyring=Keyring(str(tool))).lock()
            profiles.lock(prof)

    def removal_failing_at(self, where: str):
        """Vault.save() failing once vault.json.bak and vault.json are replaced (where="sync": the folder's fsync), or
        between them (where="vault.json": that replace)."""
        save, replace = Vault.save, os.replace

        def failing_save(vault, **kwargs):
            save(vault, **kwargs)
            raise OSError(errno.EIO, "input/output error")

        def failing_replace(source, target, **kwargs):
            if Path(target).name == "vault.json":
                raise OSError(errno.EIO, "input/output error")
            return replace(source, target, **kwargs)

        if where == "sync":
            return mock.patch.object(Vault, "save", failing_save)
        return mock.patch.object(core.os, "replace", failing_replace)

    def test_a_save_that_fails_once_no_key_file_holds_the_computer_login_takes_its_key_back(self):
        # #968 review: Vault.save() replaces vault.json.bak and vault.json, then syncs their folder. A failure there
        # leaves no file with the envelope, and its key opening nothing: it goes, or is logged as left, as after a save
        # that went through. The error is still the one raised.
        tool, refusing = refusing_secret_tool(self.tmp)
        store = self.tmp / "keyring.json"
        with mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}):
            for used, left in ((tool, 0), (refusing, 1)):
                with self.subTest(keyring=used.name):
                    store.unlink(missing_ok=True)
                    prof, _ = self.encrypted_profile(name=f"work-{used.name}", keyring=Keyring(str(tool)))
                    method = next(m for m in profiles.status(prof)["methods"] if m["method"] == "os-keyring")
                    events, logged = self.keyring_left_events()
                    request = {"op": "remove-method", "path": str(prof.path), "current": PASSWORD, "envelope": method["id"]}
                    with (
                        mock.patch.object(vault_cli, "keyring", return_value=Keyring(str(used))),
                        self.removal_failing_at("sync"),
                        logged,
                        self.assertRaises(OSError) as ctx,
                    ):
                        vault_cli.api_request(request)
                    self.assertEqual(ctx.exception.errno, errno.EIO)
                    self.assertEqual(len(json.loads(store.read_text())), left)
                    self.assertEqual(events, keyring_left(store))
                    if left:
                        self.assertEqual(events[0][1]["envelope"], method["id"])
                    box = profiles.container(prof)
                    for saved in (box.vault_path, box.vault_path.with_suffix(".json.bak")):
                        self.assertNotIn(method["id"], saved.read_text())

    def test_the_command_line_says_the_key_left_by_a_save_that_failed_once_no_key_file_holds_it(self):
        tool, refusing = refusing_secret_tool(self.tmp)
        store = self.tmp / "keyring.json"
        with mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}):
            prof, _ = self.encrypted_profile(keyring=Keyring(str(tool)))
            method = next(m for m in profiles.status(prof)["methods"] if m["method"] == "os-keyring")
            args = mock.Mock(vault_cmd="remove-method", password_stdin=True, path=str(prof.path), envelope=method["id"])
            stderr = io.StringIO()
            with (
                mock.patch.object(vault_cli, "read_secret", return_value=PASSWORD),
                mock.patch.object(vault_cli, "keyring", return_value=Keyring(str(refusing))),
                self.removal_failing_at("sync"),
                mock.patch.object(sys, "stderr", stderr),
                self.assertRaises(OSError),
            ):
                vault_cli._change(args)
            self.assertEqual(
                stderr.getvalue(),
                "nulavio: the computer login was removed, but its key could not be removed from the system keyring "
                "(keyring-clear-failed); it opens nothing with the profile's key file as it is now. To delete it, look "
                f'in the keyring for "Nulavio profile key" with nulavio-envelope {method["id"]}\n',
            )
            self.assertEqual(len(json.loads(store.read_text())), 1)

    def test_a_save_that_fails_before_vault_json_is_replaced_keeps_the_computer_login_and_its_key(self):
        # Its .bak is replaced first: vault.json still holds the envelope, and its key still opens the profile.
        tool, _refusing = refusing_secret_tool(self.tmp)
        store = self.tmp / "keyring.json"
        with mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}):
            prof, _ = self.encrypted_profile(keyring=Keyring(str(tool)))
            method = next(m for m in profiles.status(prof)["methods"] if m["method"] == "os-keyring")
            events, logged = self.keyring_left_events()
            request = {"op": "remove-method", "path": str(prof.path), "current": PASSWORD, "envelope": method["id"]}
            with (
                mock.patch.object(vault_cli, "keyring", side_effect=AssertionError("keyring asked")),
                self.removal_failing_at("vault.json"),
                logged,
                self.assertRaises(OSError),
            ):
                vault_cli.api_request(request)
            box = profiles.container(prof)
            self.assertNotIn(method["id"], box.vault_path.with_suffix(".json.bak").read_text())  # it got that far
            self.assertEqual(events, [])
            self.assertIn(method["id"], [m["id"] for m in profiles.status(prof)["methods"]])
            self.assertEqual(len(json.loads(store.read_text())), 1)
            profiles.unlock(prof, keyring=Keyring(str(tool))).lock()
            profiles.lock(prof)

    def test_the_command_line_removes_the_computer_login_and_says_the_key_the_keyring_kept(self):
        tool, refusing = refusing_secret_tool(self.tmp)
        store = self.tmp / "keyring.json"
        with mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}):
            prof, _ = self.encrypted_profile(keyring=Keyring(str(tool)))
            method = next(m for m in profiles.status(prof)["methods"] if m["method"] == "os-keyring")
            env = {**os.environ, "NULAVIO_SECRET_TOOL": str(refusing)}
            done = self.nulavio(
                "vault", "remove-method", "--path", str(prof.path), method["id"], "--password-stdin",
                env=env, stdin=PASSWORD + "\n",
            )  # fmt: skip
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("remove method done.", done.stdout)
            self.assertIn(
                "nulavio: the computer login was removed, but its key could not be removed from the system keyring "
                "(keyring-clear-failed); it opens nothing with the profile's key file as it is now. To delete it, look "
                f'in the keyring for "Nulavio profile key" with nulavio-envelope {method["id"]}\n',
                done.stderr,
            )
            self.assertNotIn(method["id"], [m["id"] for m in profiles.status(prof)["methods"]])
            self.assertEqual(len(json.loads(store.read_text())), 1)

    # #1323: a computer-login key stored by add_os_keyring() before a failure outside it (a new protected profile that
    # is not made, a save of add-keyring that does not happen) is taken back once no key file holds its envelope, or
    # logged as vault.keyring-left when the keyring keeps it; the first error is still the one raised.

    def test_a_new_protected_profile_that_fails_takes_back_its_computer_login_key(self):
        tool, refusing = refusing_secret_tool(self.tmp)
        store = self.tmp / "keyring.json"
        failures = {
            "before the save": (Vault, "save", errno.ENOSPC),
            "after the save": (storage.Container, "init", errno.EIO),
        }
        with mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}):
            for n, (where, (owner, method, error)) in enumerate(failures.items()):
                for used, left in ((tool, 0), (refusing, 1)):
                    with self.subTest(where=where, keyring=used.name):
                        store.unlink(missing_ok=True)
                        name = f"work-{n}-{used.name}"
                        events, logged = self.keyring_left_events()
                        failing = mock.patch.object(owner, method, side_effect=OSError(error, os.strerror(error)))
                        with failing, logged, self.assertRaises(OSError) as ctx:
                            self.encrypted_profile(name=name, keyring=Keyring(str(used)))
                        self.assertEqual(ctx.exception.errno, error)  # the first error, whatever the keyring did
                        # The item left is logged with its envelope, which no file holds any more (#1323 review).
                        self.assertEqual(len(json.loads(store.read_text())), left)
                        self.assertEqual(events, keyring_left(store))
                        self.assertFalse(storage.Container(profile.get(name).path).root.exists())

    def test_a_new_protected_profile_whose_clean_up_leaves_its_key_file_keeps_the_computer_login_key(self):
        # The folder could not be removed: the key file there holds the envelope, and the key is not cleared under it.
        tool, _refusing = refusing_secret_tool(self.tmp)
        store = self.tmp / "keyring.json"
        events, logged = self.keyring_left_events()
        with (
            mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}),
            mock.patch.object(storage.Container, "init", side_effect=OSError(errno.EIO, "i/o error")),
            mock.patch.object(storage.Container, "destroy", side_effect=storage.StorageError("storage-failed", "kept")),
            logged,
            self.assertRaises(storage.StorageError),
        ):
            self.encrypted_profile(keyring=Keyring(str(tool)))
        self.assertEqual(events, [])
        items = json.loads(store.read_text())
        self.assertEqual(len(items), 1)
        envelope = items[0]["attrs"]["nulavio-envelope"]
        self.assertIn(envelope, storage.Container(profile.get("work").path).vault_path.read_text())

    def adding_the_computer_login(self, prof: profile.Profile, used: Path, via: str) -> None:
        """add-keyring through the helper or through `nulavio vault add-keyring`, with secret-tool `used`."""
        with mock.patch.object(vault_cli, "keyring", return_value=Keyring(str(used))):
            if via == "helper":
                vault_cli.api_request({"op": "add-keyring", "path": str(prof.path), "current": PASSWORD})
                return
            args = mock.Mock(vault_cmd="add-keyring", password_stdin=True, path=str(prof.path))
            with mock.patch.object(vault_cli, "read_secret", return_value=PASSWORD):
                vault_cli._change(args)

    def test_adding_the_computer_login_whose_save_fails_takes_its_key_back(self):
        # The save fails before vault.json.bak or vault.json is replaced: no key file holds the envelope.
        tool, refusing = refusing_secret_tool(self.tmp)
        store = self.tmp / "keyring.json"
        with mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}):
            prof, _ = self.encrypted_profile()
            for via in ("helper", "command line"):
                for used, left in ((tool, 0), (refusing, 1)):
                    with self.subTest(via=via, keyring=used.name):
                        store.unlink(missing_ok=True)
                        events, logged = self.keyring_left_events()
                        with (
                            mock.patch.object(Vault, "save", side_effect=OSError(errno.ENOSPC, "no space")),
                            logged,
                            self.assertRaises(OSError) as ctx,
                        ):
                            self.adding_the_computer_login(prof, used, via)
                        self.assertEqual(ctx.exception.errno, errno.ENOSPC)
                        # The item left is logged with its envelope, which no file holds any more (#1323 review).
                        self.assertEqual(len(json.loads(store.read_text())), left)
                        self.assertEqual(events, keyring_left(store))
                        self.assertEqual(sorted(m["method"] for m in profiles.status(prof)["methods"]),
                                         ["password", "recovery-code"])  # fmt: skip

    def test_adding_the_computer_login_keeps_its_key_once_a_key_file_holds_it(self):
        # A save that fails once vault.json.bak (where="vault.json") or both files (where="sync") hold the envelope,
        # and a record inside the volume that fails after a save that went through: the key is not cleared.
        tool, _refusing = refusing_secret_tool(self.tmp)
        store = self.tmp / "keyring.json"
        check_state = storage.Container._check_state

        def record_fails(box, vault, *args, **kwargs):
            calls.append(None)
            if len(calls) > 1:  # the first is the check before anything changes
                raise OSError(errno.EIO, "i/o error")
            return check_state(box, vault, *args, **kwargs)

        with mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}):
            for n, where in enumerate(("vault.json", "sync", "record")):
                for via in ("helper", "command line"):
                    with self.subTest(where=where, via=via):
                        store.unlink(missing_ok=True)
                        prof, _ = self.encrypted_profile(name=f"work-{n}-{via.replace(' ', '-')}")
                        events, logged = self.keyring_left_events("vault.keyring-left", "vault.keyring-kept")
                        calls: list = []
                        if where == "record":
                            failing = mock.patch.object(storage.Container, "_check_state", record_fails)
                            raised = contextlib.nullcontext()
                        else:
                            failing, raised = self.removal_failing_at(where), self.assertRaises(OSError)
                        with failing, logged, raised, contextlib.redirect_stdout(io.StringIO()), \
                                contextlib.redirect_stderr(io.StringIO()):  # fmt: skip
                            self.adding_the_computer_login(prof, tool, via)
                        items = json.loads(store.read_text())
                        self.assertEqual(len(items), 1)
                        envelope = items[0]["attrs"]["nulavio-envelope"]
                        # #1339: kept for the .bak alone, which the next save rewrites without it, it is named in the
                        # log; one vault.json holds is a method of the profile, and nothing is logged.
                        kept = [("vault.keyring-kept", {"envelope": envelope})] if where == "vault.json" else []
                        self.assertEqual(events, kept)
                        box = profiles.container(prof)
                        backup = box.vault_path.with_suffix(".json.bak").read_text()
                        self.assertIn(envelope, backup)
                        if where != "vault.json":  # saved: it opens the profile
                            profiles.unlock(prof, keyring=Keyring(str(tool))).lock()
                            profiles.lock(prof)

    def test_the_next_change_takes_back_a_key_only_the_backup_held(self):
        # #1339: add-keyring's save failed once vault.json.bak held the envelope and before vault.json did. The key is
        # kept (the copy stands in for a damaged vault.json) and logged as vault.keyring-kept. The next change saved
        # through `nulavio vault` or the helper (here adding a password, or typing back a new recovery code) rewrites the
        # copy without it: its key then opens nothing, and is taken back, or logged as vault.keyring-left with its
        # envelope when the keyring keeps it. The change itself goes through either way, and the profile's own methods
        # keep their keys.
        tool, refusing = refusing_secret_tool(self.tmp)
        store = self.tmp / "keyring.json"
        with mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}):
            for n, via in enumerate(("helper", "command line", "confirmation")):
                for used, left in ((tool, 0), (refusing, 1)):
                    with self.subTest(via=via, keyring=used.name):
                        store.unlink(missing_ok=True)
                        prof, _ = self.encrypted_profile(name=f"work-{n}-{used.name}", keyring=Keyring(str(tool)))
                        own = json.loads(store.read_text())[0]  # the computer login the profile has
                        if via == "confirmation":  # a new code, typed back once the copy alone holds the key
                            request = {"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD}
                            code = vault_cli.api_request(request)["recovery_code"]
                        with self.removal_failing_at("vault.json"), self.assertRaises(OSError), \
                                contextlib.redirect_stdout(io.StringIO()):  # fmt: skip
                            self.adding_the_computer_login(prof, tool, "helper" if via == "confirmation" else via)
                        orphan = next(i for i in json.loads(store.read_text()) if i != own)["attrs"]
                        events, logged = self.keyring_left_events()
                        with logged, mock.patch.object(vault_cli, "keyring", return_value=Keyring(str(used))), \
                                contextlib.redirect_stdout(io.StringIO()):  # fmt: skip
                            if via == "helper":
                                request = {"op": "add-password", "path": str(prof.path), "current": PASSWORD,
                                           "password": "another password 1"}  # fmt: skip
                                self.assertEqual(vault_cli.api_request(request), {"done": True})
                            elif via == "confirmation":
                                box = profiles.container(prof)
                                self.assertTrue(vault_cli._confirm_recovery_code(box, code, code))
                            else:
                                args = mock.Mock(vault_cmd="add-password", password_stdin=True, path=str(prof.path))
                                with mock.patch.object(vault_cli, "read_secret", return_value=PASSWORD):
                                    self.assertEqual(vault_cli._change(args), 0)
                        items = json.loads(store.read_text())
                        self.assertEqual(len(items), 1 + left)
                        self.assertIn(own, items)
                        expected = [("vault.keyring-left", {"code": "keyring-clear-failed",
                                                            "envelope": orphan["nulavio-envelope"]})]  # fmt: skip
                        self.assertEqual(events, expected if left else [])
                        box = profiles.container(prof)
                        for saved in (box.vault_path, box.vault_path.with_suffix(".json.bak")):
                            self.assertNotIn(orphan["nulavio-envelope"], saved.read_text())
                        added = [] if via == "confirmation" else ["password"]
                        self.assertEqual(sorted(m["method"] for m in profiles.status(prof)["methods"]),
                                         sorted(["os-keyring", "password", "recovery-code", *added]))  # fmt: skip
                        profiles.unlock(prof, keyring=Keyring(str(tool))).lock()  # its own key still opens it
                        profiles.lock(prof)

    def test_removing_the_computer_login_after_a_half_written_add_takes_each_key_back_once(self):
        # #1339 review: the change saved next is the removal of the profile's own computer login (F), while the copy
        # alone holds the orphan (E). The envelopes only the copy held were asked after F had left the vault in memory,
        # so F (which vault.json held too) counted as one of them: its key was taken back twice, with a second keyring
        # round trip, and logged as left twice. They are asked before the change now: F's key goes once, as a removed
        # method's does, and E's once.
        tool, refusing = refusing_secret_tool(self.tmp)
        store = self.tmp / "keyring.json"
        clears: list = []  # the envelope of each `secret-tool clear`
        run = Keyring._run

        def counted(keyring, argv, data=None):
            if argv[0] == "clear":
                clears.append(argv[argv.index("nulavio-envelope") + 1])
            return run(keyring, argv, data)

        with mock.patch.dict(os.environ, {"NV_FAKE_KEYRING": str(store)}):
            for n, via in enumerate(("helper", "command line")):
                for used, left in ((tool, 0), (refusing, 1)):
                    with self.subTest(via=via, keyring=used.name):
                        store.unlink(missing_ok=True)
                        prof, _ = self.encrypted_profile(name=f"gone-{n}-{used.name}", keyring=Keyring(str(tool)))
                        own = json.loads(store.read_text())[0]["attrs"]["nulavio-envelope"]
                        with self.removal_failing_at("vault.json"), self.assertRaises(OSError), \
                                contextlib.redirect_stdout(io.StringIO()):  # fmt: skip
                            self.adding_the_computer_login(prof, tool, via)
                        orphan = next(i["attrs"]["nulavio-envelope"] for i in json.loads(store.read_text())
                                      if i["attrs"]["nulavio-envelope"] != own)  # fmt: skip
                        events, logged = self.keyring_left_events()
                        clears.clear()
                        with logged, mock.patch.object(vault_cli, "keyring", return_value=Keyring(str(used))), \
                                mock.patch.object(Keyring, "_run", counted), \
                                contextlib.redirect_stdout(io.StringIO()), \
                                contextlib.redirect_stderr(io.StringIO()):  # fmt: skip
                            if via == "helper":
                                request = {"op": "remove-method", "path": str(prof.path), "current": PASSWORD,
                                           "envelope": own}  # fmt: skip
                                answer = {"done": True, **({"keyring_left": "keyring-clear-failed"} if left else {})}
                                self.assertEqual(vault_cli.api_request(request), answer)
                            else:
                                args = mock.Mock(vault_cmd="remove-method", password_stdin=True, path=str(prof.path),
                                                 envelope=own)  # fmt: skip
                                with mock.patch.object(vault_cli, "read_secret", return_value=PASSWORD):
                                    self.assertEqual(vault_cli._change(args), 0)
                        self.assertEqual(sorted(clears), sorted([own, orphan]))
                        expected = [("vault.keyring-left", {"code": "keyring-clear-failed", "envelope": envelope})
                                    for envelope in (own, orphan)]  # fmt: skip
                        self.assertEqual(events, expected if left else [])
                        self.assertEqual(len(json.loads(store.read_text())), 2 * left)
                        self.assertEqual(sorted(m["method"] for m in profiles.status(prof)["methods"]),
                                         ["password", "recovery-code"])  # fmt: skip

    def test_status_never_shows_a_copy_that_stood_in_for_a_key_file_cut_short(self):
        # #1048: a vault.json cut short fell back to any vault.json.bak, and `vault status` (the CLI and the helper's,
        # which the unlock page and the chooser read) listed another profile's methods under this profile's name.
        # Such a copy is now unreadable there; the other profiles are still listed. An unlock still tries it: another
        # profile's copy opens nothing here, and the profile's own copy still opens it.
        prof_a, _ = self.encrypted_profile("a")
        prof_b, _ = self.encrypted_profile("b")  # the same password as a's
        box_a, box_b = storage.Container(prof_a.path), storage.Container(prof_b.path)
        own = box_a.vault_path.read_text()
        backup = box_a.vault_path.with_suffix(".json.bak")
        box_a.vault_path.write_text(own[: len(own) // 2])
        for name, copy in (("another profile's copy", box_b.vault_path.read_text()), ("its own copy", own)):
            with self.subTest(name):
                backup.write_text(copy)
                with self.assertRaises(VaultError) as ctx:
                    profiles.status(prof_a)
                self.assertEqual(ctx.exception.code, "unreadable")
                answer = self.nulavio("vault", "api", stdin=json.dumps({"op": "status", "path": str(prof_a.path)}))
                self.assertEqual(json.loads(answer.stdout), {"error": "unreadable"}, answer.stderr)
                listed = self.nulavio("vault", "status", "--json")
                self.assertEqual(listed.returncode, 1, listed.stderr)
                items = {item["profile"]: item for item in json.loads(listed.stdout)}
                self.assertEqual(items["a"], {"profile": "a", "error": "unreadable"})
                self.assertEqual(sorted(m["method"] for m in items["b"]["methods"]), ["password", "recovery-code"])
                named = self.nulavio("vault", "status", "a")
                self.assertEqual(named.returncode, 1, named.stdout)
                self.assertIn("does not say which profile it belongs to", named.stderr)
                self.assertRegex(self.nulavio("vault", "status").stdout, r"(?m)^a +unreadable$")
        backup.write_text(box_b.vault_path.read_text())
        with self.assertRaises((VaultError, storage.StorageError)):
            profiles.unlock(prof_a, password=PASSWORD)
        refused = self.nulavio("vault", "unlock", "a", "--password-stdin", stdin=PASSWORD + "\n")
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertFalse(box_a.mounted())
        backup.write_text(own)
        opened = self.nulavio("vault", "unlock", "a", "--password-stdin", stdin=PASSWORD + "\n")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertTrue(box_a.mounted())
        self.assertEqual(self.nulavio("vault", "lock", "a").returncode, 0)
        self.assertFalse(box_a.mounted())
        # A change to the unlock methods (checked against the volume's record) writes both files again.
        changed = self.nulavio("vault", "add-password", "a", "--password-stdin", stdin=f"{PASSWORD}\nsecond password\n")
        self.assertEqual(changed.returncode, 0, changed.stderr)
        json.loads(box_a.vault_path.read_text())
        methods = sorted(m["method"] for m in profiles.status(prof_a)["methods"])
        self.assertEqual(methods, ["password", "password", "recovery-code"])

    def test_status_reads_a_damaged_key_file_with_an_empty_profile_id_as_naming_no_profile(self):
        # #1079: a damaged vault.json with profile_id "" beside a well-formed copy with the same empty id loaded the
        # copy as checked, and `nulavio vault status` listed its methods for the locked profile. No profile has an
        # empty id, so it names no profile: the locked profile reads as unreadable, and the others are still listed.
        prof_a, _ = self.encrypted_profile("a")
        self.encrypted_profile("b")
        box = storage.Container(prof_a.path)
        meta = json.loads(box.vault_path.read_text())
        box.vault_path.with_suffix(".json.bak").write_text(json.dumps(dict(meta, profile_id="")))
        damaged = dict(meta, profile_id="")
        del damaged["dek_check"]
        box.vault_path.write_text(json.dumps(damaged))
        with self.assertRaises(VaultError) as ctx:
            profiles.status(prof_a)
        self.assertEqual(ctx.exception.code, "unreadable")
        answer = self.nulavio("vault", "api", stdin=json.dumps({"op": "status", "path": str(prof_a.path)}))
        self.assertEqual(json.loads(answer.stdout), {"error": "unreadable"}, answer.stderr)
        listed = self.nulavio("vault", "status", "--json")
        self.assertEqual(listed.returncode, 1, listed.stderr)
        items = {item["profile"]: item for item in json.loads(listed.stdout)}
        self.assertEqual(items["a"], {"profile": "a", "error": "unreadable"})
        self.assertTrue(items["b"]["locked"])

    def test_a_record_larger_than_any_nulavio_writes_is_refused_without_a_traceback(self):
        # #1079: `nulavio vault unlock` of an open profile (_already_open), a fresh unlock and a change to the unlock
        # methods of a locked profile (Container.recording) read the volume's record whole; a huge one could end them
        # with a MemoryError and a traceback. Each now refuses it in one line ("storage-failed"), and changes nothing.
        prof, _ = self.encrypted_profile("a")
        box = storage.Container(prof.path)
        opened = self.nulavio("vault", "unlock", "a", "--password-stdin", stdin=PASSWORD + "\n")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        record = prof.path / storage.STATE_DIR / "state.json"
        record.write_text(" " * (1 << 20) + record.read_text())  # valid JSON, in step with the key file
        key_file = box.vault_path.read_bytes()
        for name, args, stdin in (
            ("an unlock of the open profile", ("unlock", "a", "--password-stdin"), PASSWORD + "\n"),
            ("a fresh unlock", ("unlock", "a", "--password-stdin"), PASSWORD + "\n"),
            ("a change while locked", ("add-password", "a", "--password-stdin"), f"{PASSWORD}\nsecond password\n"),
        ):
            with self.subTest(name):
                refused = self.nulavio("vault", *args, stdin=stdin)
                self.assertEqual(refused.returncode, 1, refused.stdout)
                self.assertNotIn("Traceback", refused.stderr)
                # storage-failed's line: the CLI prints no detail, which the tests in process check
                self.assertIn("could not be opened or checked", refused.stderr)
                self.assertFalse(box.mounted())
                self.assertEqual(box.vault_path.read_bytes(), key_file)

    def test_status_shows_the_copy_of_an_open_profile_whose_volume_records_it(self):
        # #1061 review (OpenCodeReview round 1): with the profile open, the volume's record (S5) says which profile and
        # generation it is, so its own copy is shown, and the unlock page reloaded after a CLI unlock takes its "not
        # locked" branch. Another profile's copy, an older one, or a volume with no record still read as unreadable.
        prof_a, _ = self.encrypted_profile("a")
        prof_b, _ = self.encrypted_profile("b")
        box_a, box_b = storage.Container(prof_a.path), storage.Container(prof_b.path)
        older = box_a.vault_path.read_text()
        changed = self.nulavio("vault", "add-password", "a", "--password-stdin", stdin=f"{PASSWORD}\nsecond password\n")
        self.assertEqual(changed.returncode, 0, changed.stderr)
        own = box_a.vault_path.read_text()
        backup = box_a.vault_path.with_suffix(".json.bak")
        opened = self.nulavio("vault", "unlock", "a", "--password-stdin", stdin=PASSWORD + "\n")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        box_a.vault_path.write_text(own[: len(own) // 2])
        backup.write_text(own)
        state = profiles.status(prof_a)
        self.assertFalse(state["locked"])
        self.assertEqual(sorted(m["method"] for m in state["methods"]), ["password", "password", "recovery-code"])
        answer = json.loads(self.nulavio("vault", "api", stdin=json.dumps({"op": "status", "path": str(prof_a.path)})).stdout)
        self.assertIs(answer["locked"], False, answer)
        self.assertEqual(len(answer["methods"]), 3, answer)
        for name, copy in (("another profile's copy", box_b.vault_path.read_text()), ("an older copy", older)):
            with self.subTest(name):
                backup.write_text(copy)
                with self.assertRaises(VaultError) as ctx:
                    profiles.status(prof_a)
                self.assertEqual(ctx.exception.code, "unreadable")
                answer = self.nulavio("vault", "api", stdin=json.dumps({"op": "status", "path": str(prof_a.path)}))
                self.assertEqual(json.loads(answer.stdout), {"error": "unreadable"}, answer.stderr)
        backup.write_text(own)
        (prof_a.path / storage.STATE_DIR / "state.json").unlink()
        with self.assertRaises(VaultError) as ctx:
            profiles.status(prof_a)
        self.assertEqual(ctx.exception.code, "unreadable")
        profiles.lock(prof_a)
        with self.assertRaises(VaultError) as ctx:  # locked: nothing to check the copy against, as before
            profiles.status(prof_a)
        self.assertEqual(ctx.exception.code, "unreadable")

    def open_with_older_copy(self) -> tuple[profile.Profile, dict]:
        """Profile "a", open, with vault.json cut short and an older copy of it (before an add-password) as its .bak."""
        prof, _ = self.encrypted_profile("a")
        box = storage.Container(prof.path)
        older = json.loads(box.vault_path.read_text())
        changed = self.nulavio("vault", "add-password", "a", "--password-stdin", stdin=f"{PASSWORD}\nsecond password\n")
        self.assertEqual(changed.returncode, 0, changed.stderr)
        opened = self.nulavio("vault", "unlock", "a", "--password-stdin", stdin=PASSWORD + "\n")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        own = box.vault_path.read_text()
        box.vault_path.write_text(own[: len(own) // 2])
        box.vault_path.with_suffix(".json.bak").write_text(json.dumps(older))
        return prof, older

    def test_status_takes_a_record_that_states_no_generation_for_no_record(self):
        # #1061 review, round 2 (OpenCodeReview): a record with no generation, or one that is no whole number, read as
        # generation 0 or rounded down, so it vouched for an older copy with a method since removed.
        prof, older = self.open_with_older_copy()
        generation = older["generation"]
        self.assertGreaterEqual(generation, 1)  # so that true (1) is no newer than the copy
        record = prof.path / storage.STATE_DIR / "state.json"
        record.write_text(json.dumps({"profile_id": older["profile_id"], "generation": generation}))
        self.assertEqual(len(profiles.status(prof)["methods"]), 2)  # a record the copy is as new as: shown
        for name, value in (("no generation", None), ("negative", -1), ("a fraction", generation + 0.5), ("true", True)):
            with self.subTest(name):
                written = {"profile_id": older["profile_id"]}
                if value is not None:
                    written["generation"] = value
                record.write_text(json.dumps(written))
                with self.assertRaises(VaultError) as ctx:
                    profiles.status(prof)
                self.assertEqual(ctx.exception.code, "unreadable")

    def test_status_reads_no_more_of_the_record_than_nulavio_writes(self):
        # #1061 review, round 3 (OpenCodeReview): status read the volume's record whole to check the copy, so a huge
        # one could end `nulavio vault status` with a MemoryError before the other profiles were listed. A record over
        # the limit vouches for nothing, and the others are still listed.
        prof, older = self.open_with_older_copy()
        self.encrypted_profile("b")
        record = prof.path / storage.STATE_DIR / "state.json"
        written = json.dumps({"profile_id": older["profile_id"], "generation": older["generation"]})
        record.write_text(written)
        self.assertEqual(len(profiles.status(prof)["methods"]), 2)  # vouched: shown
        record.write_text(" " * (1 << 20) + written)  # valid JSON, larger than any record Nulavio writes
        whole = AssertionError("the record was read whole")
        with mock.patch.object(storage.json, "load", side_effect=whole), self.assertRaises(VaultError) as ctx:
            profiles.status(prof)
        self.assertEqual(ctx.exception.code, "unreadable")
        listed = self.nulavio("vault", "status", "--json")
        self.assertEqual(listed.returncode, 1, listed.stderr)
        items = {item["profile"]: item for item in json.loads(listed.stdout)}
        self.assertEqual(items["a"], {"profile": "a", "error": "unreadable"})
        self.assertTrue(items["b"]["locked"])

    def test_status_never_shows_a_vouched_copy_as_a_locked_profiles(self):
        # #1061 review, round 2 (OpenCodeReview, CodeRabbit): a lock between the record's check and the mount table's
        # read gave `locked: true` with the copy's methods. The copy is shown only when that read finds the volume.
        prof_a, _ = self.encrypted_profile("a")
        box = storage.Container(prof_a.path)
        opened = self.nulavio("vault", "unlock", "a", "--password-stdin", stdin=PASSWORD + "\n")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        own = box.vault_path.read_text()
        box.vault_path.write_text(own[: len(own) // 2])
        box.vault_path.with_suffix(".json.bak").write_text(own)
        records = storage.Container.records

        def then_locked(container, vault):
            vouched = records(container, vault)
            profiles.lock(prof_a)
            return vouched

        with mock.patch.object(storage.Container, "records", then_locked), self.assertRaises(VaultError) as ctx:
            profiles.status(prof_a)
        self.assertEqual(ctx.exception.code, "unreadable")
        self.assertFalse(box.mounted())

    def test_status_takes_only_the_profiles_own_volume_for_its_record(self):
        # #1061 review, round 2 (OpenCodeReview): another profile's volume mounted at this profile's folder, with that
        # profile's key file as the copy, vouched for itself, and status listed its methods under this profile's name.
        prof_a, _ = self.encrypted_profile("a")
        prof_b, _ = self.encrypted_profile("b")
        box_a, box_b = storage.Container(prof_a.path), storage.Container(prof_b.path)
        vault_b = box_b.load_vault()
        vault_b.unlock_password(PASSWORD)
        self.addCleanup(vault_b.lock)
        os.chmod(prof_a.path, 0o700)
        box_b._gocryptfs(["-q", "-nosyslog", str(box_b.cipher), str(prof_a.path)], storage.storage_password(vault_b))
        self.addCleanup(subprocess.run, ["fusermount3", "-u", "-z", str(prof_a.path)], check=False, capture_output=True)
        self.assertTrue(box_a.gocryptfs_mounted())
        # Another profile's volume at P is not this profile open (#1438): locked, with another mount there.
        self.assertEqual(box_a.mount_kinds(), (False, True))
        own = box_a.vault_path.read_text()
        box_a.vault_path.write_text(own[: len(own) // 2])
        box_a.vault_path.with_suffix(".json.bak").write_text(box_b.vault_path.read_text())
        with self.assertRaises(VaultError) as ctx:
            profiles.status(prof_a)
        self.assertEqual(ctx.exception.code, "unreadable")

    def test_cli_create_and_status(self):
        result = self.nulavio("vault", "create", "home", "--password-stdin", stdin=f"{PASSWORD}\n{PASSWORD}\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"([0-9A-Z]{4}-){6}[0-9A-Z]{4}")
        status = json.loads(self.nulavio("vault", "status", "home", "--json").stdout)[0]
        self.assertTrue(status["locked"])
        self.assertEqual(self.nulavio("vault", "unlock", "home", "--password-stdin", stdin="nope\n").returncode, 1)


class PathNameTest(StorageCase):
    """#1070, #1140: with --path, a profile's name is its folder's, which can hold a line feed or a terminal's escape.
    Every `nulavio vault` line that says it stays one line, with no control or escape character in it."""

    def test_a_name_is_said_in_printable_characters_only(self):
        for name, said in (
            ("work", "work"),
            ("café perfil", "café perfil"),
            ("x\n", "x\\n"),
            ("x\x1b[31m", "x\\x1b[31m"),
            ("a\tb\rc\x7f", "a\\tb\\rc\\x7f"),
            ("\x85  \x9b‮", "\\x85\\u2028\\u2029\\x9b\\u202e"),  # NEL, separators, CSI, RTL override
            ("caf\udce9", "caf\\xe9"),  # a byte that is not UTF-8 (PEP 383)
            ("a\\nb", "a\\\\nb"),  # a backslash in the name is not read as an escape
        ):
            with self.subTest(name=name):
                self.assertEqual(profiles.printable(name), said)
                self.assertTrue(profiles.printable(name).isprintable())
        # What `vault lock` prints of a refused P.vault with another file system at P names the profile and that folder.
        said = str(profiles.OtherFileSystem("x\x1b[31m\n", "x\x1b[31m\n.vault", ["fuse.sshfs"]))
        self.assertTrue(said.isprintable(), said)
        self.assertIn("profile 'x\\x1b[31m\\n': its encrypted folder x\\x1b[31m\\n.vault is refused", said)

    def test_a_command_to_paste_names_the_folder_as_bash_reads_it_back(self):
        # What profile.shell_quoted leaves as it is (a C1 control) goes as its UTF-8 bytes; a line separator and a bidi
        # control it writes so itself (#1078, #1164).
        path = Path("/t/a\x1b\x9b\u2028\u202e b'\n")
        prof = profile.Profile(name=path.name, path=path)
        for args in (argparse.Namespace(path=str(path), name=None), argparse.Namespace(path=str(path), name="w\x1b\n")):
            said = vault_cli._again(args, prof)
            self.assertTrue(said.isprintable(), said)
            self.assertTrue(said.startswith("--path $'"), said)
            read = subprocess.run(["bash", "-c", f"printf %s {said.removeprefix('--path ')}"], capture_output=True, check=True)
            self.assertEqual(read.stdout, os.fsencode(str(path)))
        self.assertEqual(vault_cli._again(argparse.Namespace(path=None, name="work"), prof), "work")
        refused = vault_cli.staging_refused(path, "a file")
        self.assertTrue(refused.isprintable(), refused)
        self.assertIn(vault_cli._pasted(path), refused)
        # Never escaped twice: what shell_quoted writes of a bidi control (#1164) is printable already, and kept as it is.
        bidi = Path("/t/data\u202eatad/w\u2066x")
        self.assertEqual(vault_cli._pasted(bidi), profile.shell_quoted(bidi))
        self.assertEqual(vault_cli._pasted(bidi), "$'/t/data\\xe2\\x80\\xaeatad/w\\xe2\\x81\\xa6x'")
        # What it still adds: a zero-width space and a no-break space, which shell_quoted leaves as they are.
        unseen = Path("/t/a\u200bb\xa0c")
        self.assertEqual(profile.shell_quoted(unseen), "$'/t/a\u200bb\xa0c'")
        self.assertEqual(vault_cli._pasted(unseen), "$'/t/a\\xe2\\x80\\x8bb\\xc2\\xa0c'")

    def run_vault(self, *args: str, stdin: str = "") -> subprocess.CompletedProcess:
        done = self.nulavio("vault", *args, stdin=stdin)
        for stream in (done.stdout, done.stderr):
            self.assertNotIn("\x1b", stream)
            self.assertEqual([c for c in stream if not (c.isprintable() or c == "\n")], [], stream)
        return done

    def test_vault_lines_say_a_path_name_with_a_line_feed_and_an_escape_in_one_line(self):
        path = self.tmp / "x\x1b[31m\n"
        path.mkdir()
        (path / "prefs.js").write_text(MARKER)
        shown = "x\\x1b[31m\\n"
        status = self.run_vault("status", "--path", str(path))
        self.assertEqual(status.stdout.splitlines(), [f"{shown:16} not encrypted"])
        for command in (("unlock", "--password-stdin"), ("rekey", "--password-stdin")):
            refused = self.run_vault(command[0], "--path", str(path), *command[1:], stdin=PASSWORD + "\n")
            self.assertEqual(refused.stderr.splitlines(), [f"nulavio: profile '{shown}' is not encrypted"])
        refused = self.run_vault("lock", "--path", str(path))
        self.assertEqual(
            refused.stderr.splitlines(), [f"nulavio: not-encrypted: profile '{shown}' is not protected: there is nothing to lock"]
        )

        done = self.run_vault("encrypt", "--path", str(path), "--password-stdin", stdin=PASSWORD + "\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.splitlines()[0], f"Profile '{shown}' is now encrypted and locked.")
        again = self.run_vault("encrypt", "--path", str(path), "--password-stdin", stdin=PASSWORD + "\n")
        self.assertEqual(again.stderr.splitlines(), [f"nulavio: profile '{shown}' is already encrypted"])
        status = self.run_vault("status", "--path", str(path))
        self.assertEqual(len(status.stdout.splitlines()), 1, status.stdout)
        self.assertTrue(status.stdout.startswith(f"{shown:16} locked "), status.stdout)
        opened = self.run_vault("unlock", "--path", str(path), "--password-stdin", stdin=PASSWORD + "\n")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        # The way to lock it again names the folder as bash reads it back: a command that works when pasted.
        again = f"nulavio vault lock --path {profile.shell_quoted(path.resolve())}"
        self.assertEqual(opened.stdout.splitlines(), [f"Profile '{shown}' is unlocked until `{again}`."])
        self.assertEqual((path / "prefs.js").read_text(), MARKER)
        locked = self.run_vault("lock", "--path", str(path))
        self.assertEqual(locked.stdout.splitlines(), [f"Profile '{shown}' is locked."])
        # A name given beside --path is not what the command used (target()), nor what its way back names.
        opened = self.run_vault("unlock", "w\x1b[32m\n", "--path", str(path), "--password-stdin", stdin=PASSWORD + "\n")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertEqual(opened.stdout.splitlines(), [f"Profile '{shown}' is unlocked until `{again}`."])
        self.assertEqual(self.run_vault("lock", "--path", str(path)).returncode, 0)
        rekeyed = self.run_vault("rekey", "--path", str(path), "--password-stdin", stdin=PASSWORD + "\n")
        self.assertEqual(rekeyed.returncode, 0, rekeyed.stderr)
        lines = rekeyed.stdout.splitlines()
        self.assertTrue(lines[0].startswith(f"A new key for '{shown}': the profile's files ("), lines[0])
        self.assertIn(f"Profile '{shown}' has a new key. Still opens it: password.", lines)
        again = f"nulavio vault new-recovery-code --path {profile.shell_quoted(path.resolve())}"
        self.assertIn(f"It has no recovery code now. Make one: `{again}`.", lines)

    def test_a_refusal_that_names_the_folder_says_it_in_one_line(self):
        # Codes with no MESSAGES entry ("unreadable", "exists", "missing") are said as `code: detail`, and the detail
        # names the folder: in one line, printable, as printable() says it, whatever the folder's name holds.
        path = self.tmp / "x\x1b[31m\n"
        path.mkdir()
        (path / "prefs.js").write_text(MARKER)
        vault_json = storage.Container(path.resolve()).vault_path  # P.vault/vault.json, beside the folder
        key_file = profiles.printable(str(vault_json))
        for command in ("new-recovery-code", "add-keyring"):
            refused = self.run_vault(command, "--path", str(path), "--password-stdin", stdin=PASSWORD + "\n")
            self.assertEqual(refused.stderr.splitlines(), [f"nulavio: unreadable: {key_file}"], command)
        done = self.run_vault("encrypt", "--path", str(path), "--password-stdin", stdin=PASSWORD + "\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        os.chmod(vault_json, 0o600)
        vault_json.write_text("{")  # damaged; the copy beside it does not say which profile it was
        status = self.run_vault("status", "--path", str(path))
        self.assertEqual(
            status.stderr.splitlines(),
            [
                f"nulavio: unreadable: {key_file} does not say which profile it belongs to, so its copy is not shown; an "
                "unlock still tries the copy"
            ],
        )
        vault_json.with_name("vault.json.bak").unlink()
        opened = self.run_vault("unlock", "--path", str(path), "--password-stdin", stdin=PASSWORD + "\n")
        self.assertEqual(opened.stderr.splitlines(), [f"nulavio: unreadable: {key_file}"])
        # And as raised: a key file that is there already, a profile's folder that is not.
        with self.assertRaises(VaultError) as ctx:
            Vault.create(vault_json)
        self.assertEqual((ctx.exception.code, str(ctx.exception)), ("exists", key_file))
        gone = self.tmp / "z\x1b[31m\n"
        vault = Vault.create(self.tmp / "unused.json")
        with self.assertRaises(storage.StorageError) as ctx:
            storage.encrypt_existing(gone, vault)
        self.assertEqual((ctx.exception.code, str(ctx.exception)), ("missing", profiles.printable(str(gone))))

    def test_an_interrupted_protection_is_said_in_one_line(self):
        # #1070's case: a folder whose name ends in a line feed, its protection stopped between the key file and the
        # volume; `vault status --path` settles it and says so.
        path = self.tmp / "y\x1b]0;title\x07\n"
        path.mkdir()
        (path / "prefs.js").write_text(MARKER)
        script = self.tmp / "migrate.py"
        script.write_text(INTERRUPTED_MIGRATION)
        args = [sys.executable, str(script), str(ROOT / "launcher"), str(path), "kill-before-volume", PASSWORD]
        self.assertEqual(subprocess.run(args, capture_output=True, timeout=120).returncode, -signal.SIGKILL)
        shown = "y\\x1b]0;title\\x07\\n"
        status = self.run_vault("status", "--path", str(path))
        self.assertEqual(
            status.stderr.splitlines(), ["nulavio: " + profiles.RECOVERED["undone"].format(name=shown)], status.stderr
        )
        self.assertEqual(status.stdout.splitlines(), [f"{shown:16} not encrypted"])
        self.assertEqual((path / "prefs.js").read_text(), MARKER)


class UnreadableEngineLockTest(StorageCase):
    """#1054: an engine's lock in the mounted volume that cannot be read (os.readlink of P/lock failing with EIO, as in
    a damaged volume). The watcher and "lock on exit" took it for no engine and detached the volume under the engine
    still using it. Now it counts as an engine for one more grace period, and then the volume is detached as before,
    with `vault.autolock-unreadable-lock` logged once (option 3, the maintainer's decision)."""

    GRACE = 3.0

    def setUp(self):
        super().setUp()
        self.failing = threading.Event()  # set: os.readlink of the profile's lock fails
        self.code = errno.EIO
        self.events: list = []

    def open_profile(self, name: str, *, engine: bool = True) -> tuple[profile.Profile, Path]:
        """A protected profile, unlocked, with a live engine's lock in its volume (unless `engine` is false): this
        test's own process, which started before the lock was made (Profile.running_pid). Its lock reads until
        `failing` is set; `failed` is set by the first look that could not read it."""
        prof, _ = self.encrypted_profile(name)
        profiles.unlock(prof, password=PASSWORD).lock()
        lock = prof.path / "lock"
        if engine:
            lock.symlink_to(f"127.0.1.1:+{os.getpid()}")
        real = os.readlink
        self.failed = threading.Event()

        def readlink(target, *args, **kwargs):
            if self.failing.is_set() and names_lock(target, kwargs, lock):
                self.failed.set()
                raise OSError(self.code, os.strerror(self.code), str(target))
            return real(target, *args, **kwargs)

        for patcher in (
            mock.patch.object(os, "readlink", readlink),
            mock.patch.object(log, "event", lambda name, **fields: self.events.append((name, fields))),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return prof, lock

    def watcher(self, prof: profile.Profile, grace: float) -> tuple[list, threading.Thread]:
        """The watcher, started and past a look that saw the engine."""
        seen = threading.Event()
        real_running_pid = prof.running_pid

        def running_pid(**kwargs):
            pid = real_running_pid(**kwargs)
            if pid:
                seen.set()
            return pid

        prof.running_pid = running_pid
        result: list = []
        thread = threading.Thread(target=lambda: result.append(profiles.autolock(prof, grace=grace, poll=0.05)), daemon=True)
        thread.start()
        self.assertTrue(seen.wait(10), "the watcher never saw the engine")
        return result, thread

    def assert_mounted_for(self, box: storage.Container, seconds: float) -> None:
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            self.assertTrue(box.mounted(), "the volume was detached while the engine's lock could not be read")
            time.sleep(0.05)

    def unreadable_events(self) -> list:
        return [fields for name, fields in self.events if name == "vault.autolock-unreadable-lock"]

    def test_the_watcher_waits_one_more_grace_period_then_detaches(self):
        prof, _lock = self.open_profile("damaged")
        box = storage.Container(prof.path)
        result, thread = self.watcher(prof, self.GRACE)
        started = time.monotonic()
        self.failing.set()
        self.assert_mounted_for(box, self.GRACE / 3)
        thread.join(30)
        self.assertEqual(result, ["closed"])
        self.assertGreaterEqual(time.monotonic() - started, self.GRACE)
        self.assertFalse(box.mounted())
        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o500)
        self.assertEqual(self.unreadable_events(), [{"profile": "damaged", "code": "EIO"}])

    def test_a_lock_that_reads_again_keeps_the_volume_while_its_engine_runs(self):
        prof, lock = self.open_profile("passing")
        box = storage.Container(prof.path)
        result, thread = self.watcher(prof, self.GRACE)
        self.failing.set()
        self.assert_mounted_for(box, self.GRACE / 3)
        self.failing.clear()  # a passing read error: the engine is still there
        self.assert_mounted_for(box, self.GRACE)
        self.assertTrue(thread.is_alive())
        lock.unlink()  # the engine is gone
        thread.join(30)
        self.assertEqual(result, ["closed"])
        self.assertFalse(box.mounted())
        self.assertEqual(self.unreadable_events(), [])

    def test_lock_on_exit_waits_one_more_grace_period_then_detaches(self):
        prof, _lock = self.open_profile("on-exit")
        box = storage.Container(prof.path)
        self.failing.set()
        outcome: list = []

        def lock_on_exit():
            try:
                profiles.lock(prof, after_exit=True)
                outcome.append("locked")
            except Exception as exc:  # what the end of a supervised run would print (cli.py)
                outcome.append(exc)

        with mock.patch.object(profiles, "AUTOLOCK_GRACE", self.GRACE):
            started = time.monotonic()
            thread = threading.Thread(target=lock_on_exit, daemon=True)
            thread.start()
            self.assert_mounted_for(box, self.GRACE / 3)
            thread.join(30)
        self.assertEqual(outcome, ["locked"])  # not "opened again while it was being locked"
        self.assertGreaterEqual(time.monotonic() - started, self.GRACE)
        self.assertFalse(box.mounted())
        self.assertEqual(self.unreadable_events(), [{"profile": "on-exit", "code": "EIO"}])

    def test_the_grace_period_is_bounded_from_the_first_look_that_could_not_read_the_lock(self):
        """_Engine alone, its looks scripted: a look that reads no engine does not start the period again, so a lock
        that reads only now and then does not hold the volume past it; a look that reads a live engine does. The
        event is logged once per period."""
        box = mock.Mock()
        box.mountpoint = self.tmp  # a folder for _Engine's handle on P (#1496), which the lock is read through
        box.volume_alone.return_value = True
        box._look_at_mountpoint.return_value = storage.MountLook([], None, None)  # nothing hides P (#1496)
        looks: list = []
        prof = mock.Mock()
        prof.name = "bounded"

        def running_pid(*, strict, folder=None):
            self.assertTrue(strict)
            look = looks.pop(0)
            if isinstance(look, OSError):
                raise look
            return look

        prof.running_pid = running_pid
        eio = OSError(errno.EIO, "input/output error")
        clock = [100.0]
        with (
            mock.patch.object(profiles.time, "monotonic", lambda: clock[0]),
            mock.patch.object(log, "event", lambda name, **fields: self.events.append((name, fields))),
        ):
            engine = profiles._Engine(prof, box, grace=10.0)
            answers = []
            for at, look in ((100.0, eio), (105.0, None), (109.0, eio), (110.0, eio), (111.0, eio)):
                clock[0] = at
                looks.append(look)
                answers.append((bool(engine()), engine.deferring))
            self.assertEqual(answers, [(True, True), (False, False), (True, True), (False, False), (False, False)])
            self.assertEqual(self.unreadable_events(), [{"profile": "bounded", "code": "EIO"}])
            for at, look in ((112.0, 4242), (113.0, eio), (122.0, eio), (123.0, eio)):
                clock[0] = at
                looks.append(look)
                answers.append((bool(engine()), engine.deferring))
            self.assertEqual(answers[5:], [(True, False), (True, True), (True, True), (False, False)])
            self.assertEqual(len(self.unreadable_events()), 2)
            notconn = OSError(errno.ENOTCONN, "not connected")
            box = storage.Container(self.tmp / "profile")
            box.mountpoint.mkdir(mode=0o700)  # a handle on P is taken (an O_PATH one, as on the volume of a dead daemon)
            target, cipher = mount_field(box.mountpoint), mount_field(box.cipher)

            def row(mount: bytes, parent: bytes, kind: bytes, source: bytes) -> bytes:
                return mount + b" " + parent + b" 0:98 / " + target + b" rw - " + kind + b" " + source + b" rw"

            volume, sshfs = row(b"1", b"0", b"fuse.gocryptfs", cipher), row(b"2", b"1", b"fuse.sshfs", b"y")
            stacked = row(b"2", b"1", b"fuse.gocryptfs", b"y")
            # The volume alone at P; another file system there too; a second volume over the first (#1076 review):
            # only the first is the profile's own volume with its daemon gone, as recover_interrupted() takes it.
            # Since #1494 volume_alone() reads the table as own_volume_refusal() does, so the table itself is faked,
            # with the profile's own P.vault/cipher as the volume's source (a handle on P reaches the visible row,
            # faked_reach).
            for rows, expected in (
                ([volume], (False, False)),
                ([volume, sshfs], (True, True)),
                ([volume, stacked], (True, True)),
            ):
                engine = profiles._Engine(prof, box, grace=10.0)
                looks.append(notconn)
                with mock.patch.object(storage, "mountinfo_lines", return_value=rows):
                    self.assertEqual((bool(engine()), engine.deferring), expected)

    def test_a_mount_table_that_cannot_be_read_at_the_look_before_the_lock_is_not_an_unreadable_lock(self):
        """#1496 review: since #1496 _Engine looks at the stack at P before every read of the engine's lock. A mount
        table that cannot be read at that look (ENOMEM) went through the branch for a lock that cannot be read, and
        after the grace period logged `vault.autolock-unreadable-lock` with ENOMEM, although the lock was never read.
        It is still waited as one (the watcher's own looks then read the table again, #1059), but logged as what it
        is, `vault.autolock-mount-unreadable`, once (with the watcher's own looks at the table, _MountTable); and the
        lock is not read."""
        box = mock.Mock()
        box.mountpoint = self.tmp  # a folder for _Engine's handle on P (#1496)
        enomem = OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), "/proc/self/mountinfo")
        box._look_at_mountpoint.side_effect = enomem
        prof = mock.Mock()
        prof.name = "table"
        prof.running_pid.side_effect = AssertionError("the lock is read after a look that failed")
        clock = [100.0]
        with (
            mock.patch.object(profiles.time, "monotonic", lambda: clock[0]),
            mock.patch.object(log, "event", lambda name, **fields: self.events.append((name, fields))),
        ):
            engine = profiles._Engine(prof, box, grace=10.0)
            answers = []
            for at in (100.0, 105.0, 111.0, 112.0):
                clock[0] = at
                answers.append((bool(engine()), engine.deferring))
        self.assertEqual(answers, [(True, True), (True, True), (False, False), (False, False)])
        prof.running_pid.assert_not_called()
        self.assertEqual(self.unreadable_events(), [])
        tables = [fields for name, fields in self.events if name == "vault.autolock-mount-unreadable"]
        self.assertEqual(tables, [{"profile": "table", "code": "ENOMEM"}])

    def test_a_volume_whose_daemon_died_is_detached_at_once(self):
        """ENOTCONN through the profile's own volume alone at P: its gocryptfs daemon is gone and nothing in it can be
        used, so no grace period is waited (as recover_interrupted() takes it, #1043 review, round 3)."""
        prof, _lock = self.open_profile("dead")
        box = storage.Container(prof.path)
        self.code = errno.ENOTCONN
        result, thread = self.watcher(prof, 60.0)
        started = time.monotonic()
        self.failing.set()
        thread.join(30)
        self.assertEqual(result, ["closed"])
        self.assertLess(time.monotonic() - started, 30)
        self.assertFalse(box.mounted())
        self.assertEqual(self.unreadable_events(), [])

    def test_an_unreadable_lock_in_the_bare_folder_does_not_keep_it_writable(self):
        """secure_if_locked() cannot wait a grace period: a lock in the bare folder that cannot be read is no engine
        there, and the folder is made read-only as before (#1054)."""
        prof, _ = self.encrypted_profile("bare")
        box = storage.Container(prof.path)
        os.chmod(box.mountpoint, 0o700)
        lock = box.mountpoint / "lock"
        lock.symlink_to(f"127.0.1.1:+{os.getpid()}")
        hold_parentlock(self, box.mountpoint)  # an engine there in every other way
        real = os.readlink

        def readlink(target, *args, **kwargs):
            # By path, or through the folder's handle (dir_fd), as the repair reads it since round 3.
            if Path(target) == lock or (kwargs.get("dir_fd") is not None and str(target) == "lock"):
                raise OSError(errno.EIO, os.strerror(errno.EIO), str(target))
            return real(target, *args, **kwargs)

        with mock.patch.object(os, "readlink", readlink):
            profiles.container(prof)
        self.assertEqual(stat.S_IMODE(os.stat(box.mountpoint).st_mode), 0o500)

    def test_a_passing_read_error_before_the_engine_starts_keeps_the_watcher_waiting_for_it(self):
        """#1076 review: the watcher starts before the engine takes the profile. A look that could not read the lock
        then ended its wait for the engine, and the next look, with no lock yet, locked the profile under the engine
        that was starting. Only a lock read as a live engine (or one seen made) ends that wait now."""
        prof, lock = self.open_profile("starting", engine=False)
        box = storage.Container(prof.path)
        result: list = []
        thread = threading.Thread(target=lambda: result.append(profiles.autolock(prof, grace=30.0, poll=0.05)), daemon=True)
        self.failing.set()
        thread.start()
        self.assertTrue(self.failed.wait(10), "the watcher never looked at the lock")
        self.failing.clear()  # a passing read error, and the engine has not taken the profile yet
        self.assert_mounted_for(box, 1.0)
        lock.symlink_to(f"127.0.1.1:+{os.getpid()}")  # the engine takes it
        self.assert_mounted_for(box, 0.5)
        self.assertTrue(thread.is_alive())
        lock.unlink()  # and is gone
        thread.join(30)
        self.assertEqual(result, ["closed"])
        self.assertFalse(box.mounted())

    def test_an_engine_read_after_the_watchers_wait_is_followed_as_one(self):
        """#1076 review: a lock that cannot be read for the whole of the watcher's wait for an engine, and reads as a
        live one only after that wait has ended as "unused", is that engine's: the follow loop takes it, and the
        profile is locked as "closed" once it is gone, not as "unused" (with the shorter time an unused profile gets
        for files still held open). The lock is there before the watcher starts, so the watch on the folder does not
        end the wait; it reads again as the wait ends (in the watcher's own thread, so no timing decides it)."""
        prof, lock = self.open_profile("late")
        box = storage.Container(prof.path)
        self.failing.set()  # from before the watcher starts: no look of its wait reads the engine
        ended = threading.Event()
        real_close = profiles._LockSeen.close

        def close(seen):
            if not ended.is_set():
                self.assertTrue(self.failed.is_set(), "the watcher's wait never looked at the lock")
                self.failing.clear()  # the wait has ended: the engine's lock reads again
                ended.set()
            real_close(seen)

        result: list = []
        with mock.patch.object(profiles._LockSeen, "close", close):
            thread = threading.Thread(target=lambda: result.append(profiles.autolock(prof, grace=1.0, poll=0.05)), daemon=True)
            thread.start()
            self.assertTrue(ended.wait(10), "the watcher's wait for an engine never ended")
            self.assert_mounted_for(box, 0.5)
            self.assertTrue(thread.is_alive())
            lock.unlink()  # the engine is gone
            thread.join(30)
        self.assertEqual(result, ["closed"])
        self.assertFalse(box.mounted())

    def budgets(self, interrupted_after: float) -> list:
        """Container.unmount's `wait` at each call. The first call is cut short after `interrupted_after` seconds by
        a lock that cannot be read from then on (the engine's helpers still hold a file in the volume); later calls
        unmount."""
        waits: list = []
        real = storage.Container.unmount

        def unmount(box, wait=15.0, lazy_after=False, unless=None, strict=False):
            waits.append(wait)
            if len(waits) == 1:
                time.sleep(interrupted_after)
                self.failing.set()
                self.assertTrue(unless())
                raise storage.StorageError("in-use", "an engine took the profile while it was being locked")
            return real(box, wait=wait, lazy_after=lazy_after, unless=unless, strict=strict)

        patcher = mock.patch.object(storage.Container, "unmount", unmount)
        patcher.start()
        self.addCleanup(patcher.stop)
        return waits

    def test_lock_on_exit_resumes_the_unmount_with_what_was_left_of_its_time(self):
        """#1076 review: an unmount cut short by a lock that could not be read started again with a full 60 s once the
        grace period was over, so the volume could stay decrypted for up to 60 s more than the grace period."""
        prof, _lock = self.open_profile("resumed", engine=False)
        box = storage.Container(prof.path)
        waits = self.budgets(interrupted_after=1.0)
        with mock.patch.object(profiles, "AUTOLOCK_GRACE", 1.0):
            profiles.lock(prof, after_exit=True)
        self.assertFalse(box.mounted())
        self.assertEqual(waits[0], 60.0)
        self.assertEqual(len(waits), 2)
        self.assertLessEqual(waits[1], 59.2)

    def test_the_watcher_resumes_the_unmount_of_an_unused_profile_with_what_was_left(self):
        """#1076 review: the same for the watcher, whose unused profile also got 60 s instead of its 15 s then."""
        prof, _lock = self.open_profile("unused", engine=False)
        box = storage.Container(prof.path)
        waits = self.budgets(interrupted_after=1.0)
        self.assertEqual(profiles.autolock(prof, grace=0.5, poll=0.05), "unused")
        self.assertFalse(box.mounted())
        self.assertEqual(waits[0], 15.0)
        self.assertEqual(len(waits), 2)
        self.assertLessEqual(waits[1], 14.2)

    def unmount_waits(self) -> list:
        """Container.unmount's `wait` at each call; each call unmounts."""
        waits: list = []
        real = storage.Container.unmount

        def unmount(box, wait=15.0, lazy_after=False, unless=None, strict=False):
            waits.append(wait)
            return real(box, wait=wait, lazy_after=lazy_after, unless=unless, strict=strict)

        patcher = mock.patch.object(storage.Container, "unmount", unmount)
        patcher.start()
        self.addCleanup(patcher.stop)
        return waits

    def held_state_lock(self, prof: profile.Profile, seconds: float, run) -> None:
        """`run` in a thread while another holder (a Vault change) keeps the profile's state lock for `seconds`; the
        engine's lock cannot be read from just before that holder lets it go."""
        holder = storage.Container(prof.path)._state_lock()
        holder.__enter__()
        try:
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            time.sleep(seconds)
            self.failing.set()
        finally:
            holder.__exit__(None, None, None)
        thread.join(30)
        self.assertFalse(thread.is_alive())

    def test_lock_on_exit_keeps_its_time_for_open_files_across_a_wait_for_the_state_lock(self):
        """#1076 review, round 2: the time taken from an unmount cut short by a lock that cannot be read included the
        wait for the state lock, before any unmount had started; held long enough, the unmount after the grace period
        had no time left for files still held open and detached the volume at once."""
        prof, _lock = self.open_profile("held", engine=False)
        box = storage.Container(prof.path)
        waits = self.unmount_waits()
        with mock.patch.object(profiles, "AUTOLOCK_GRACE", 0.5):
            self.held_state_lock(prof, 2.0, lambda: profiles.lock(prof, after_exit=True))
        self.assertTrue(self.failed.is_set())
        self.assertFalse(box.mounted())
        self.assertEqual(waits, [60.0])

    def test_the_watcher_keeps_its_time_for_open_files_across_a_wait_for_the_state_lock(self):
        """#1076 review, round 2: the same for the watcher (an unused profile: 15 s)."""
        prof, _lock = self.open_profile("held-unused", engine=False)
        box = storage.Container(prof.path)
        waits = self.unmount_waits()
        result: list = []
        self.held_state_lock(prof, 2.0, lambda: result.append(profiles.autolock(prof, grace=0.5, poll=0.05)))
        self.assertTrue(self.failed.is_set())
        self.assertEqual(result, ["unused"])
        self.assertFalse(box.mounted())
        self.assertEqual(waits, [15.0])

    def test_lock_on_exit_makes_the_bare_folder_read_only_when_the_volume_goes_meanwhile(self):
        """#1076 review, round 2: the volume unmounted by hand while "lock on exit" waits for a lock that cannot be
        read, its bare folder left writable (an older launcher, an interrupted mount). The wait ended as locked and
        skipped the repair the end of an unmount makes: the folder stayed writable for an engine started on it."""
        prof, _lock = self.open_profile("by-hand", engine=False)
        box = storage.Container(prof.path)
        self.failing.set()
        tool = shutil.which("fusermount3") or shutil.which("fusermount") or "fusermount3"
        real = profiles._unmount_unless_taken

        def unmount_unless_taken(*args, **kwargs):
            outcome = real(*args, **kwargs)
            if box.mounted():  # in "lock on exit"'s own thread, between two of its looks
                subprocess.run([tool, "-u", str(box.mountpoint)], check=True, capture_output=True)
                os.chmod(box.mountpoint, 0o700)
            return outcome

        with (
            mock.patch.object(profiles, "_unmount_unless_taken", unmount_unless_taken),
            mock.patch.object(profiles, "AUTOLOCK_GRACE", 30.0),
        ):
            started = time.monotonic()
            profiles.lock(prof, after_exit=True)
        self.assertLess(time.monotonic() - started, 20)  # ended by the unmount, not by the grace period
        self.assertFalse(box.mounted())
        self.assertEqual(stat.S_IMODE(os.stat(box.mountpoint).st_mode), 0o500)

    def test_lock_on_exit_repairs_the_bare_folder_before_a_mount_table_it_cannot_read(self):
        """#1076 review, round 3: as above, and the next look cannot read the mount table (ENOMEM). The lock fails with
        storage-failed, as it did, but makes the bare folder read-only first: the state lock is not held between two
        looks, and nothing else would have repaired it."""
        prof, _lock = self.open_profile("no-table", engine=False)
        box = storage.Container(prof.path)
        self.failing.set()
        tool = shutil.which("fusermount3") or shutil.which("fusermount") or "fusermount3"
        real, real_mounted = profiles._unmount_unless_taken, storage.Container.mounted
        gone = threading.Event()

        def unmount_unless_taken(*args, **kwargs):
            outcome = real(*args, **kwargs)
            if box.mounted():  # in "lock on exit"'s own thread, between two of its looks
                subprocess.run([tool, "-u", str(box.mountpoint)], check=True, capture_output=True)
                os.chmod(box.mountpoint, 0o700)
                gone.set()
            return outcome

        def mounted(this, *, strict=False):
            if strict and gone.is_set():
                raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM))
            return real_mounted(this, strict=strict)

        with (
            mock.patch.object(profiles, "_unmount_unless_taken", unmount_unless_taken),
            mock.patch.object(storage.Container, "mounted", mounted),
            mock.patch.object(profiles, "AUTOLOCK_GRACE", 30.0),
            self.assertRaises(storage.StorageError) as caught,
        ):
            profiles.lock(prof, after_exit=True)
        self.assertEqual(caught.exception.code, "storage-failed")
        self.assertTrue(gone.is_set())
        self.assertEqual(stat.S_IMODE(os.stat(box.mountpoint).st_mode), 0o500)

    def test_an_infinite_wait_for_an_engine_does_not_keep_an_unreadable_lock_for_ever(self):
        """#1076 review, round 2: `--grace inf` (wait for ever for an engine to start, as on main) also made the
        period for a lock that cannot be read endless, and the volume of an engine seen running stayed decrypted. That
        period is AUTOLOCK_GRACE at most."""
        prof, _lock = self.open_profile("endless")
        box = storage.Container(prof.path)
        with mock.patch.object(profiles, "AUTOLOCK_GRACE", 1.0):
            result, thread = self.watcher(prof, float("inf"))
            started = time.monotonic()
            self.failing.set()
            thread.join(15)
        self.assertEqual(result, ["closed"])
        self.assertGreaterEqual(time.monotonic() - started, 1.0)
        self.assertFalse(box.mounted())

    def test_a_lock_seen_made_ends_the_watchers_wait_also_when_it_cannot_be_read(self):
        """#1076 review, round 2 (a question): a lock seen made (inotify) ends the watcher's wait for an engine, as on
        main (#277), also when it cannot be read: an engine took the profile. The lock then counts as that engine for
        the grace period, and the profile is locked as "closed", not left to the end of the wait as "unused"."""
        prof, lock = self.open_profile("made", engine=False)
        box = storage.Container(prof.path)
        result: list = []
        thread = threading.Thread(target=lambda: result.append(profiles.autolock(prof, grace=2.0, poll=0.05)), daemon=True)
        thread.start()
        # Into the wait, so that the grace period, counted from the first look that cannot read the lock, ends after
        # the wait's deadline: only the lock seen made can end the wait as "closed" then.
        time.sleep(0.5)
        self.failing.set()  # unreadable first, then made: no look reads it live in between
        self.assertTrue(self.failed.wait(10), "the watcher never looked at the lock")
        lock.symlink_to(f"127.0.1.1:+{os.getpid()}")
        self.assert_mounted_for(box, 1.0)
        thread.join(30)
        self.assertEqual(result, ["closed"])
        self.assertFalse(box.mounted())
        self.assertEqual(self.unreadable_events(), [{"profile": "made", "code": "EIO"}])

    def test_the_bare_folder_of_a_live_engine_loses_a_special_bit(self):
        """#1076 review, round 2: only bits for others took the folder through the repair; a sticky, setgid or setuid
        bit stayed, which the 0500 took away (I9)."""
        prof, _ = self.encrypted_profile("special")
        box = storage.Container(prof.path)
        os.chmod(box.mountpoint, 0o1700)
        self.assertEqual(stat.S_IMODE(os.stat(box.mountpoint).st_mode), 0o1700)
        (box.mountpoint / "lock").symlink_to(f"127.0.1.1:+{os.getpid()}")  # a live engine's, this test's process
        hold_parentlock(self, box.mountpoint)
        profiles.container(prof)
        self.assertEqual(stat.S_IMODE(os.stat(box.mountpoint).st_mode), 0o700)

    def test_the_bare_folder_of_a_live_engine_keeps_its_owner_bits_only(self):
        """#1076 review: the bare folder of a live engine is no longer made 0500, but bits for others (a folder put
        back 0755) are still taken away, as the 0500 did (I9)."""
        prof, _ = self.encrypted_profile("wide")
        box = storage.Container(prof.path)
        os.chmod(box.mountpoint, 0o755)
        (box.mountpoint / "lock").symlink_to(f"127.0.1.1:+{os.getpid()}")  # a live engine's, this test's process
        hold_parentlock(self, box.mountpoint)
        profiles.container(prof)
        self.assertEqual(stat.S_IMODE(os.stat(box.mountpoint).st_mode), 0o700)

    def test_a_lock_read_from_another_folder_at_p_does_not_keep_the_bare_folder_writable(self):
        """#1076 review, rounds 1 and 3: the folder is made 0500 through a handle. Another folder put at P for a while
        after that handle was opened, with a live engine in it, is not the held folder's engine, whether it is put
        back before the end or not: the held folder is made read-only as before. Round 1 read the lock by path and
        then checked that P was still the held folder, which a folder put back before that check got past; the lock
        is read through the handle now."""
        real = os.stat
        for put_back in (False, True):
            with self.subTest(put_back=put_back):
                prof, _ = self.encrypted_profile(f"covered-{put_back}".lower())
                box = storage.Container(prof.path)
                os.chmod(box.mountpoint, 0o700)
                aside, other = (box.mountpoint.with_name(f"{prof.name}-{end}") for end in ("aside", "other"))
                other.mkdir(mode=0o700)
                (other / "lock").symlink_to(f"127.0.1.1:+{os.getpid()}")  # a live engine's, this test's process
                hold_parentlock(self, other)
                steps: list = []

                def stat_(target, *args, _box=box, _aside=aside, _other=other, _back=put_back, _steps=steps, **kwargs):
                    if isinstance(target, (str, os.PathLike)) and "dir_fd" not in kwargs:
                        if not _steps and Path(target) == _box.mountpoint.parent:  # just after the handle's open
                            _box.mountpoint.rename(_aside)
                            _other.rename(_box.mountpoint)  # P is the other folder now
                            _steps.append("swapped")
                        elif _back and _steps == ["swapped"] and Path(target) == _box.mountpoint:
                            _box.mountpoint.rename(_other)
                            _aside.rename(_box.mountpoint)  # and the held folder is put back
                            _steps.append("put back")
                    return real(target, *args, **kwargs)

                with mock.patch.object(os, "stat", stat_):
                    box._lock_bare_mountpoint()
                self.assertEqual(steps[0], "swapped")
                if aside.exists():
                    box.mountpoint.rename(other)
                    aside.rename(box.mountpoint)
                self.assertEqual(stat.S_IMODE(os.stat(box.mountpoint).st_mode), 0o500)

    def test_a_lock_naming_a_process_that_does_not_hold_the_folder_does_not_keep_it_writable(self):
        """#1076 review, round 3: a lock left behind by a crash can name a process that got its number later. Another
        user's (process 1 here: Profile.running_pid takes a PID that os.kill may not signal for the engine), or an
        engine on another profile (an engine's executable), was taken for an engine on the bare folder, which then
        stayed writable. Only a process that holds this folder's .parentlock is one now."""
        other = self.tmp / "another-profile"
        other.mkdir(mode=0o700)
        engine_elsewhere, _end = hold_parentlock(self, other)  # alive, on another profile's folder
        for pid in (1, engine_elsewhere):
            with self.subTest(pid=pid):
                prof, _ = self.encrypted_profile(f"reused-{pid}")
                box = storage.Container(prof.path)
                os.chmod(box.mountpoint, 0o700)
                (box.mountpoint / "lock").symlink_to(f"127.0.1.1:+{pid}")
                (box.mountpoint / ".parentlock").touch(0o600)  # left behind by the engine that crashed, unlocked
                # Nobody holds its .parentlock: no engine for Profile.running_pid either since #1083, which read it
                # as live before.
                self.assertIsNone(profile.Profile(name=prof.name, path=box.mountpoint).running_pid())
                profiles.container(prof)
                self.assertEqual(stat.S_IMODE(os.stat(box.mountpoint).st_mode), 0o500)

    def test_the_bare_folder_of_a_live_engine_loses_bits_given_during_the_look(self):
        """#1076 review, round 3: the folder's mode was read before the look for an engine and used after it, so bits
        for others given meanwhile (0755) were left as they were."""
        prof, _ = self.encrypted_profile("meanwhile")
        box = storage.Container(prof.path)
        os.chmod(box.mountpoint, 0o700)
        (box.mountpoint / "lock").symlink_to(f"127.0.1.1:+{os.getpid()}")
        hold_parentlock(self, box.mountpoint)
        real = storage._engine_in_bare

        def engine_in_bare(folder):
            found = real(folder)
            os.chmod(box.mountpoint, 0o755)  # during the look
            return found

        with mock.patch.object(storage, "_engine_in_bare", engine_in_bare):
            box._lock_bare_mountpoint()
        self.assertEqual(stat.S_IMODE(os.stat(box.mountpoint).st_mode), 0o700)


class UnreadableMountTableWatcherTest(StorageCase):
    """#1059: the watcher (`nulavio vault autolock`, the helper's `unlock` with `autolock`, "lock on exit") read the
    mount table leniently: a /proc/self/mountinfo that could not be read at one of its looks (ENOMEM) read as nothing
    mounted, and it stopped as already locked, or said it had locked the profile, or took it for a plain one, while
    the decrypted volume stayed mounted with nobody left to lock it. It reads the table strictly now, and a read that
    fails is neither answer: it looks again after `poll` and locks once the table reads again (option 1), with
    `vault.autolock-mount-unreadable` logged once. Only the watcher's thread fails its reads here: the test's own
    looks read the real table."""

    POLL = 0.05

    def setUp(self):
        super().setUp()
        self.events: list = []
        self.to_fail = 0.0  # reads of the watcher's thread still to fail (float("inf"): until told otherwise)
        self.failed = 0
        self.guard = threading.Lock()
        real = Path.read_bytes

        def read_bytes(path):
            if path == Path("/proc/self/mountinfo") and threading.current_thread() is not threading.main_thread():
                with self.guard:
                    failing = self.to_fail > 0
                    if failing:
                        self.to_fail -= 1
                        self.failed += 1
                if failing:
                    raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM), str(path))
            return real(path)

        for patcher in (
            mock.patch.object(Path, "read_bytes", autospec=True, side_effect=read_bytes),
            mock.patch.object(log, "event", lambda name, **fields: self.events.append((name, fields))),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fail_reads(self, count: float) -> None:
        with self.guard:
            self.to_fail = count

    def open_profile(self, name: str, *, engine: bool = False) -> tuple[profile.Profile, Path]:
        """A protected profile, unlocked, with a live engine's lock in its volume when `engine` is true: this test's
        own process (Profile.running_pid)."""
        prof, _ = self.encrypted_profile(name)
        profiles.unlock(prof, password=PASSWORD).lock()
        lock = prof.path / "lock"
        if engine:
            lock.symlink_to(f"127.0.1.1:+{os.getpid()}")
        return prof, lock

    def watcher(self, prof: profile.Profile, grace: float, *, arm: float = 0) -> tuple[list, threading.Thread]:
        """The watcher in a thread of its own, returned once it has looked for an engine. `arm`: that many of its reads
        of the mount table fail from that first look on, before it looks at the table in its loop."""
        looked = threading.Event()
        real_running_pid = prof.running_pid

        def running_pid(**kwargs):
            if not looked.is_set():
                if arm:
                    self.fail_reads(arm)
                looked.set()
            return real_running_pid(**kwargs)

        prof.running_pid = running_pid
        result: list = []
        thread = threading.Thread(target=lambda: result.append(profiles.autolock(prof, grace=grace, poll=self.POLL)), daemon=True)
        thread.start()
        self.assertTrue(looked.wait(10), "the watcher never looked for an engine")
        return result, thread

    def assert_mounted_for(self, box: storage.Container, thread: threading.Thread, seconds: float) -> None:
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            self.assertTrue(box.mounted(), "the volume was unmounted while the mount table could not be read")
            self.assertTrue(thread.is_alive(), "the watcher stopped while the mount table could not be read")
            time.sleep(self.POLL)

    def unreadable_events(self) -> list:
        return [fields for name, fields in self.events if name == "vault.autolock-mount-unreadable"]

    def test_the_watcher_waiting_for_an_engine_locks_once_the_mount_table_reads_again(self):
        # The issue's case: nobody has opened the profile yet, and the table cannot be read for a few looks. The
        # watcher returned already-locked at the first one, and the volume stayed mounted.
        prof, _lock = self.open_profile("waiting")
        box = storage.Container(prof.path)
        result, thread = self.watcher(prof, 0.5, arm=5)
        thread.join(30)
        self.assertEqual(result, ["unused"])
        self.assertEqual(self.failed, 5)
        self.assertFalse(box.mounted())
        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o500)
        self.assertEqual(self.unreadable_events(), [{"profile": "waiting", "code": "ENOMEM"}])

    def test_the_watcher_following_an_engine_keeps_watching_while_the_mount_table_cannot_be_read(self):
        # The table cannot be read while the engine runs and after it has gone, for as long as it lasts: the watcher
        # neither stops nor spins (one read per `poll`), logs it once, and locks once the table reads again.
        prof, lock = self.open_profile("following", engine=True)
        box = storage.Container(prof.path)
        result, thread = self.watcher(prof, 30.0)
        started = time.monotonic()
        self.fail_reads(float("inf"))
        self.assert_mounted_for(box, thread, 0.5)  # the engine still there
        lock.unlink()  # the engine is gone
        self.assert_mounted_for(box, thread, 0.75)
        with self.guard:
            failed, elapsed = self.failed, time.monotonic() - started
        self.assertGreater(failed, 0)
        self.assertLessEqual(failed, 2 * elapsed / self.POLL + 5, "the watcher looked again without waiting `poll`")
        self.fail_reads(0)
        thread.join(30)
        self.assertEqual(result, ["closed"])
        self.assertFalse(box.mounted())
        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o500)
        self.assertEqual(self.unreadable_events(), [{"profile": "following", "code": "ENOMEM"}])

    def test_the_watcher_unmounted_by_hand_meanwhile_stops_as_already_locked_once_the_table_reads(self):
        prof, _lock = self.open_profile("by-hand")
        box = storage.Container(prof.path)
        result, thread = self.watcher(prof, 30.0, arm=float("inf"))
        self.assert_mounted_for(box, thread, 0.3)
        until = time.monotonic() + 5  # the watcher's looks may hold P for a moment: EBUSY, tried again
        while subprocess.run(["fusermount3", "-u", str(prof.path)], check=False, capture_output=True).returncode:
            self.assertLess(time.monotonic(), until, "the volume could not be unmounted by hand")
            time.sleep(0.1)
        time.sleep(0.2)
        self.assertTrue(thread.is_alive())  # not known yet: the table cannot be read
        self.fail_reads(0)
        thread.join(30)
        self.assertEqual(result, ["already-locked"])

    def test_the_watcher_whose_unmount_cannot_read_the_mount_table_does_not_say_it_locked(self):
        # The unmount's own look read the table leniently too: unreadable there, no unmount was tried, and the watcher
        # logged vault.autolock and returned as if it had locked the profile, its volume still mounted. That look is
        # strict now, and the watcher tries again after `poll`.
        prof, _lock = self.open_profile("unmounting")
        box = storage.Container(prof.path)
        real_unmount, entries = storage.Container.unmount, []

        def unmount(container, *args, **kwargs):
            entries.append(kwargs.get("strict"))
            if len(entries) == 1:
                self.fail_reads(1)  # the first look of the first unmount only
            return real_unmount(container, *args, **kwargs)

        with mock.patch.object(storage.Container, "unmount", autospec=True, side_effect=unmount):
            result, thread = self.watcher(prof, 0)
            thread.join(30)
        self.assertEqual(result, ["unused"])
        self.assertEqual(self.failed, 1)
        self.assertEqual(len(entries), 2)
        self.assertFalse(box.mounted())
        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o500)
        self.assertEqual([name for name, _ in self.events].count("vault.autolock"), 1)
        self.assertEqual(self.unreadable_events(), [{"profile": "unmounting", "code": "ENOMEM"}])

    def test_the_watcher_on_an_open_profile_whose_vault_folder_is_gone_is_not_told_it_is_plain(self):
        # P.vault renamed away while the profile is open: only the gocryptfs volume at P says it is protected (#970
        # review). That look read the table leniently at the watcher's start, and unreadable it took the profile for
        # a plain one: not-encrypted, and the volume stayed mounted.
        prof, _lock = self.open_profile("vault-gone")
        box = storage.Container(prof.path)
        os.rename(box.root, box.root.with_name(box.root.name + ".aside"))
        real_plain = profiles._plain

        def plain(container, **kwargs):
            if not self.failed:
                self.fail_reads(3)
            return real_plain(container, **kwargs)

        with mock.patch.object(profiles, "_plain", plain):
            result, thread = self.watcher(prof, 0)
            thread.join(30)
        self.assertEqual(result, ["unused"])
        self.assertEqual(self.failed, 3)
        self.assertFalse(box.mounted())
        self.assertEqual(self.unreadable_events(), [{"profile": "vault-gone", "code": "ENOMEM"}])

    def test_the_watcher_whose_unmount_meets_a_link_loop_stops_with_storage_failed(self):
        # #1059 met #1071/#1109: the unmount's own look turns a failed look into MountCheckFailed, which the watcher
        # looks at again after `poll` when it is an OSError, a table that could not be read. A link loop at P is no
        # such failure: resolved_folder() raises UnresolvedFolder for it on every Python (faked here from the unmount
        # on, as 3.11 and 3.12 raise it and as 3.13+ does strictly), and the watcher stops with storage-failed, once,
        # never retried as an unreadable table nor read as nothing mounted.
        for python, loop in (
            ("py312", lambda path, strict: RuntimeError(f"Symlink loop from {str(path)!r}")),
            ("py313", lambda path, strict: OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path)) if strict else None),
        ):
            with self.subTest(python=python):
                self.events.clear()
                prof, _lock = self.open_profile(f"loop-{python}")
                error, entries = self.watch_through_link_loop(prof, loop)
                self.assertIsInstance(error, storage.MountCheckFailed)
                self.assertEqual(error.code, "storage-failed")
                self.assertFalse(error.os_error)
                self.assertEqual(entries, [True])
                self.assertEqual(self.unreadable_events(), [])
                self.assertNotIn("vault.autolock", [name for name, _ in self.events])
                box = storage.Container(prof.path)
                self.assertTrue(box.mounted())  # nothing said locked, nothing unmounted
                profiles.lock(prof)
                self.assertFalse(box.mounted())

    def watch_through_link_loop(self, prof: profile.Profile, loop) -> tuple[BaseException | str, list]:
        """The watcher with no engine to wait for, P resolved through `loop` (an error to raise, or None) from its first
        unmount on: what it raised (or returned), and the `strict` of each unmount."""
        real_unmount, real_resolve = storage.Container.unmount, Path.resolve
        entries: list = []
        outcome: list = []

        def unmount(container, *args, **kwargs):
            entries.append(kwargs.get("strict"))
            return real_unmount(container, *args, **kwargs)

        def resolve(path, strict=False):
            error = loop(path, strict) if entries and path == prof.path else None
            if error is not None:
                raise error
            return real_resolve(path, strict=strict)

        def watch():
            try:
                outcome.append(profiles.autolock(prof, grace=0, poll=self.POLL))
            except BaseException as exc:
                outcome.append(exc)

        with (
            mock.patch.object(storage.Container, "unmount", autospec=True, side_effect=unmount),
            mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve),
        ):
            thread = threading.Thread(target=watch, daemon=True)
            thread.start()
            thread.join(30)
            self.assertFalse(thread.is_alive(), "the watcher looked again at a link loop")
        [result] = outcome
        return result, entries


class SupervisedRunTest(StorageCase):
    def start(self, env):
        proc = self.nulavio("run", "--profile", "work", "--password-stdin", env=env, stdin=PASSWORD + "\n", wait=False)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stderr.close)
        prof = profile.get("work")
        box = profiles.container(prof)
        # The stand-in engine writes its file before it takes the lock: wait for both, or a test that
        # reads the lock right away races it (seen once in CI, run 42809091803).
        wait_for(lambda: box.mounted() and (prof.path / "session-data.txt").exists() and prof.running_pid())
        return proc, prof, box

    def test_volume_is_open_only_while_the_engine_runs(self):
        self.encrypted_profile()
        env = self.fake_engine()
        proc, prof, box = self.start(env)
        self.assertTrue(prof.running_pid())
        self.assertFalse(contains(box.root, MARKER.encode()))
        self.stop_file.touch()
        self.assertEqual(proc.wait(30), 0, proc.stderr.read())
        self.assertFalse(box.mounted())
        self.assertEqual(list(prof.path.iterdir()), [])
        self.assertFalse(contains(box.root, MARKER.encode()))

    def test_a_run_says_what_it_did_with_a_replacement_left_unfinished(self):
        # Codex review of #252: `nulavio run` settled a replacement left unfinished and said nothing, so a new
        # code someone had written down stopped working without a word.
        self.encrypted_profile()
        prof = profile.get("work")
        killed = mock.patch.object(vault_cli, "_record", side_effect=SystemExit("killed"))
        with killed, self.assertRaises(SystemExit):
            vault_cli.api_request({"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD})
        env = self.fake_engine()
        proc, _prof, _box = self.start(env)
        self.stop_file.touch()
        self.assertEqual(proc.wait(30), 0)
        self.assertIn("was undone", proc.stderr.read())

    def test_wrong_password_starts_nothing(self):
        self.encrypted_profile()
        env = self.fake_engine()
        result = self.nulavio("run", "--profile", "work", "--password-stdin", env=env, stdin="wrong\n")
        self.assertEqual(result.returncode, 1)
        self.assertIn("did not unlock", result.stderr)
        self.assertFalse(profiles.container(profile.get("work")).mounted())

    def test_stopping_the_launcher_closes_the_engine_and_locks(self):
        self.encrypted_profile()
        proc, prof, box = self.start(self.fake_engine())
        proc.send_signal(signal.SIGTERM)
        proc.wait(30)
        self.assertFalse(box.mounted())
        self.assertIsNone(prof.running_pid())

    def test_crashed_launcher_leaves_an_open_volume_that_status_reports(self):
        self.encrypted_profile()
        proc, prof, box = self.start(self.fake_engine())
        proc.kill()  # the supervisor dies; the engine (own session) keeps running
        proc.wait(10)
        self.assertTrue(box.mounted())
        with self.assertRaises(profile.ProfileInUse):
            profiles.lock(prof)  # never pulled from under a running engine without --force
        self.stop_file.touch()
        wait_for(lambda: prof.running_pid() is None)
        self.assertTrue(profiles.status(prof)["open_without_engine"])
        self.assertEqual(self.nulavio("vault", "lock", "work").returncode, 0)
        self.assertFalse(box.mounted())

    def test_force_lock_closes_the_engine(self):
        self.encrypted_profile()
        proc, prof, box = self.start(self.fake_engine())
        profiles.lock(prof, force=True)
        self.assertFalse(box.mounted())
        proc.wait(30)


class HelperApiTest(StorageCase):
    """`nulavio vault api`: what the browser's Shell calls (S6). Secrets travel on stdin only."""

    def api(self, request: dict) -> dict:
        result = self.nulavio("vault", "api", stdin=json.dumps(request))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_lifecycle(self):
        path = self.tmp / "group" / "abc.Cofre"
        path.mkdir(parents=True)
        (path / "prefs.js").write_text(MARKER)
        self.assertTrue(self.api({"op": "capabilities"})["storage"])
        code = self.api({"op": "encrypt", "path": str(path), "password": PASSWORD})["recovery_code"]
        self.assertEqual(list(path.iterdir()), [])
        self.assertEqual(self.api({"op": "encrypt", "path": str(path), "password": PASSWORD}), {"error": "exists"})
        status = self.api({"op": "status", "path": str(path)})
        self.assertEqual((status["encrypted"], status["locked"]), (True, True))
        self.assertEqual(
            self.api({"op": "unlock", "path": str(path), "method": "password", "secret": "no"}), {"error": "wrong-secret"}
        )
        self.assertEqual(
            self.api({"op": "unlock", "path": str(path), "method": "password", "secret": PASSWORD, "autolock": False}),
            {"unlocked": True},
        )
        self.assertEqual((path / "prefs.js").read_text(), MARKER)
        self.assertEqual(self.api({"op": "lock", "path": str(path)}), {"locked": True})
        new_code = self.api({"op": "new-recovery-code", "path": str(path), "current": code})["recovery_code"]
        # Until the new code is typed back, the old one still opens the profile; only the new one confirms (#187).
        self.assertEqual(self.api({"op": "confirm-recovery-code", "path": str(path), "current": code}), {"error": "wrong-secret"})
        self.assertEqual(self.api({"op": "confirm-recovery-code", "path": str(path), "current": new_code}), {"done": True})
        self.assertEqual(
            self.api({"op": "unlock", "path": str(path), "method": "recovery-code", "secret": code}), {"error": "wrong-secret"}
        )
        self.assertEqual(
            self.api({"op": "add-password", "path": str(path), "current": new_code, "password": "second password"}),
            {"done": True},
        )
        password_ids = [m["id"] for m in self.api({"op": "status", "path": str(path)})["methods"] if m["method"] == "password"]
        self.assertEqual(len(password_ids), 2)
        self.api({"op": "remove-method", "path": str(path), "current": "second password", "envelope": password_ids[0]})
        self.assertEqual(
            self.api({"op": "unlock", "path": str(path), "method": "password", "secret": PASSWORD}), {"error": "wrong-secret"}
        )
        self.assertEqual(
            self.api({"op": "unlock", "path": str(path), "method": "password", "secret": "second password", "autolock": False}),
            {"unlocked": True},
        )
        self.api({"op": "lock", "path": str(path)})

    def test_a_method_changed_while_locked_is_recorded_in_the_volume(self):
        # LESIS 38ec3168: the recovery code was replaced with the profile locked, so the generation
        # inside the volume stayed behind, and the key file from before, put back, opened the
        # profile with the old code (threat model U-T21).
        prof, old_code = self.encrypted_profile()
        box = profiles.container(prof)
        self.assertFalse(box.mounted())
        before = box.vault_path.read_bytes()
        request = {"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD}
        new_code = vault_cli.api_request(request)["recovery_code"]
        # The profile stayed locked, and nothing of the maintenance mount is left.
        self.assertFalse(box.mounted())
        self.assertEqual(os.stat(prof.path).st_mode & 0o777, 0o500)
        self.assertEqual([p.name for p in box.root.glob("maintenance-*")], [])
        self.assertEqual([m for m in storage.mounted_paths() if m.startswith(str(box.root))], [])
        after = box.vault_path.read_bytes()
        for path in (box.vault_path, box.vault_path.with_suffix(".json.bak")):
            path.write_bytes(before)  # what someone with the old code and an old copy of the file does
        for attempt in ({"recovery_code": old_code}, {"password": PASSWORD}):
            with self.subTest(attempt=next(iter(attempt))), self.assertRaises(storage.StorageError) as ctx:
                profiles.unlock(prof, **attempt)
            self.assertEqual(ctx.exception.code, "rollback")
            self.assertFalse(box.mounted())
        # The old file is refused for another change too, and stays as it was.
        with self.assertRaises(storage.StorageError) as ctx:
            vault_cli.api_request({"op": "add-password", "path": str(prof.path), "current": PASSWORD, "password": "another one"})
        self.assertEqual(ctx.exception.code, "rollback")
        self.assertEqual(box.vault_path.read_bytes(), before)
        for path in (box.vault_path, box.vault_path.with_suffix(".json.bak")):
            path.write_bytes(after)
        profiles.unlock(prof, recovery_code=new_code).lock()
        profiles.lock(prof)

    def test_a_method_is_not_changed_when_the_volume_cannot_record_it(self):
        prof, code = self.encrypted_profile()
        box = profiles.container(prof)
        before = box.vault_path.read_bytes()
        unavailable = storage.StorageError("storage-unavailable", "FileNotFoundError")
        with mock.patch.object(storage.Container, "_gocryptfs", side_effect=unavailable):
            for op in ("new-recovery-code", "add-password", "remove-method"):
                with self.subTest(op=op), self.assertRaises(storage.StorageError) as ctx:
                    vault_cli.api_request({"op": op, "path": str(prof.path), "current": PASSWORD, "password": "another one"})
                self.assertEqual(ctx.exception.code, "storage-unavailable")
        self.assertEqual(box.vault_path.read_bytes(), before)  # nothing was signed, nothing was removed
        self.assertEqual([p.name for p in box.root.glob("maintenance-*")], [])
        profiles.unlock(prof, recovery_code=code).lock()
        profiles.lock(prof)

    def test_two_changes_from_the_same_key_file_do_not_both_go_through(self):
        # Each read generation N. The first removes a method and saves N+1; the second, still holding
        # what it read, would save its own N+1 with that method back in it.
        prof, code = self.encrypted_profile()
        box = profiles.container(prof)
        stale = box.load_vault()
        stale.unlock_password(PASSWORD)
        self.addCleanup(stale.lock)
        request = {"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD}
        new_code = vault_cli.api_request(request)["recovery_code"]
        vault_cli.api_request({"op": "confirm-recovery-code", "path": str(prof.path), "current": new_code})
        after = box.vault_path.read_bytes()
        with self.assertRaises(storage.StorageError) as ctx, box.recording(stale) as record:
            stale.add_password("a second password", FAST)
            stale.save()
            record()
        self.assertEqual(ctx.exception.code, "changed")
        self.assertEqual(box.vault_path.read_bytes(), after)
        with self.assertRaises(VaultError):  # the code the first change replaced stays replaced
            profiles.unlock(prof, recovery_code=code)
        self.assertEqual([p.name for p in box.root.glob("maintenance-*")], [])

    def test_the_record_goes_into_the_volume_or_nowhere(self):
        # The volume is mounted for the change alone. Written by path, the record of a volume that
        # had gone away meanwhile landed in the clear beside the key file, and the volume kept the
        # old one. It is written through a handle on the volume instead.
        prof, _code = self.encrypted_profile()
        box = profiles.container(prof)
        before = box.vault_path.read_bytes()
        vault = box.load_vault()
        vault.unlock_password(PASSWORD)
        self.addCleanup(vault.lock)
        with box.recording(vault) as record:
            (mount,) = box.root.glob("maintenance-*")
            self.assertIn(str(mount), storage.mounted_paths())
            self.assertEqual(os.stat(mount).st_mode & 0o077, 0)
            self.assertFalse(box.mounted())  # never at the profile's own path
            with self.assertRaises(subprocess.CalledProcessError):  # held open: an ordinary unmount is refused
                subprocess.run(["fusermount3", "-u", str(mount)], check=True, capture_output=True)
            subprocess.run(["fusermount3", "-u", "-z", str(mount)], check=True, capture_output=True)  # it goes away
            vault.add_password("a second password", FAST)
            vault.save()
            record()
            self.assertEqual(list(mount.iterdir()), [])  # nothing in the clear on the bare directory
        self.assertEqual([p.name for p in box.root.glob("maintenance-*")], [])
        box.vault_path.write_bytes(before)  # the record did reach the volume: the key file from before is refused
        with self.assertRaises(storage.StorageError) as ctx:
            profiles.unlock(prof, password=PASSWORD)
        self.assertEqual(ctx.exception.code, "rollback")

    def test_an_unlocked_profile_that_locks_during_a_change_gets_no_record_in_the_clear(self):
        # The same for a profile that is open: its volume can go (the idle timer, "lock now")
        # between the save and the record.
        prof, _code = self.encrypted_profile()
        box = profiles.container(prof)
        profiles.unlock(prof, password=PASSWORD).lock()
        vault = box.load_vault()
        vault.unlock_password(PASSWORD)
        self.addCleanup(vault.lock)
        with box.recording(vault) as record:
            subprocess.run(["fusermount3", "-u", "-z", str(prof.path)], check=True, capture_output=True)
            vault.add_password("a second password", FAST)
            vault.save()
            record()
            self.assertEqual(list(prof.path.iterdir()), [])  # the bare mount point stays empty
        box.secure_if_locked()
        profiles.unlock(prof, password="a second password").lock()  # and the profile still opens
        self.assertEqual(
            json.loads(box.state_path.read_text())["generation"], json.loads(box.vault_path.read_text())["generation"]
        )
        profiles.lock(prof)

    def test_a_saved_change_whose_temporary_record_file_is_not_a_regular_file_is_not_recorded(self):
        # After the save, a FIFO at state.<pid>.tmp (#1014) leaves the change without its record: "not-recorded", what
        # the callback says for any record it cannot write, with a reader on the FIFO or without one (#1019 review).
        class Hung(BaseException):
            pass

        def hung(_signum, _frame):
            raise Hung

        previous = signal.signal(signal.SIGALRM, hung)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        prof, _code = self.encrypted_profile()
        box = profiles.container(prof)
        profiles.unlock(prof, password=PASSWORD).lock()
        self.addCleanup(profiles.lock, prof)
        tmp = box.state_path.with_name(f"state.{os.getpid()}.tmp")
        for number, with_reader in enumerate((False, True)):
            with self.subTest(with_reader=with_reader):
                vault = box.load_vault()
                vault.unlock_password(PASSWORD)
                self.addCleanup(vault.lock)
                with box.recording(vault) as record:
                    vault.add_password(f"another password {number}", FAST)
                    vault.save()
                    os.mkfifo(tmp, 0o600)
                    self.addCleanup(tmp.unlink, missing_ok=True)
                    reader = os.open(tmp, os.O_RDONLY | os.O_NONBLOCK) if with_reader else None
                    if reader is not None:
                        self.addCleanup(os.close, reader)
                    signal.alarm(10)
                    try:
                        with self.assertRaises(storage.StorageError) as ctx:
                            record()
                    finally:
                        signal.alarm(0)
                    tmp.unlink()
                self.assertEqual(ctx.exception.code, "not-recorded")
                if reader is not None:
                    self.assertEqual(os.read(reader, 64), b"")  # nothing written into the FIFO

    def test_a_change_that_was_saved_is_reported_even_when_its_record_failed(self):
        # The new recovery code exists only in the answer: it must arrive once the key file is saved.
        prof, old_code = self.encrypted_profile()
        box = profiles.container(prof)
        real, calls = storage.Container._check_state, []

        def check_state(self, vault, volume_fd=None, **kw):
            calls.append(volume_fd)
            if len(calls) == 2:  # the record after the save: the volume has gone
                raise OSError(107, "Transport endpoint is not connected")
            return real(self, vault, volume_fd, **kw)

        with mock.patch.object(storage.Container, "_check_state", check_state):
            result = vault_cli.api_request({"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD})
        self.assertEqual(result["warning"], "not-recorded")
        self.assertEqual([p.name for p in box.root.glob("maintenance-*")], [])
        vault = profiles.unlock(prof, recovery_code=result["recovery_code"])  # unlocking once records it
        self.assertEqual(vault.settled, "finished")  # and, with the new code, finishes the replacement
        vault.lock()
        self.assertEqual(
            json.loads(box.state_path.read_text())["generation"], json.loads(box.vault_path.read_text())["generation"]
        )
        profiles.lock(prof)
        with self.assertRaises(VaultError):
            profiles.unlock(prof, recovery_code=old_code)

    # #187: a replacement cut short at any point leaves a code the person has seen that opens the profile.

    def replace_from_the_command_line(self, prof: profile.Profile, confirm=None) -> tuple[subprocess.Popen, str]:
        """`nulavio vault new-recovery-code`, read up to the new code; `confirm` is typed back if given."""
        proc = subprocess.Popen(
            [str(ROOT / "bin" / "nulavio"), "vault", "new-recovery-code", prof.name, "--password-stdin"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )  # fmt: skip
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        proc.stdin.write(PASSWORD + "\n")
        proc.stdin.flush()
        code = None
        for line in proc.stdout:
            if re.fullmatch(r"\s+([0-9A-Z]{4}-){6}[0-9A-Z]{4}\s*", line):
                code = line.strip()
                break
        self.assertIsNotNone(code, proc.stderr.read() if proc.poll() is not None else "no code shown")
        if confirm is not None:
            proc.stdin.write(confirm(code) + "\n")
            proc.stdin.close()
            proc.wait(120)
        return proc, code

    def test_the_command_line_drops_the_old_code_once_the_new_one_is_typed_back(self):
        prof, old_code = self.encrypted_profile()
        proc, new_code = self.replace_from_the_command_line(prof, confirm=lambda code: code.lower())
        self.assertEqual(proc.returncode, 0, proc.stderr.read())
        with self.assertRaises(VaultError):
            profiles.unlock(prof, recovery_code=old_code)
        vault = profiles.unlock(prof, recovery_code=new_code)
        self.assertIsNone(vault.settled)  # nothing was left to settle
        vault.lock()
        profiles.lock(prof)

    def test_a_replacement_not_confirmed_on_the_command_line_keeps_the_old_code(self):
        prof, old_code = self.encrypted_profile()
        proc, new_code = self.replace_from_the_command_line(prof, confirm=lambda _code: old_code)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("was not confirmed", proc.stderr.read())
        self.assertEqual(sum(m.get("unconfirmed", False) for m in profiles.status(prof)["methods"]), 1)
        vault = profiles.unlock(prof, recovery_code=old_code)
        self.assertEqual(vault.settled, "undone")
        vault.lock()
        profiles.lock(prof)
        with self.assertRaises(VaultError):
            profiles.unlock(prof, recovery_code=new_code)

    def test_a_replacement_killed_after_its_code_was_shown_is_settled_by_the_next_unlock(self):
        # Killed while it waits for the new code to be typed back (a closed terminal, a power cut):
        # both codes were shown. The next unlock finishes the replacement if it used the new code,
        # and undoes it otherwise.
        for unlock_with, outcome in (("new code", "finished"), ("password", "undone")):
            with self.subTest(unlock_with=unlock_with):
                prof, old_code = self.encrypted_profile(f"killed-{outcome}")
                proc, new_code = self.replace_from_the_command_line(prof)
                proc.kill()
                proc.wait(30)
                box = profiles.container(prof)
                self.assertFalse(box.mounted())
                if unlock_with == "password":
                    vault = profiles.unlock(prof, password=PASSWORD)
                else:
                    vault = profiles.unlock(prof, recovery_code=new_code)
                self.assertEqual(vault.settled, outcome)
                vault.lock()
                profiles.lock(prof)
                works, refused = (new_code, old_code) if outcome == "finished" else (old_code, new_code)
                with self.assertRaises(VaultError):
                    profiles.unlock(prof, recovery_code=refused)
                profiles.unlock(prof, recovery_code=works).lock()
                profiles.lock(prof)
                self.assertNotIn("pending_recovery", json.loads(box.vault_path.read_text()))

    def test_a_replacement_killed_before_its_code_was_shown_leaves_the_old_code(self):
        # Killed once the key file is saved and before the answer leaves (the issue's window of about
        # a second): the new code was never seen. Nothing after the save runs, as in a kill.
        prof, old_code = self.encrypted_profile()
        killed = mock.patch.object(vault_cli, "_record", side_effect=SystemExit("killed"))
        with killed, self.assertRaises(SystemExit):
            vault_cli.api_request({"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD})
        self.assertIsNotNone(json.loads(profiles.container(prof).vault_path.read_text()).get("pending_recovery"))
        vault = profiles.unlock(prof, recovery_code=old_code)
        self.assertEqual(vault.settled, "undone")
        vault.lock()
        profiles.lock(prof)
        status = profiles.status(prof)
        self.assertEqual([m["method"] for m in status["methods"]], ["password", "recovery-code"])
        profiles.unlock(prof, recovery_code=old_code).lock()
        profiles.lock(prof)

    def test_the_code_being_replaced_cannot_be_removed_while_the_new_answer_was_lost(self):
        # Review of #187: a recovery-only profile, its replacement killed before the answer left. Removing
        # the old code with the old code then left only the new one, which nobody had seen.
        prof, old_code = self.encrypted_profile()
        killed = mock.patch.object(vault_cli, "_record", side_effect=SystemExit("killed"))
        with killed, self.assertRaises(SystemExit):
            vault_cli.api_request({"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD})
        old_id = next(
            m["id"] for m in profiles.status(prof)["methods"] if m["method"] == "recovery-code" and not m.get("unconfirmed")
        )
        password_id = next(m["id"] for m in profiles.status(prof)["methods"] if m["method"] == "password")
        vault_cli.api_request({"op": "remove-method", "path": str(prof.path), "current": old_code, "envelope": password_id})
        with self.assertRaises(VaultError) as ctx:
            vault_cli.api_request({"op": "remove-method", "path": str(prof.path), "current": old_code, "envelope": old_id})
        self.assertEqual(ctx.exception.code, "replacement-pending")
        vault = profiles.unlock(prof, recovery_code=old_code)  # the code that was seen still opens it
        self.assertEqual(vault.settled, "undone")
        vault.lock()
        profiles.lock(prof)

    def test_a_first_recovery_code_is_confirmed_through_the_helper(self):
        # Review of #187: with no recovery code left to replace, confirming the new one answered "not-found".
        prof, _code = self.encrypted_profile()
        code_id = next(m["id"] for m in profiles.status(prof)["methods"] if m["method"] == "recovery-code")
        vault_cli.api_request({"op": "remove-method", "path": str(prof.path), "current": PASSWORD, "envelope": code_id})
        new = vault_cli.api_request({"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD})["recovery_code"]
        self.assertFalse(any(m.get("unconfirmed") for m in profiles.status(prof)["methods"]))
        self.assertEqual(
            vault_cli.api_request({"op": "confirm-recovery-code", "path": str(prof.path), "current": new}), {"done": True}
        )
        profiles.unlock(prof, recovery_code=new).lock()
        profiles.lock(prof)

    def test_a_settled_replacement_is_recorded_in_the_volume_or_nowhere(self):
        # Review of #187: the settlement at unlock recorded by path; a volume gone between its save and its
        # record got the record in the clear on the bare mount point, and the next unlock was refused.
        prof, old_code = self.encrypted_profile()
        killed = mock.patch.object(vault_cli, "_record", side_effect=SystemExit("killed"))
        with killed, self.assertRaises(SystemExit):
            vault_cli.api_request({"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD})
        box = profiles.container(prof)
        real_save = Vault.save

        def save_then_detach(vault, *args, **kwargs):
            real_save(vault, *args, **kwargs)
            if vault.settled is None and box.mounted():  # the settlement's save: the volume goes away now
                subprocess.run(["fusermount3", "-u", "-z", str(prof.path)], check=True, capture_output=True)

        with mock.patch.object(Vault, "save", save_then_detach):
            vault = profiles.unlock(prof, recovery_code=old_code)
        self.assertEqual(vault.settled, "undone")
        vault.lock()
        box.secure_if_locked()
        self.assertEqual([p.name for p in prof.path.iterdir()], [])  # nothing written in the clear
        profiles.unlock(prof, recovery_code=old_code).lock()  # and it opens, its record and key file agreeing
        self.assertEqual(
            json.loads(box.state_path.read_text())["generation"], json.loads(box.vault_path.read_text())["generation"]
        )
        profiles.lock(prof)

    def test_a_settlement_that_cannot_be_saved_says_so_and_is_tried_again(self):
        # Review of #187, round 2: a full disk at the settlement left both codes working and said nothing.
        prof, old_code = self.encrypted_profile()
        killed = mock.patch.object(vault_cli, "_record", side_effect=SystemExit("killed"))
        with killed, self.assertRaises(SystemExit):
            vault_cli.api_request({"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD})
        full = mock.patch.object(Vault, "save", side_effect=OSError(28, "No space left on device"))
        request = {"op": "unlock", "path": str(prof.path), "method": "recovery-code", "secret": old_code, "autolock": False}
        with full:
            self.assertEqual(vault_cli.api_request(request), {"unlocked": True, "recovery_code": "unsettled"})
        self.assertIsNotNone(json.loads(profiles.container(prof).vault_path.read_text()).get("pending_recovery"))
        profiles.lock(prof)
        self.assertEqual(vault_cli.api_request(request), {"unlocked": True, "recovery_code": "undone"})  # next time
        profiles.lock(prof)

    def test_a_settlement_whose_save_failed_after_writing_says_what_is_on_disk(self):
        # Review of #187, round 3: the save replaced the key file and then failed (syncing its directory); the
        # unlock said "both codes still work" while the old one no longer did.
        prof, old_code = self.encrypted_profile()
        killed = mock.patch.object(vault_cli, "_record", side_effect=SystemExit("killed"))
        with killed, self.assertRaises(SystemExit):
            vault_cli.api_request({"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD})
        real = Vault.save

        def written_then_failed(vault, *args, **kwargs):
            real(vault, *args, **kwargs)
            raise OSError(5, "Input/output error")

        request = {"op": "unlock", "path": str(prof.path), "method": "recovery-code", "secret": old_code, "autolock": False}
        with mock.patch.object(Vault, "save", written_then_failed):
            self.assertEqual(vault_cli.api_request(request), {"unlocked": True, "recovery_code": "undone"})
        self.assertIsNone(json.loads(profiles.container(prof).vault_path.read_text()).get("pending_recovery"))
        profiles.lock(prof)

    def test_a_settlement_that_cannot_be_read_back_says_it_is_not_known(self):
        # Verification of round 3: the save failed after writing and the key file could not be read back either.
        prof, old_code = self.encrypted_profile()
        killed = mock.patch.object(vault_cli, "_record", side_effect=SystemExit("killed"))
        with killed, self.assertRaises(SystemExit):
            vault_cli.api_request({"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD})
        real_save, real_open = Vault.save, open
        state = {"saved": False}

        def written_then_failed(vault, *args, **kwargs):
            real_save(vault, *args, **kwargs)
            state["saved"] = True
            raise OSError(5, "Input/output error")

        def unreadable_after(path, *args, **kwargs):
            if state["saved"] and isinstance(path, (str, os.PathLike)) and Path(path).name == "vault.json":
                raise OSError(5, "Input/output error")
            return real_open(path, *args, **kwargs)

        request = {"op": "unlock", "path": str(prof.path), "method": "recovery-code", "secret": old_code, "autolock": False}
        with mock.patch.object(Vault, "save", written_then_failed), mock.patch("builtins.open", unreadable_after):
            self.assertEqual(vault_cli.api_request(request), {"unlocked": True, "recovery_code": "unknown"})
        profiles.lock(prof)

    def test_a_settlement_whose_key_file_is_then_larger_than_any_is_not_known(self):
        # #841 review: the save failed after the copy was written and left in vault.json a file larger than any key
        # file (put there by hand; load() had taken the copy). It is read back up to the limit, as load() reads it,
        # never whole, and says nothing: not known. Read whole, it parsed and said "undone".
        from nulavio_launcher.vault import core

        prof, old_code = self.encrypted_profile()
        killed = mock.patch.object(vault_cli, "_record", side_effect=SystemExit("killed"))
        with killed, self.assertRaises(SystemExit):
            vault_cli.api_request({"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD})
        real_save, real_open = Vault.save, open
        state = {"saved": False}
        reads = []

        def written_then_failed(vault, *args, **kwargs):
            real_save(vault, *args, **kwargs)
            text = vault.path.read_text()
            vault.path.write_text(text + " " * (core.KEY_FILE_READ_LIMIT + 1 - len(text.encode())))
            state["saved"] = True
            raise OSError(5, "Input/output error")

        class Counted:
            def __init__(self, handle):
                self.handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.handle.close()

            def read(self, size=-1):
                data = self.handle.read(size)
                reads.append(len(data))
                return data

        def counted_after(path, *args, **kwargs):
            handle = real_open(path, *args, **kwargs)
            named = isinstance(path, (str, os.PathLike)) and Path(path).name == "vault.json"
            return Counted(handle) if state["saved"] and named else handle

        request = {"op": "unlock", "path": str(prof.path), "method": "recovery-code", "secret": old_code, "autolock": False}
        with mock.patch.object(Vault, "save", written_then_failed), mock.patch("builtins.open", counted_after):
            self.assertEqual(vault_cli.api_request(request), {"unlocked": True, "recovery_code": "unknown"})
        self.assertTrue(reads)
        self.assertLessEqual(max(reads), core.KEY_FILE_READ_LIMIT + 1)
        profiles.lock(prof)

    def test_a_settlement_saved_but_not_recorded_says_so(self):
        prof, old_code = self.encrypted_profile()
        killed = mock.patch.object(vault_cli, "_record", side_effect=SystemExit("killed"))
        with killed, self.assertRaises(SystemExit):
            vault_cli.api_request({"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD})
        real = storage.Container._check_state

        def check_state(self, vault, volume_fd=None, **kw):
            if vault.settled is not None:  # the settlement's record, after its save: the volume is gone
                raise OSError(107, "Transport endpoint is not connected")
            return real(self, vault, volume_fd, **kw)

        request = {"op": "unlock", "path": str(prof.path), "method": "recovery-code", "secret": old_code, "autolock": False}
        with mock.patch.object(storage.Container, "_check_state", check_state):
            answer = vault_cli.api_request(request)
        self.assertEqual(answer, {"unlocked": True, "recovery_code": "undone", "warning": "not-recorded"})
        profiles.lock(prof)

    def test_the_command_line_confirms_only_the_code_it_showed(self):
        # Review of #187, round 2: while the command waited, another unlock undid the replacement; typing the
        # old code then "confirmed" it and said the old code no longer opened the profile.
        prof, old_code = self.encrypted_profile()

        def typed_back(code):
            vault = profiles.unlock(prof, password=PASSWORD)  # meanwhile: the replacement is undone
            self.assertEqual(vault.settled, "undone")
            vault.lock()
            profiles.lock(prof)
            return old_code

        proc, _new_code = self.replace_from_the_command_line(prof, confirm=typed_back)
        self.assertEqual(proc.returncode, 1)
        out = proc.stdout.read()
        self.assertNotIn("no longer opens", out)
        self.assertIn("was not confirmed", proc.stderr.read())
        profiles.unlock(prof, recovery_code=old_code).lock()  # the old code still opens it, as it was said
        profiles.lock(prof)

    def test_a_failure_before_the_change_is_not_called_saved(self):
        # "Saved, but not recorded" was also the answer when the check before the change failed
        # (a full disk): nothing had been saved, and the old code still opened the profile.
        prof, old_code = self.encrypted_profile()
        box = profiles.container(prof)
        before = box.vault_path.read_bytes()
        full = OSError(28, "No space left on device")
        with (
            mock.patch.object(storage.Container, "_check_state", side_effect=full),
            self.assertRaises(storage.StorageError) as ctx,
        ):
            vault_cli.api_request({"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD})
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertEqual(box.vault_path.read_bytes(), before)
        profiles.unlock(prof, recovery_code=old_code).lock()
        profiles.lock(prof)

    def test_an_unlock_that_waited_for_a_change_is_told_the_key_file_changed(self):
        # Checked against what it had read before the change, it was refused as a rollback
        # ("restored from a backup?").
        prof, _code = self.encrypted_profile()
        box = profiles.container(prof)
        waiting = box.load_vault()
        waiting.unlock_password(PASSWORD)
        self.addCleanup(waiting.lock)
        vault_cli.api_request({"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD})
        with self.assertRaises(storage.StorageError) as ctx:
            box.mount(waiting)
        self.assertEqual(ctx.exception.code, "changed")
        self.assertFalse(box.mounted())
        profiles.unlock(prof, password=PASSWORD).lock()  # read again, it opens
        profiles.lock(prof)

    def test_a_profile_whose_generation_cannot_be_checked_does_not_stay_open(self):
        # The lock file is beside the key file, where whoever puts an old key file back can write.
        prof, old_code = self.encrypted_profile()
        box = profiles.container(prof)
        before = box.vault_path.read_bytes()
        vault_cli.api_request({"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD})
        for path in (box.vault_path, box.vault_path.with_suffix(".json.bak")):
            path.write_bytes(before)
        (box.root / "state.lock").unlink()
        (box.root / "state.lock").mkdir()
        with self.assertRaises(storage.StorageError) as ctx:
            profiles.unlock(prof, recovery_code=old_code)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertFalse(box.mounted())
        self.assertEqual(os.stat(prof.path).st_mode & 0o777, 0o500)
        (box.root / "state.lock").rmdir()
        # A record that cannot be read is no reason to stay open either.
        damaged = mock.patch.object(storage.Container, "_check_state", side_effect=ValueError("damaged"))
        with damaged, self.assertRaises(storage.StorageError) as ctx:
            profiles.unlock(prof, recovery_code=old_code)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertFalse(box.mounted())

    def test_one_change_at_a_time_and_nothing_left_mounted_by_a_killed_one(self):
        prof, _code = self.encrypted_profile()
        box = profiles.container(prof)
        with box._state_lock():
            with self.assertRaises(storage.StorageError) as ctx, box._state_lock(wait=0.3):
                self.fail("two holders")
            self.assertEqual(ctx.exception.code, "busy")
            # What a killed change left behind: the volume mounted at a maintenance directory.
            left = box.root / "maintenance-left"
            left.mkdir(mode=0o700)
            vault = box.load_vault()
            vault.unlock_password(PASSWORD)
            self.addCleanup(vault.lock)
            box._gocryptfs(["-q", "-nosyslog", str(box.cipher), str(left)], storage.storage_password(vault))
            profiles.container(prof)  # a change is running (the lock is held): it is left alone
            self.assertIn(str(left), storage.mounted_paths())
        profiles.container(prof)  # every use of the profile comes here: now it is cleared
        self.assertNotIn(str(left), storage.mounted_paths())
        self.assertFalse(left.exists())

    def test_every_question_is_asked_before_the_volume_is_mounted(self):
        prof, _code = self.encrypted_profile()
        box = profiles.container(prof)
        asked = []

        def read_secret(prompt, **_kwargs):
            asked.append((prompt.split()[0], [p.name for p in box.root.glob("maintenance-*")]))
            return PASSWORD if prompt.startswith("Current") else "a second password"

        args = mock.Mock(vault_cmd="add-password", password_stdin=False, path=str(prof.path))
        with mock.patch.object(vault_cli, "read_secret", read_secret), mock.patch("builtins.print"):
            self.assertEqual(vault_cli._change(args), 0)
        self.assertEqual(asked, [("Current", []), ("New", [])])
        profiles.unlock(prof, password="a second password").lock()
        profiles.lock(prof)

    def test_a_method_changed_while_unlocked_is_recorded_through_the_profiles_own_mount(self):
        prof, _code = self.encrypted_profile()
        box = profiles.container(prof)
        profiles.unlock(prof, password=PASSWORD).lock()
        before = box.vault_path.read_bytes()
        with mock.patch.object(storage.tempfile, "mkdtemp", side_effect=AssertionError("a second mount")):
            vault_cli.api_request({"op": "new-recovery-code", "path": str(prof.path), "current": PASSWORD})
        state = json.loads(box.state_path.read_text())
        self.assertEqual(state["generation"], json.loads(box.vault_path.read_text())["generation"])
        self.assertTrue(box.mounted())  # still unlocked: the change does not lock it
        profiles.lock(prof)
        box.vault_path.write_bytes(before)
        with self.assertRaises(storage.StorageError) as ctx:
            profiles.unlock(prof, password=PASSWORD)
        self.assertEqual(ctx.exception.code, "rollback")

    def test_lock_on_exit_watches_only_a_protected_profile(self):
        """UX4 "Bloquear agora" for the profile open in the browser: a watcher locks it once the engine is gone."""
        plain = self.tmp / "plain"
        plain.mkdir()
        self.assertEqual(self.api({"op": "lock-on-exit", "path": str(plain)}), {"error": "not-encrypted"})
        path = self.tmp / "aberto"
        path.mkdir()
        self.api({"op": "encrypt", "path": str(path), "password": PASSWORD})
        from nulavio_launcher.vault import cli as vault_cli

        with mock.patch.object(vault_cli, "spawn_autolock") as spawn:
            self.assertEqual(vault_cli.api_request({"op": "lock-on-exit", "path": str(path)}), {"watching": True})
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.args[0].path, path)

    def test_forget_before_deletion(self):
        path = self.tmp / "gone"
        path.mkdir()
        self.api({"op": "encrypt", "path": str(path), "password": PASSWORD})
        self.api({"op": "unlock", "path": str(path), "method": "password", "secret": PASSWORD, "autolock": False})
        self.assertEqual(self.api({"op": "forget", "path": str(path)}), {"error": "unlocked"})
        self.api({"op": "lock", "path": str(path)})
        self.assertEqual(self.api({"op": "forget", "path": str(path)}), {"forgotten": True})
        self.assertFalse(storage.Container(path).root.exists())
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o700)  # an empty, deletable folder is all that is left

    def test_bad_requests(self):
        for request in (
            {"op": "status"},
            {"op": "status", "path": "relative/dir"},
            {"op": "explode", "path": "/x"},
            {"op": "unlock", "path": str(self.tmp), "method": "telepathy"},
        ):
            self.assertIn("error", self.api(request))
        too_big = self.nulavio("vault", "api", stdin="{" + " " * (70 * 1024) + "}")
        self.assertEqual(json.loads(too_big.stdout), {"error": "bad-request"})
        self.assertEqual(json.loads(self.nulavio("vault", "api", stdin="not json").stdout)["error"], "failed")

    def test_secrets_never_reach_argv_or_logs(self):
        path = self.tmp / "p"
        path.mkdir()
        self.api({"op": "encrypt", "path": str(path), "password": PASSWORD})
        log = self.home / "state" / "launcher.log"
        self.assertNotIn(PASSWORD, log.read_text() if log.exists() else "")

    def test_autolock_after_the_profile_closes(self):
        path = self.tmp / "q"
        path.mkdir()
        self.api({"op": "encrypt", "path": str(path), "password": PASSWORD})
        self.api({"op": "unlock", "path": str(path), "method": "password", "secret": PASSWORD})  # starts the watcher
        box = storage.Container(path)
        self.assertTrue(box.mounted())
        env = self.fake_engine()
        engine = subprocess.Popen([env["NULAVIO_ENGINE"], "--profile", str(path)], env=env)
        wait_for(lambda: (path / "lock").is_symlink())
        time.sleep(1)
        self.assertTrue(box.mounted())  # still open while the engine runs
        self.stop_file.touch()
        engine.wait(10)
        wait_for(lambda: not box.mounted(), timeout=20)
        self.assertEqual(list(path.iterdir()), [])

    def test_autolock_when_nobody_opens_it(self):
        path = self.tmp / "r"
        path.mkdir()
        self.api({"op": "encrypt", "path": str(path), "password": PASSWORD})
        self.api({"op": "unlock", "path": str(path), "method": "password", "secret": PASSWORD, "autolock": False})
        prof = profile.Profile(name="r", path=path)
        self.assertEqual(profiles.autolock(prof, grace=0.5, poll=0.1), "unused")
        self.assertFalse(storage.Container(path).mounted())

    def test_autolock_follows_an_engine_that_takes_the_profile_while_it_locks(self):
        """An engine that takes the profile while the watcher is still unmounting (the last engine's helpers holding a
        file) is followed like the first one: the volume stays mounted and shown as unlocked while it runs, and is
        locked once it is gone."""
        path = self.tmp / "taken"
        path.mkdir()
        self.api({"op": "encrypt", "path": str(path), "password": PASSWORD})
        self.api({"op": "unlock", "path": str(path), "method": "password", "secret": PASSWORD, "autolock": False})
        box = storage.Container(path)
        prof = profile.Profile(name="taken", path=path)
        looks = []
        real_running_pid = prof.running_pid

        def running_pid(**kwargs):
            looks.append(1)
            return real_running_pid(**kwargs)

        prof.running_pid = running_pid
        unmounting = threading.Event()
        real_unmount = storage.Container.unmount

        def unmount(container, *args, **kwargs):
            unmounting.set()
            return real_unmount(container, *args, **kwargs)

        held = open(path / "closing-helper.txt", "w")  # noqa: SIM115 - the last engine's helper, still closing a file
        result: list = []
        with mock.patch.object(storage.Container, "unmount", unmount):
            thread = threading.Thread(target=lambda: result.append(profiles.autolock(prof, grace=0.3, poll=0.1)), daemon=True)
            thread.start()
            self.assertTrue(unmounting.wait(10), "the watcher never began to lock")
            env = self.fake_engine()
            engine = subprocess.Popen([env["NULAVIO_ENGINE"], "--profile", str(path)], env=env)
            self.addCleanup(lambda: engine.poll() is None and engine.kill())
            wait_for(lambda: real_running_pid())
            held.close()
            seen = len(looks)
            wait_for(lambda: len(looks) > seen + 5 or not box.mounted())
            self.assertTrue(box.mounted(), "the volume went while an engine was using it")
            self.assertTrue(profiles.status(prof)["running"])
            self.assertTrue(thread.is_alive())
            self.stop_file.touch()
            engine.wait(10)
            thread.join(30)
        self.assertEqual(result, ["closed"])
        self.assertFalse(box.mounted())
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o500)

    def test_an_agents_engine_starts_under_the_profiles_state_lock(self):
        """ProfileTarget checks a protected profile and starts its engine under the profile's state lock, the one the
        auto-lock watcher locks under: while it is held elsewhere, the agent is refused and nothing is written."""
        from nulavio_launcher.ai import workspace

        path = self.tmp / "agent"
        path.mkdir()
        self.api({"op": "encrypt", "path": str(path), "password": PASSWORD})
        self.api({"op": "unlock", "path": str(path), "method": "password", "secret": PASSWORD, "autolock": False})
        box = storage.Container(path)
        target = workspace.ProfileTarget("ag-1", "Trabalho", path, downloads_dir=self.tmp / "dl")

        def starting(timeout=60.0):
            with self.assertRaises(storage.StorageError), box._state_lock(wait=0):
                pass  # held by the start itself
            return "bidi"

        with mock.patch.object(workspace.Workspace, "start", side_effect=starting) as started:
            with box._state_lock(), self.assertRaises(workspace.TargetError) as refused:
                target.start()
            self.assertEqual(refused.exception.code, "profile-busy")
            started.assert_not_called()
            self.assertFalse((path / "user.js").exists())
            self.assertEqual(target.start(), "bidi")
            started.assert_called_once()
        with box._state_lock(wait=0):
            pass  # and released once the engine runs

    def short_lived_engine(self, path: Path, *, killed: bool) -> None:
        """An engine that takes the lock and is gone again within a tenth of a second: killed (the lock
        stays behind) or quitting (it removes the lock), between two looks of the watcher (#277)."""
        script = 'ln -s "127.0.0.1:+$$" "$1/lock"; sleep 0.1; ' + ("kill -9 $$" if killed else 'rm -f "$1/lock"')
        subprocess.run(["/bin/sh", "-c", script, "sh", str(path)], check=False, timeout=10)  # the path as $1 (#1004)

    def watch(self, path: Path, name: str, grace: float = 30.0) -> tuple[list, threading.Thread]:
        """The watcher, started and past its first look before the engine comes. It looks every 5 s, so an
        engine that lives a tenth of a second is never running when it looks: polling alone cannot see it."""
        prof = profile.Profile(name=name, path=path)
        result: list = []
        first_look = threading.Event()
        real_running_pid = prof.running_pid

        def running_pid(**kwargs):
            pid = real_running_pid(**kwargs)
            first_look.set()
            return pid

        prof.running_pid = running_pid
        thread = threading.Thread(target=lambda: result.append(profiles.autolock(prof, grace=grace, poll=5.0)), daemon=True)
        thread.start()
        self.assertTrue(first_look.wait(10), "the watcher never looked")
        return result, thread

    def test_autolock_sees_an_engine_that_lived_under_half_a_second(self):
        for killed in (False, True):
            with self.subTest(killed=killed):
                path = self.tmp / f"short-{int(killed)}"
                path.mkdir()
                self.api({"op": "encrypt", "path": str(path), "password": PASSWORD})
                self.api({"op": "unlock", "path": str(path), "method": "password", "secret": PASSWORD, "autolock": False})
                result, thread = self.watch(path, f"short-{int(killed)}")
                started = time.monotonic()
                self.short_lived_engine(path, killed=killed)
                thread.join(20)
                self.assertEqual(result, ["closed"], "the watcher waited out its grace")
                self.assertLess(time.monotonic() - started, 20)
                self.assertFalse(storage.Container(path).mounted())

    def test_autolock_without_inotify_still_sees_a_lock_a_killed_engine_left(self):
        path = self.tmp / "no-inotify"
        path.mkdir()
        self.api({"op": "encrypt", "path": str(path), "password": PASSWORD})
        self.api({"op": "unlock", "path": str(path), "method": "password", "secret": PASSWORD, "autolock": False})
        with mock.patch.object(profiles.ctypes, "CDLL", side_effect=OSError("no libc here")):
            result, thread = self.watch(path, "no-inotify")
            self.short_lived_engine(path, killed=True)
            thread.join(20)
        self.assertEqual(result, ["closed"])
        self.assertFalse(storage.Container(path).mounted())

    def test_a_lock_left_a_moment_before_the_watcher_started_is_not_an_engine_that_came(self):
        """A crash just before the profile was unlocked again leaves a lock younger than a second: still old."""
        path = self.tmp / "recent-stale"
        path.mkdir()
        self.api({"op": "encrypt", "path": str(path), "password": PASSWORD})
        self.api({"op": "unlock", "path": str(path), "method": "password", "secret": PASSWORD, "autolock": False})
        os.symlink("127.0.0.1:+999999", path / "lock")
        with mock.patch.object(profiles.ctypes, "CDLL", side_effect=OSError("no libc here")):  # the fallback alone
            self.assertEqual(profiles.autolock(profile.Profile(name="recent-stale", path=path), grace=2.0, poll=0.2), "unused")

    def test_a_lock_left_from_an_earlier_session_is_not_an_engine_that_came(self):
        path = self.tmp / "stale"
        path.mkdir()
        self.api({"op": "encrypt", "path": str(path), "password": PASSWORD})
        self.api({"op": "unlock", "path": str(path), "method": "password", "secret": PASSWORD, "autolock": False})
        os.symlink("127.0.0.1:+999999", path / "lock")
        an_hour_ago = time.time() - 3600
        os.utime(path / "lock", (an_hour_ago, an_hour_ago), follow_symlinks=False)
        prof = profile.Profile(name="stale", path=path)
        started = time.monotonic()
        self.assertEqual(profiles.autolock(prof, grace=2.0, poll=0.2), "unused")  # the grace, not the old lock, ended it
        self.assertGreaterEqual(time.monotonic() - started, 2.0)


class LaunchHoldTest(StorageCase):
    """#1108: the Shell starts an engine on a profile it read as unlocked (the chooser at start-up, the profile menus,
    routing) with nothing of the launcher's in between. An auto-lock watcher whose grace period ended in that moment, or
    one closing the profile whose engine had just exited, saw no engine, unmounted, and the engine started on the bare,
    read-only folder. The helper's `hold-for-engine` now holds the profile's state lock, which the watcher unmounts
    under, from a look that finds the volume open until an engine holds the profile, as an agent's engine start does."""

    def api(self, request: dict) -> dict:
        result = self.nulavio("vault", "api", stdin=json.dumps(request))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def unlocked(self) -> tuple[profile.Profile, storage.Container]:
        """A protected profile left unlocked with no engine (as `nulavio vault unlock` leaves it), and its container."""
        prof, _ = self.encrypted_profile()
        profiles.unlock(prof, password=PASSWORD).lock()
        box = profiles.container(prof)
        self.assertEqual(box.mount_kinds(), (True, False))
        self.addCleanup(lambda: profiles.lock(prof) if box.mounted() else None)
        return prof, box

    def assert_state_lock_free(self, box: storage.Container) -> None:
        def free() -> bool:
            try:
                with box._state_lock(wait=0):
                    return True
            except storage.StorageError:
                return False

        wait_for(free, timeout=30)

    def test_the_watchers_unmount_waits_for_the_engine_the_shell_starts_and_then_follows_it(self):
        """The watcher's unmount comes between the Shell's look (the hold) and the engine's start. On main the helper
        had no such operation, and the watcher locked the profile under the starting engine."""
        prof, box = self.unlocked()
        self.assertEqual(self.api({"op": "hold-for-engine", "path": str(prof.path)}), {"held": True})
        # The watcher's unmount, its grace period over with no engine yet: it waits for the state lock the hold keeps.
        waiting = threading.Event()
        real_flock = storage.fcntl.flock

        def flock(fd, how):
            try:
                return real_flock(fd, how)
            except BlockingIOError:
                if threading.current_thread() is watcher:
                    waiting.set()
                raise

        outcome: list = []
        watcher = threading.Thread(
            target=lambda: outcome.append(
                profiles._unmount_unless_taken(box, prof, profiles._Engine(prof, box, grace=5.0), wait=5.0)[0]
            )
        )
        with mock.patch.object(storage.fcntl, "flock", flock):
            watcher.start()
            self.assertTrue(waiting.wait(30))  # held off by the hold, before it looked for an engine
            self.assertEqual(box.mount_kinds(), (True, False))
            # The engine the Shell starts takes the profile: its .parentlock, then its lock link.
            pid, end = hold_parentlock(self, prof.path)
            (prof.path / "lock").symlink_to(f"127.0.1.1:+{pid}")
            watcher.join(60)
        self.assertFalse(watcher.is_alive())
        self.assertEqual(outcome, ["taken"])  # followed as the profile's engine, never unmounted under it
        self.assertEqual(box.mount_kinds(), (True, False))
        self.assert_state_lock_free(box)  # the hold let go once the engine had the profile
        end()
        (prof.path / "lock").unlink()
        self.assertEqual(profiles._unmount_unless_taken(box, prof, profiles._Engine(prof, box, grace=5.0), wait=5.0)[0], "locked")

    def test_a_hold_after_the_watcher_locked_the_profile_answers_locked_and_holds_nothing(self):
        """The watcher came first: the volume is gone by the hold, which says so ("locked"; the Shell's launch becomes
        an unlock) and starts nothing; the folder stays read-only and the state lock is free at once."""
        prof, box = self.unlocked()
        self.assertEqual(profiles._unmount_unless_taken(box, prof, profiles._Engine(prof, box, grace=5.0), wait=5.0)[0], "locked")
        self.assertEqual(self.api({"op": "hold-for-engine", "path": str(prof.path)}), {"error": "locked"})
        self.assertEqual(box.mount_kinds(), (False, False))
        self.assertEqual(mode(prof.path), 0o500)
        with box._state_lock(wait=0):
            pass

    def test_a_hold_refuses_what_it_cannot_hold_and_lets_go_when_no_engine_comes(self):
        prof, box = self.unlocked()
        ready: list = []
        events: list = []
        with mock.patch.object(log, "event", lambda name, **fields: events.append((name, fields))):
            # No engine within its time (its start failed): the lock goes, and that is logged.
            self.assertEqual(profiles.hold_for_engine(prof, ready=lambda: ready.append(1), hold=0.3, poll=0.05), "unused")
        self.assertEqual((ready, events), ([1], [("vault.launch-hold-unused", {"profile": prof.name})]))
        self.assert_state_lock_free(box)
        # Another change (or the watcher's own unmount) holds the state lock past the hold's wait: "busy", not ready.
        with box._state_lock(wait=0), self.assertRaises(storage.StorageError) as ctx:
            profiles.hold_for_engine(prof, ready=lambda: ready.append(2), wait=0.3)
        self.assertEqual(ctx.exception.code, "busy")
        # Another file system at the folder, alone or over or under the volume, or a mount table that cannot be read:
        # refused as `nulavio run` and an agent's start refuse it, never held for an engine.
        for found in ((True, True), (False, True), OSError("the mount table")):
            with self.subTest(found=found):
                kwargs = {"side_effect": found} if isinstance(found, OSError) else {"return_value": found}
                with (
                    mock.patch.object(storage.Container, "mount_kinds", **kwargs),
                    self.assertRaises(storage.StorageError) as ctx,
                ):
                    profiles.hold_for_engine(prof, ready=lambda: ready.append(3))
                self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertEqual(ready, [1])
        self.assert_state_lock_free(box)
        # An engine already there when it looks: held, then let go at once.
        pid, end = hold_parentlock(self, prof.path)
        (prof.path / "lock").symlink_to(f"127.0.1.1:+{pid}")
        self.assertEqual(profiles.hold_for_engine(prof, ready=lambda: ready.append(4)), "taken")
        self.assertEqual(ready, [1, 4])
        end()
        (prof.path / "lock").unlink()


class MigrationUnderLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nv-miglock-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_encrypt_existing_refuses_a_profile_opened_before_the_migration_lock_was_taken(self):
        """#1037, #1471: encrypt_existing() rechecks running_pid(strict=True) under _migration_lock before recording
        or renaming P, so an engine (or AI Bridge start) that opened the profile while protection waited for the lock
        never has its live profile moved underneath it."""
        prof_dir = self.tmp / "plain"
        prof_dir.mkdir()
        (prof_dir / "prefs.js").write_text("// ok\n", encoding="utf-8")
        box = storage.Container(prof_dir)
        vault = core.Vault.create(box.vault_path)
        self.addCleanup(vault.lock)
        vault.add_password("test-passphrase-for-migration-check")

        def running_pid(*, strict):
            # A separate open must still contend with the migration lock at the instant of the check.
            lock = prof_dir.with_name(prof_dir.name + ".migrating.lock")
            with lock.open("rb") as contender, self.assertRaises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return 4242

        with (
            mock.patch.object(profile.Profile, "running_pid", side_effect=running_pid) as check_pid,
            self.assertRaises(profile.ProfileInUse) as ctx,
        ):
            storage.encrypt_existing(prof_dir, vault)
        self.assertIn("is open", str(ctx.exception))
        check_pid.assert_called_once_with(strict=True)
        self.assertTrue(prof_dir.is_dir())
        self.assertFalse(prof_dir.with_name(prof_dir.name + ".plaintext-migrating").exists())
        self.assertFalse(box.root.exists())

        with (
            mock.patch.object(profile.Profile, "running_pid", side_effect=OSError(errno.EIO, "io error")),
            self.assertRaises(storage.StorageError) as ctx,
        ):
            storage.encrypt_existing(prof_dir, vault)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertTrue(prof_dir.is_dir())
        self.assertFalse(prof_dir.with_name(prof_dir.name + ".plaintext-migrating").exists())

    def test_a_waiter_on_the_old_inode_can_proceed_even_if_an_older_engine_keeps_its_copy(self):
        # A child without patch 0018 keeps its copy until exit. The Bridge may have finished starting it much earlier.
        folder = self.tmp / "work"
        folder.mkdir()
        lock = self.tmp / "work.migrating.lock"
        fd = storage._migration_lock(folder, wait=False)
        self.assertIsNotNone(fd)
        with os.fdopen(os.dup(fd), "rb") as child, lock.open("rb") as waiter:
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(waiter, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                storage._release(folder, fd)
            self.assertFalse(lock.exists())
            self.assertEqual(os.fstat(child.fileno()).st_ino, os.fstat(waiter.fileno()).st_ino)
            # A blocked waiter can now wake, see the unlink, and look up the current inode.
            fcntl.flock(waiter, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_release_closes_the_migration_lock_descriptor_even_when_unlink_fails(self):
        """#1471 review: a failing unlink in _release() must still close the fd so the flock is never leaked."""
        prof_dir = self.tmp / "plain"
        prof_dir.mkdir()
        fd = storage._migration_lock(prof_dir, wait=False)
        self.assertIsNotNone(fd)
        with (
            mock.patch.object(Path, "unlink", side_effect=OSError(errno.EACCES, "denied")),
            self.assertRaises(OSError),
        ):
            storage._release(prof_dir, fd)
        # Descriptor must be closed (EBADF on fstat) and a fresh lock acquisition must succeed.
        with self.assertRaises(OSError) as closed_err:
            os.fstat(fd)
        self.assertEqual(closed_err.exception.errno, errno.EBADF)
        fd2 = storage._migration_lock(prof_dir, wait=False)
        self.assertIsNotNone(fd2)
        storage._release(prof_dir, fd2)


# A stand-in for a confined engine (StartHoldTest): it waits for `go`, then takes a profile lock as an engine does (a
# POSIX write lock over the whole of .parentlock, then the `+` lock link), and runs until `stop` is there. With a third
# file name, it starts a process of its own first that keeps the descriptors it was given, writes that one's PID
# there, and exits at once (bubblewrap's monitor gone, its process inside still holding the lock's copy).
STAND_IN = """
import fcntl, os, subprocess, sys, time
folder, go, stop = sys.argv[1:4]
if len(sys.argv) > 4:
    kept = [int(fd) for fd in os.listdir('/proc/self/fd') if int(fd) > 2]
    inner = subprocess.Popen([sys.executable, '-I', '-c', 'import time\\nwhile True: time.sleep(1)'], pass_fds=kept)
    open(sys.argv[4], 'w').write(str(inner.pid))
    sys.exit(0)
while not os.path.exists(go):
    if os.path.exists(stop):
        sys.exit(0)
    time.sleep(0.01)
fd = os.open(os.path.join(folder, '.parentlock'), os.O_RDWR | os.O_CREAT, 0o600)
fcntl.lockf(fd, fcntl.LOCK_EX)
os.symlink('127.0.0.1:+%d' % os.getpid(), os.path.join(folder, 'lock'))
while not os.path.exists(stop):
    time.sleep(0.01)
"""


class StartHoldTest(unittest.TestCase):
    """#1561: a confined start's hold of the protection's lock beside P (storage.hold_for_start, StartHold). The lock is
    held from before `nulavio run --confined` looks inside P until its engine holds P's lock; what that run saw is read
    again under it; and once bubblewrap has a copy of the lock (`--sync-fd`), it is let go only when our engine has P
    or nothing else can hold it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nv-starthold-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = self.tmp / "work"
        self.path.mkdir(mode=0o700)
        self.name = self.tmp / "work.migrating.lock"
        self.staging = self.tmp / "work.plaintext-migrating"

    def free(self) -> bool:
        """Whether another taker gets the lock now (it is let go again at once)."""
        fd = storage._migration_lock(self.path, wait=False)
        if fd is None:
            return False
        storage._release(self.path, fd)
        return True

    def named_inode(self) -> int | None:
        try:
            return os.stat(self.name, follow_symlinks=False).st_ino
        except FileNotFoundError:
            return None

    def stand_in(self, hold: storage.StartHold, *extra: str, go: bool = False) -> tuple[subprocess.Popen, Path, Path]:
        """The stand-in engine, started as confine.start() starts bubblewrap: with a copy of the hold's lock."""
        go_file, stop = self.tmp / "go", self.tmp / "stop"
        if go:
            go_file.touch()
        hold.spawning = True
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", STAND_IN, str(self.path), str(go_file), str(stop), *extra], pass_fds=(hold.fd,)
        )
        hold.child = child

        def end() -> None:
            stop.touch()
            if child.poll() is None:
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()

        self.addCleanup(end)
        return child, go_file, stop

    def hand_over_in_thread(self, hold: storage.StartHold) -> threading.Thread:
        thread = threading.Thread(target=hold.hand_over, kwargs={"interval": 0.01})
        thread.start()
        self.addCleanup(thread.join, 30)
        return thread

    def read(self) -> mock._patch:
        """Profile.running_pid, counted: `self.reads` lists what each of hand_over()'s reads gave."""
        self.reads: list = []
        real = profile.Profile.running_pid

        def running_pid(prof, *args, **kwargs):
            try:
                found = real(prof, *args, **kwargs)
            except OSError as exc:
                self.reads.append(exc)
                raise
            self.reads.append(found)
            return found

        return mock.patch.object(profile.Profile, "running_pid", autospec=True, side_effect=running_pid)

    def read_again(self, times: int = 5) -> None:
        """Wait until hand_over() has read P's lock `times` more times."""
        seen = len(self.reads)
        wait_for(lambda: len(self.reads) >= seen + times)

    def test_a_free_lock_is_held_then_let_go_with_its_name_once(self):
        hold = storage.hold_for_start(self.path, protected=False)
        self.assertIsNotNone(hold.fd)
        self.assertEqual(self.named_inode(), os.fstat(hold.fd).st_ino)
        self.assertFalse(self.free())
        hold.release()
        self.assertIsNone(self.named_inode())
        self.assertTrue(self.free())
        hold.release()  # once only: nothing to do the second time
        self.assertIsNone(hold.fd)

    def test_a_lock_held_by_another_process_refuses_after_the_wait(self):
        held = storage._migration_lock(self.path, wait=False)
        self.addCleanup(storage._release, self.path, held)
        inode = os.fstat(held).st_ino
        started = time.monotonic()
        with self.assertRaises(storage.MigrationBusy) as refused:
            storage.hold_for_start(self.path, protected=False, wait=0.2)
        self.assertGreaterEqual(time.monotonic() - started, 0.2)
        self.assertEqual(refused.exception.code, "migration-busy")
        self.assertEqual(self.named_inode(), inode)  # the holder's lock is left as it is
        self.assertFalse(self.free())
        with mock.patch.object(storage, "MIGRATION_WAIT", 0.1), self.assertRaises(storage.MigrationBusy):
            storage.hold_for_start(self.path, protected=False)  # the wait is MIGRATION_WAIT when none is given

    def test_a_holder_that_lets_go_during_the_wait_gives_the_lock(self):
        held = storage._migration_lock(self.path, wait=False)
        timer = threading.Timer(0.2, storage._release, (self.path, held))
        timer.start()
        self.addCleanup(timer.join)
        hold = storage.hold_for_start(self.path, protected=False, wait=10)
        self.addCleanup(hold.release)
        self.assertIsNotNone(hold.fd)
        self.assertEqual(self.named_inode(), os.fstat(hold.fd).st_ino)

    def test_a_staged_entry_seen_under_the_lock_refuses_and_is_left(self):
        def folder():
            self.staging.mkdir()
            (self.staging / "staged.txt").write_text("staged")

        for make in (folder, lambda: self.staging.symlink_to("nowhere")):
            with self.subTest(make):
                make()
                with self.assertRaises(storage.ChangedWhileStarting) as refused:
                    storage.hold_for_start(self.path, protected=False)
                self.assertEqual(refused.exception.code, "changed-while-starting")
                self.assertTrue(os.path.lexists(self.staging))
                self.assertIsNone(self.named_inode())
                self.assertTrue(self.free())
                if self.staging.is_symlink():
                    self.staging.unlink()
                else:
                    shutil.rmtree(self.staging)

    def test_a_staged_folder_made_by_the_holder_it_waited_for_refuses(self):
        # A protection that renamed P away while this start waited for its lock (killed then, or its undo pending).
        held = storage._migration_lock(self.path, wait=False)

        def protect_and_stop() -> None:
            self.staging.mkdir()
            storage._release(self.path, held)

        timer = threading.Timer(0.2, protect_and_stop)
        timer.start()
        self.addCleanup(timer.join)
        with self.assertRaises(storage.ChangedWhileStarting):
            storage.hold_for_start(self.path, protected=False, wait=10)
        self.assertTrue(self.staging.is_dir())
        self.assertTrue(self.free())

    def test_a_key_file_that_came_or_went_refuses(self):
        root = storage.Container(self.path).root
        root.mkdir(mode=0o700)
        hold = storage.hold_for_start(self.path, protected=False)  # an empty P.vault: still a plain profile
        hold.release()
        with self.assertRaises(storage.ChangedWhileStarting):
            storage.hold_for_start(self.path, protected=True)  # protected when `nulavio run` looked, not now
        self.assertTrue(self.free())
        storage.Container(self.path).vault_path.write_text("{}")
        with self.assertRaises(storage.ChangedWhileStarting):
            storage.hold_for_start(self.path, protected=False)  # protected since `nulavio run` looked
        self.assertTrue(self.free())
        hold = storage.hold_for_start(self.path, protected=True)
        self.assertIsNotNone(hold.fd)
        hold.release()
        self.assertIsNone(self.named_inode())

    def test_a_look_up_that_fails_under_the_lock_is_storage_failed_and_lets_go(self):
        real = os.lstat

        def lstat(path, *args, **kwargs):
            if Path(path) == self.staging:
                raise OSError(errno.EIO, "I/O error")
            return real(path, *args, **kwargs)

        with mock.patch.object(storage.os, "lstat", side_effect=lstat), self.assertRaises(storage.StorageError) as refused:
            storage.hold_for_start(self.path, protected=False)
        self.assertEqual(refused.exception.code, "storage-failed")
        self.assertIsNone(self.named_inode())
        self.assertTrue(self.free())

    def test_a_link_at_the_lock_path_is_storage_failed(self):
        target = self.tmp / "elsewhere"
        self.name.symlink_to(target)
        with self.assertRaises(storage.StorageError) as refused:
            storage.hold_for_start(self.path, protected=False)
        self.assertEqual(refused.exception.code, "storage-failed")
        self.assertTrue(self.name.is_symlink())
        self.assertFalse(target.exists())

    def test_a_parent_that_cannot_be_written_gives_a_hold_without_a_lock_as_patch_0018_does(self):
        denied = mock.patch.object(storage, "_migration_lock", side_effect=PermissionError(errno.EACCES, "denied"))
        with denied, mock.patch.object(storage.os, "access", return_value=False):
            hold = storage.hold_for_start(self.path, protected=False)
            self.assertIsNone(hold.fd)
            hold.release()
            for entry in (self.name, self.staging):
                with self.subTest(entry):
                    entry.touch()
                    with self.assertRaises(storage.StorageError) as refused:
                        storage.hold_for_start(self.path, protected=False)
                    self.assertEqual(refused.exception.code, "storage-failed")
                    entry.unlink()
        with denied, mock.patch.object(storage.os, "access", return_value=True), self.assertRaises(storage.StorageError):
            storage.hold_for_start(self.path, protected=False)  # a parent that can be written: refused, as any other

    def test_a_linked_profile_folder_is_locked_beside_the_folder_it_leads_to(self):
        # `nulavio run` follows a link at P; a protection of the folder it leads to (by that folder's own name, or by
        # `nulavio vault --path`, which resolves it) and patch 0018 lock beside that folder, not beside the link.
        link = self.tmp / "linked"
        link.symlink_to(self.path)
        hold = storage.hold_for_start(link, protected=False)
        self.addCleanup(hold.release)
        self.assertEqual(hold.path, self.path.resolve())
        self.assertEqual(self.named_inode(), os.fstat(hold.fd).st_ino)
        self.assertFalse(os.path.lexists(self.tmp / "linked.migrating.lock"))
        self.assertFalse(self.free(), "a protection of the folder itself would not wait")
        hold.release()
        self.assertIsNone(self.named_inode())
        self.assertTrue(self.free())
        # Beside the link's name: what `nulavio run` saw changed. Beside the folder it leads to: an interrupted
        # protection of that folder, which starting the link never settles, and the refusal says so.
        for staged, refused in (
            (self.staging, storage.LinkTargetUnsettled),
            (self.tmp / "linked.plaintext-migrating", storage.ChangedWhileStarting),
        ):
            with self.subTest(staged=staged.name):
                staged.mkdir()
                with self.assertRaises(refused):
                    storage.hold_for_start(link, protected=False)
                self.assertTrue(staged.is_dir())
                staged.rmdir()
                self.assertIsNone(self.named_inode())
                self.assertTrue(self.free())
        # The key file is looked for beside the name `nulavio run` looked at: the link's.
        storage.Container(link).root.mkdir(mode=0o700)
        storage.Container(link).vault_path.write_text("{}")
        storage.hold_for_start(link, protected=True).release()
        with self.assertRaises(storage.ChangedWhileStarting):
            storage.hold_for_start(link, protected=False)
        self.assertTrue(self.free())

    def test_an_interrupted_protection_of_a_linked_folder_says_where_to_settle_it(self):
        link = self.tmp / "linked"
        link.symlink_to(self.path)
        self.staging.mkdir()
        with self.assertRaises(storage.LinkTargetUnsettled) as refused:
            storage.hold_for_start(link, protected=False)
        self.assertEqual(refused.exception.code, "link-target-unsettled")
        said = vault_cli.refusal(refused.exception, str(refused.exception))
        self.assertEqual(said, vault_cli.MESSAGES["link-target-unsettled"])
        self.assertIn("the folder it leads to", said)
        self.assertIn("nulavio vault status --path", said)
        self.assertTrue(self.staging.is_dir())
        self.assertIsNone(self.named_inode())
        self.assertTrue(self.free())

    def test_a_protection_of_a_linked_folder_that_ends_during_the_wait_refuses(self):
        # The key file beside the folder the link leads to is looked at before the wait and again under the lock.
        link = self.tmp / "linked"
        link.symlink_to(self.path)
        root = storage.Container(self.path).root

        def protect() -> None:  # renamed away, key file written, copied, staged copy deleted
            root.mkdir(mode=0o700)
            storage.Container(self.path).vault_path.write_text("{}")

        def finish() -> None:  # one already past its rename and key file when this start looked
            self.staging.rmdir()

        def undo() -> None:  # an undo of an interrupted one, by the folder's own name
            self.staging.rmdir()
            shutil.rmtree(root)

        for name, before, during in (
            ("protected", lambda: None, protect),
            ("finished", lambda: (protect(), self.staging.mkdir()), finish),
            ("undone", lambda: (protect(), self.staging.mkdir()), undo),
        ):
            shutil.rmtree(root, ignore_errors=True)
            shutil.rmtree(self.staging, ignore_errors=True)
            with self.subTest(name):
                before()
                held = storage._migration_lock(self.path, wait=False)

                def end(held=held, during=during) -> None:
                    during()
                    storage._release(self.path, held)

                timer = threading.Timer(0.2, end)
                timer.start()
                self.addCleanup(timer.join)
                with self.assertRaises(storage.ChangedWhileStarting):
                    storage.hold_for_start(link, protected=False, wait=10)
                timer.join()
                self.assertIsNone(self.named_inode())
                self.assertTrue(self.free())
        shutil.rmtree(root, ignore_errors=True)
        # A folder protected before this start looked is started through the link as before #1561 (a plain start).
        protect()
        hold = storage.hold_for_start(link, protected=False)
        self.assertIsNotNone(hold.fd)
        hold.release()
        self.assertTrue(self.free())

    def test_a_link_at_p_that_cannot_be_followed_is_refused_before_any_lock(self):
        # The folder it leads to may be one its own protection renamed away and is putting back under that folder's
        # lock (mounted, then copied into): a lock beside the link's name would not wait for it.
        loop = self.tmp / "loop"
        loop.symlink_to(loop)
        (self.tmp / "nowhere").symlink_to(self.tmp / "nothing")
        renamed = self.tmp / "renamed"
        renamed.symlink_to(self.path)
        held = storage._migration_lock(self.path, wait=False)  # the protection's, the folder renamed away under it
        self.path.rename(self.staging)
        try:
            for link in (self.tmp / "nowhere", loop, renamed):
                with self.subTest(link=link.name):
                    with self.assertRaises(storage.LinkUnresolved) as refused:
                        storage.hold_for_start(link, protected=False, wait=0)
                    self.assertEqual(refused.exception.code, "link-unresolved")
                    said = vault_cli.refusal(refused.exception, str(refused.exception))
                    self.assertEqual(said, vault_cli.MESSAGES["link-unresolved"])
                    self.assertFalse(os.path.lexists(link.with_name(link.name + ".migrating.lock")))
            self.assertEqual(os.stat(self.name).st_ino, os.fstat(held).st_ino)
        finally:
            self.staging.rename(self.path)
            storage._release(self.path, held)
        hold = storage.hold_for_start(renamed, protected=False)  # put back: locked beside it again
        self.assertEqual(hold.path, self.path.resolve())
        hold.release()
        self.assertTrue(self.free())

    def test_a_parent_that_is_not_there_gives_a_hold_without_a_lock(self):
        missing = self.tmp / "gone" / "work"
        hold = storage.hold_for_start(missing, protected=False)
        self.assertIsNone(hold.fd)
        hold.release()
        self.assertFalse(missing.parent.exists())

    def test_the_hold_is_handed_over_once_our_engine_holds_the_profile(self):
        hold = storage.hold_for_start(self.path, protected=False)
        child, go, _stop = self.stand_in(hold)
        with self.read():
            thread = self.hand_over_in_thread(hold)
            self.read_again()
            self.assertTrue(thread.is_alive())
            self.assertFalse(self.free())
            go.touch()
            thread.join(30)
        self.assertEqual(self.reads[-1], child.pid)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(child.poll(), "released only because the stand-in had exited")
        self.assertEqual(profile.Profile(name="work", path=self.path).running_pid(strict=True), child.pid)
        self.assertIsNone(self.named_inode())
        self.assertTrue(self.free())  # the stand-in's copy is let go with ours: it is one lock

    def test_a_child_that_exits_first_lets_the_hold_go(self):
        hold = storage.hold_for_start(self.path, protected=False)
        child, _go, stop = self.stand_in(hold)
        stop.touch()  # before it takes P's lock
        hold.hand_over(interval=0.01)
        self.assertIsNotNone(child.poll())
        self.assertIsNone(self.named_inode())
        self.assertTrue(self.free())

    def test_a_process_left_inside_keeps_the_lock_after_the_child_exits(self):
        # bubblewrap's monitor killed alone: its process inside keeps the copy. Let go through our copy, the lock would
        # be let go for that copy too (one open file), under an engine still starting.
        hold = storage.hold_for_start(self.path, protected=False)
        inner_pid = self.tmp / "inner.pid"
        child, _go, _stop = self.stand_in(hold, str(inner_pid))
        child.wait(timeout=30)
        inner = int(inner_pid.read_text())

        def kill_inner() -> None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(inner, signal.SIGKILL)

        self.addCleanup(kill_inner)
        hold.hand_over(interval=0.01)
        self.assertIsNotNone(self.named_inode())
        self.assertFalse(self.free())
        os.kill(inner, signal.SIGKILL)
        wait_for(self.free)

    def test_a_lock_held_by_a_process_outside_our_sandbox_is_no_hand_over(self):
        hold = storage.hold_for_start(self.path, protected=False)
        foreign_folder = self.path  # another engine, not started by this start, takes P's lock and keeps it
        go, stop = self.tmp / "foreign-go", self.tmp / "foreign-stop"
        go.touch()
        foreign = subprocess.Popen([sys.executable, "-I", "-c", STAND_IN, str(foreign_folder), str(go), str(stop)])

        def end() -> None:
            stop.touch()
            foreign.wait(timeout=30)

        self.addCleanup(end)
        wait_for(lambda: profile.Profile(name="work", path=self.path).running_pid(strict=True) == foreign.pid)
        child, _go, child_stop = self.stand_in(hold)
        with self.read():
            thread = self.hand_over_in_thread(hold)
            self.read_again()
            self.assertEqual(set(self.reads), {foreign.pid})  # read as the engine on P, and not taken for ours
            self.assertTrue(thread.is_alive())
            self.assertFalse(self.free())
            child_stop.touch()
            thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertIsNotNone(child.poll())
        self.assertTrue(self.free())

    def test_an_engine_lock_that_cannot_be_read_is_no_hand_over(self):
        hold = storage.hold_for_start(self.path, protected=False)
        child, _go, stop = self.stand_in(hold)
        unread = mock.patch.object(profile.Profile, "running_pid", side_effect=OSError(errno.EBUSY, "busy"))
        with unread as reading:
            thread = self.hand_over_in_thread(hold)
            wait_for(lambda: reading.call_count >= 5)
            self.assertTrue(thread.is_alive())
            self.assertFalse(self.free())
            stop.touch()
            thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertIsNotNone(child.poll())

    def test_an_interrupted_hand_over_closes_only_our_copy(self):
        hold = storage.hold_for_start(self.path, protected=False)
        child, _go, stop = self.stand_in(hold)
        with mock.patch.object(storage.time, "sleep", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            hold.hand_over()
        hold.release()  # as `nulavio run` lets it go on its way out
        self.assertIsNone(hold.fd)
        self.assertIsNotNone(self.named_inode())
        self.assertFalse(self.free(), "let go under an engine still starting")
        stop.touch()
        child.wait(timeout=30)
        self.assertTrue(self.free())

    def test_a_lock_opened_at_a_standard_descriptor_is_moved_to_3_or_above(self):
        # A launcher started with stdin, stdout or stderr closed: the lock's open gets that number, which the start
        # then gives the engine as /dev/null, so `--sync-fd` would name /dev/null and bubblewrap keep no copy.
        launcher = Path(storage.__file__).resolve().parents[2]
        script = (
            "import fcntl, json, os, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from nulavio_launcher.vault import storage\n"
            "out = os.dup(1)\n"
            "for fd in (0, 1, 2):\n"
            "    os.close(fd)\n"
            "hold = storage.hold_for_start(storage.Path(sys.argv[2]), protected=False)\n"
            "name = sys.argv[2] + '.migrating.lock'\n"
            "seen = {'fd': hold.fd, 'cloexec': bool(fcntl.fcntl(hold.fd, fcntl.F_GETFD) & fcntl.FD_CLOEXEC),\n"
            "        'named': os.fstat(hold.fd).st_ino == os.stat(name).st_ino,\n"
            "        'busy': storage._migration_lock(storage.Path(sys.argv[2]), wait=False) is None, 'open': []}\n"
            "for fd in (0, 1, 2):\n"
            "    try:\n"
            "        os.fstat(fd)\n"
            "        seen['open'].append(fd)\n"
            "    except OSError:\n"
            "        pass\n"
            "hold.release()\n"
            "seen['gone'] = not os.path.lexists(name)\n"
            "os.write(out, json.dumps(seen).encode())\n"
        )
        done = subprocess.run(
            [sys.executable, "-I", "-c", script, str(launcher), str(self.path)], capture_output=True, timeout=60
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        seen = json.loads(done.stdout)
        self.assertGreaterEqual(seen["fd"], 3)
        self.assertTrue(seen["cloexec"])
        self.assertTrue(seen["named"])
        self.assertTrue(seen["busy"], "the move let the lock go")
        self.assertEqual(seen["open"], [], "the lock's first descriptor was left open")
        self.assertTrue(seen["gone"])
        self.assertTrue(self.free())

    def test_a_start_that_may_have_happened_closes_only_our_copy(self):
        # Stopped inside the start (Ctrl+C in Popen): whether bubblewrap got a copy is unknown.
        hold = storage.hold_for_start(self.path, protected=False)
        inode = self.named_inode()
        hold.spawning = True
        hold.release()
        self.assertEqual(self.named_inode(), inode)
        self.assertTrue(self.free())  # no copy was made here, so nothing holds it


class VisibleVolumeTest(StorageCase):
    """#992: the rows of the mount table at a profile's folder P are not always the mount a path lookup of P reaches.
    A bind mount of the profile's whole volume stacked over it, or of one of its folders, has the volume's type and
    source; and a file system mounted over a folder above P hides P's whole branch while its rows stay in the table."""

    def _row(self, prof: profile.Profile, mount_id: bytes, parent: bytes, root: bytes = b"/") -> bytes:
        target, cipher = mount_field(prof.path), mount_field(storage.Container(prof.path).cipher)
        return mount_id + b" " + parent + b" 0:98 " + root + b" " + target + b" rw,nosuid - fuse.gocryptfs " + cipher + b" rw"

    FOLLOW = b"follow"  # _table's `reached`: the top row at P as the table is at each look

    @contextlib.contextmanager
    def _table(self, rows: list[bytes], reached: bytes | None):
        """The faked mount table `rows`, a handle on P reaching the mount `reached` (None: its mount could not be read;
        FOLLOW: the top row at P as the table is at each look, as a lookup reaches it while the stack is unmounted),
        and a fusermount that takes the top row at P, as the real one does."""
        table, real = list(rows), subprocess.run

        def top() -> list[bytes]:
            covered = {row.split(b" ")[1] for row in table}
            return [row for row in table if row.split(b" ")[0] not in covered] or table

        def run(argv, *args, **kwargs):
            if Path(argv[0]).name.startswith("fusermount"):
                if shown := top():
                    table.remove(shown[-1])
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            return real(argv, *args, **kwargs)

        def reach(_handle):
            shown = top()
            if reached != self.FOLLOW:
                return reached
            return shown[-1].split(b" ")[0] if shown else None

        with (
            mock.patch.object(storage, "mountinfo_lines", side_effect=lambda **_kw: list(table)),
            mock.patch.object(storage, "reached_mount_id", side_effect=reach, create=True),
            mock.patch.object(storage.subprocess, "run", side_effect=run),
        ):
            yield table

    def test_a_bind_mount_of_the_profiles_volume_at_its_folder_is_not_the_visible_volume(self):
        # Case 1: the whole volume bind-mounted over itself at P (same type, source and root "/"), and a folder of the
        # volume bind-mounted at P (root "/sub", #1061 review). The top row read as the profile's own volume: an
        # unlock said the profile was open, `status` vouched for a copy of its key file from a nested record, and
        # `nulavio run` started the engine there. Each reads as another mount now. With the whole volume under the
        # bind, the volume is still decrypted: covered, (True, True), and `status` says unlocked with `other_mount`
        # (#992 review). A folder of the volume alone at P is no volume there: locked with `other_mount`. Only the
        # whole volume stacked over itself is still watched by lock-on-exit (serves_own_volume): a lock takes both.
        prof, _ = self.encrypted_profile()
        cases = {
            "the whole volume stacked over it": ([self._row(prof, b"40", b"35"), self._row(prof, b"41", b"40")], True, True),
            "a folder of the volume alone": ([self._row(prof, b"40", b"35", root=b"/sub")], False, False),
            "a folder of the volume over it": (
                [self._row(prof, b"40", b"35"), self._row(prof, b"41", b"40", root=b"/sub")],
                True,
                False,
            ),
        }
        for name, (rows, covered, watched) in cases.items():
            with self._table(rows, reached=rows[-1].split(b" ")[0]):
                box = profiles.container(prof)
                with self.subTest(name, reader="own_volume_refusal"):
                    self.assertIsNotNone(box.own_volume_refusal())
                with self.subTest(name, reader="serves_own_volume"):
                    self.assertEqual(box.serves_own_volume(), watched)
                with self.subTest(name, reader="mount_kinds"):
                    self.assertEqual(box.mount_kinds(), (covered, True))
                    self.assertEqual(box.mount_kinds(strict=True), (covered, True))
                with self.subTest(name, reader="status"):
                    state = profiles.status(prof)
                    self.assertEqual((state["locked"], state.get("other_mount")), (not covered, True))
        with self.subTest("the volume alone"), self._table([self._row(prof, b"40", b"35")], reached=b"40"):
            box = profiles.container(prof)
            self.assertIsNone(box.own_volume_refusal())
            self.assertTrue(box.serves_own_volume())
            self.assertEqual(box.mount_kinds(), (True, False))

    def test_every_shared_mount_layout_is_read_as_the_chooser_reads_it(self):
        # #1513: the chooser's mounted() (browser/shell/chooser/chooser.mjs) is a port of this rule (#1495), and each
        # side had fixtures of its own, so a change to one could pass its own tests while the other kept the old
        # reading. Every layout of tests/lib/mount_layouts.json, which test_profiles_launch.py checks the chooser against
        # too: own_volume_refusal() is None only for "open"; it gives a reason for "refused" and for "not open" (nothing
        # at P), as it has no third answer.
        shared = json.loads((ROOT / "tests" / "lib" / "mount_layouts.json").read_text(encoding="utf-8"))
        self.assertGreater(len(shared["layouts"]), 0)
        prof, _ = self.encrypted_profile()
        box = profiles.container(prof)
        target = mount_field(prof.path)
        sources = {"own": mount_field(box.cipher), "other": escape_mount_field(os.fsencode(shared["other_source"]))}
        for layout in shared["layouts"]:
            verdict = layout.get("differs", {}).get("launcher", layout["verdict"])
            rows = [
                b" ".join(
                    (
                        row["mount"].encode(),
                        row["parent"].encode(),
                        b"0:98",
                        row["root"].encode(),
                        target,
                        b"rw,nosuid -",
                        row["type"].encode(),
                        sources[row["source"]],
                        b"rw",
                    )
                )
                for row in layout["rows"]
            ]
            reached = None if layout["reached"] is None else layout["reached"].encode()
            with self.subTest(layout["name"], verdict=verdict), self._table(rows, reached=reached):
                self.assertIn(verdict, ("open", "not open", "refused"))
                refusal = profiles.container(prof).own_volume_refusal()
                if verdict == "open":
                    self.assertIsNone(refusal)
                else:
                    self.assertIsNotNone(refusal)

    def test_a_lock_still_unmounts_a_volume_with_a_bind_mount_of_it_stacked_over_it(self):
        # Reading the stack as another mount must not leave the volume open: a lock takes the top mount and then every
        # gocryptfs volume left at P (#1001), so both rows go.
        prof, _ = self.encrypted_profile()
        rows = [self._row(prof, b"40", b"35"), self._row(prof, b"41", b"40")]
        with self._table(rows, reached=b"41") as table:
            profiles.lock(prof)
            self.assertEqual(table, [])

    def _covered_layouts(self, prof: profile.Profile) -> dict[str, tuple[list[bytes], bytes | None]]:
        """The profile's own whole volume at P, still decrypted, while the mount a lookup of P reaches is not cleanly
        it, or not known: the volume bind-mounted over itself, the volume hidden by a mount over a folder above P (the
        handle reaches mount 99, which has no row at P), and a handle whose mount could not be read."""
        return {
            "the whole volume stacked over it": ([self._row(prof, b"40", b"35"), self._row(prof, b"41", b"40")], b"41"),
            "the volume hidden by a mount above P": ([self._row(prof, b"40", b"35")], b"99"),
            # A handle whose mount could not be read (/proc/self/fdinfo): which mount P reaches is not known.
            "the volume, the mount P reaches unknown": ([self._row(prof, b"40", b"35")], None),
        }

    def test_the_profiles_own_volume_covered_at_its_folder_reads_as_unlocked_with_another_mount(self):
        # #992 review, F1: a stacked bind of the whole volume, or a mount over a folder above P, read as another file
        # system alone, so `status` said locked (and `nulavio vault status` "locked, other mount") while the volume
        # was still decrypted and readable at P through the bind. It reads as covered now, as a volume with SSHFS over
        # it does: unlocked, with `other_mount`; so does the volume when the mount P reaches cannot be read (it was
        # locked with `other_mount` before this). What refuses another file system at P still refuses it: an unlock of
        # the open profile, `nulavio run` and the hold before the Shell's launch; nothing is unmounted.
        from nulavio_launcher import cli as launcher_cli

        prof, _ = self.encrypted_profile()
        for name, (rows, reached) in self._covered_layouts(prof).items():
            stderr, out = io.StringIO(), io.StringIO()
            with (
                self.subTest(name),
                mock.patch.dict(os.environ, self.fake_engine()),
                self._table(rows, reached=reached) as table,
                mock.patch.object(launcher_cli, "_run", return_value=0) as run,
                mock.patch.object(launcher_cli, "_run_encrypted", return_value=0) as run_encrypted,
                contextlib.redirect_stderr(stderr),
            ):
                box = profiles.container(prof)
                self.assertEqual(box.mount_kinds(), (True, True))
                self.assertEqual(box.mount_kinds(strict=True), (True, True))
                state = profiles.status(prof)
                self.assertEqual((state["locked"], state.get("other_mount")), (False, True), state)
                with contextlib.redirect_stdout(out):
                    vault_cli._status(argparse.Namespace(name=prof.name, path=None, json=False))
                self.assertFalse(out.getvalue().startswith(f"{prof.name:16} locked"), out.getvalue())
                self.assertIn(", other mount", out.getvalue())
                self.assertIsNotNone(box.own_volume_refusal())
                with self.assertRaises(storage.StorageError) as ctx:
                    profiles.unlock(prof, password=PASSWORD)
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertEqual(launcher_cli.main(["run", "--profile", prof.name]), 1)
                self.assertEqual((run.call_count, run_encrypted.call_count), (0, 0))
                self.assertIn("another file system is mounted", stderr.getvalue())
                with self.assertRaises(storage.StorageError) as ctx:
                    profiles.hold_for_engine(prof, ready=lambda: self.fail("the hold went on"), wait=0.3)
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertEqual(table, rows)  # nothing was unmounted

    def test_lock_on_exit_with_the_vault_folder_refused_still_watches_the_volume_bind_mounted_over_itself(self):
        # #992 review, F1: with P.vault refused, lock-on-exit starts the watcher only for the profile's own volume
        # (serves_own_volume). The whole volume bind-mounted over itself is still that volume, decrypted, and main
        # watched it; #992 had made it refuse, so nothing would lock it once the browser exits. It is watched again,
        # and a lock with P.vault refused takes both rows. A volume hidden by a mount over a folder above P is still
        # refused: a lock would refuse it as HiddenVolume.
        prof, _ = self.encrypted_profile()
        layouts = self._covered_layouts(prof)
        link = storage.Container(prof.path).root
        moved = link.with_name(link.name + ".kept")
        link.rename(moved)
        os.symlink(self.tmp / "nowhere", link)
        try:
            request = {"op": "lock-on-exit", "path": str(prof.path)}
            rows, _reached = layouts["the whole volume stacked over it"]
            with (
                self.subTest("stacked"),
                self._table(rows, reached=self.FOLLOW) as table,  # the lock's looks reach the top row left
                mock.patch.object(vault_cli, "spawn_autolock") as spawn,
            ):
                self.assertEqual(vault_cli.api_request(request), {"watching": True})
                spawn.assert_called_once()
                with mock.patch.object(profile.Profile, "running_pid", autospec=True, return_value=None):
                    profiles.lock(prof)
                self.assertEqual(table, [])
            rows, reached = layouts["the volume hidden by a mount above P"]
            with (
                self.subTest("hidden"),
                self._table(rows, reached=reached) as table,
                mock.patch.object(vault_cli, "spawn_autolock") as spawn,
            ):
                with self.assertRaises(storage.StorageError):
                    vault_cli.api_request(request)
                spawn.assert_not_called()
                self.assertEqual(table, rows)
        finally:
            link.unlink()
            moved.rename(link)

    def test_a_peer_of_the_volume_under_a_folder_above_it_bound_over_itself_leaves_the_volume_visible(self):
        # A folder above P bind-mounted over itself (hardening guides do it for nodev or nosuid) on a shared mount tree
        # (the systemd default): a mount at P then has a peer at the same path under that bind, with its own parent,
        # and neither row covers the other. The lookup reaches the first one here (as `unshare -rm` showed: rows 2123,
        # parent 2122, and 2124, parent 1132, reached 2123). Read as the last uncovered row and "the only such row",
        # the profile's own volume was refused as "mounted more than once", run, the Bridge and status read another
        # file system there, and a lock refused it as hidden by a mount above P, leaving it open (#992 review).
        prof, _ = self.encrypted_profile()
        rows = [self._row(prof, b"40", b"35"), self._row(prof, b"41", b"36")]
        with self._table(rows, reached=b"40"):
            box = profiles.container(prof)
            with self.subTest(reader="own_volume_refusal"):
                self.assertIsNone(box.own_volume_refusal())
            with self.subTest(reader="serves_own_volume"):
                self.assertTrue(box.serves_own_volume())
            with self.subTest(reader="mount_kinds"):
                self.assertEqual(box.mount_kinds(), (True, False))
                self.assertEqual(box.mount_kinds(strict=True), (True, False))
            with self.subTest(reader="status"):
                state = profiles.status(prof)
                self.assertEqual((state["locked"], state.get("other_mount", False)), (False, False))
        for refused in (False, True):
            with self.subTest(reader="lock", vault_folder_refused=refused), self._table(rows, reached=b"40") as table:
                link = storage.Container(prof.path).root
                if refused:
                    moved = link.with_name(link.name + ".kept")
                    link.rename(moved)
                    os.symlink(self.tmp / "nowhere", link)
                try:
                    with mock.patch.object(profile.Profile, "running_pid", autospec=True, return_value=None):
                        profiles.lock(prof)  # no HiddenVolume: the volume is what P reaches
                    self.assertEqual(table, [])
                finally:
                    if refused:
                        link.unlink()
                        moved.rename(link)

    def test_the_watchers_dead_daemon_shortcut_takes_a_peer_of_the_volume_as_the_volume_alone(self):
        # #1494: the watcher's _Engine takes ENOTCONN through P as no engine at once when the profile's own volume is
        # alone at P (Container.volume_alone, #1043 review, round 3). That needed one row at P, so the volume and its
        # peer (a folder above P bind-mounted over itself on a shared mount tree, as above) read as not alone, and an
        # engine's lock that could not be read held the volume one more grace period. volume_alone() goes by the
        # unlock's rule (_own_refusal) now, with every row at P the whole volume: the peers are the volume, whichever
        # of them the lookup reaches. What it refuses still reads as not alone, and gets the grace period: the volume
        # mounted more than once (with or without peers), hidden by a mount over a folder above P, or a handle on P
        # whose mount could not be read. So does a volume of another encrypted folder over or under the profile's own
        # (#1494's criterion, review): an unlock takes the own volume over another folder's for the open profile
        # (#1438), but it is not alone at P, and an engine started on the folder's volume under it before the cover
        # may still use it. With one row at P, the one-row check took four layouts as alone that the unlock's rule
        # refuses: another folder's volume, a folder of the volume (root "/sub"), the volume hidden by a mount above
        # P, and a handle on P whose mount could not be read. They now wait the grace period too, but for the volume
        # hidden by a mount above P: since #1496 _Engine refuses it (HiddenVolume) before it reads the engine's lock.
        prof, _ = self.encrypted_profile()
        peers = [self._row(prof, b"40", b"35"), self._row(prof, b"41", b"36")]
        stacked = [*peers, self._row(prof, b"42", b"40"), self._row(prof, b"43", b"41")]
        elsewhere = self.tmp / "else where" / "cipher"
        elsewhere.mkdir(parents=True)
        foreign = self._row(prof, b"40", b"35").replace(mount_field(storage.Container(prof.path).cipher), mount_field(elsewhere))
        own_over = [foreign, self._row(prof, b"41", b"40")]
        foreign_over = [self._row(prof, b"40", b"35"), foreign.replace(b"40 35 ", b"41 40 ", 1)]
        notconn = OSError(errno.ENOTCONN, os.strerror(errno.ENOTCONN))
        cases = [
            ("the volume and its peer, the first reached", peers, b"40", True),
            ("the volume and its peer, the second reached", peers, b"41", True),
            ("a stacked bind with its peer", stacked, b"42", False),
            ("the volume and its peer hidden by a mount above P", peers, b"99", False),
            ("the volume and its peer, the mount P reaches unknown", peers, None, False),
            ("the volume over another folder's volume", own_over, b"41", False),
            ("another folder's volume over the volume", foreign_over, b"41", False),
            ("the volume alone", [self._row(prof, b"40", b"35")], b"40", True),
            ("another folder's volume alone", [foreign], b"40", False),
            ("a folder of the volume alone", [self._row(prof, b"40", b"35", root=b"/sub")], b"40", False),
            ("the volume alone, hidden by a mount above P", [self._row(prof, b"40", b"35")], b"99", False),
            ("the volume alone, the mount P reaches unknown", [self._row(prof, b"40", b"35")], None, False),
        ]
        for name, rows, reached, alone in cases:
            with self.subTest(name), self._table(rows, reached=reached) as table:
                box = profiles.container(prof)
                self.assertEqual(box.volume_alone(), alone)
                with mock.patch.object(profile.Profile, "running_pid", autospec=True, side_effect=notconn) as read:
                    engine = profiles._Engine(prof, box, grace=60.0)
                    if reached == b"99":  # hidden by a mount above P: refused before the lock is read (#1496)
                        with self.assertRaises(profiles.HiddenVolume):
                            engine()
                        read.assert_not_called()
                    else:
                        self.assertEqual((bool(engine()), engine.deferring), (not alone, not alone))
                self.assertEqual(table, rows)  # a look only: nothing was unmounted
        with self._table(own_over, reached=b"41"):  # what an unlock takes for the open profile (#1438) is not alone
            self.assertIsNone(profiles.container(prof).own_volume_refusal())

    def test_the_undo_of_an_interrupted_protection_takes_a_peer_of_the_volume_as_the_protections_volume(self):
        # #1512 (after #992 and #1494): the undo of an interrupted protection (_protection_volume, read by
        # recover_interrupted(), _undo() and _staged()) needed one gocryptfs row at P. The protection's own volume with
        # a peer at P (a folder above P bind-mounted over itself on a shared mount tree, as above: two rows at P with
        # different parents) was refused as "another file system", which is not what is there, and the profile was
        # not put back. It goes by volume_alone()'s rule now (_alone_refusal): every row at P the whole volume served
        # from P.vault/cipher, and the unlock's rule on the row a handle on P reaches. The peers are the volume,
        # whichever of them is reached: unmounted, and the profile put back. What that rule refuses is still refused
        # ("storage-failed"), with words that say what is at P, nothing unmounted and everything left as it is. Three
        # one-row layouts that the one-row check took for the protection's volume are refused now too: a folder of
        # the volume, the volume hidden by a mount over a folder above P, and a handle on P whose mount could not be
        # read.
        number = 0

        def interrupted() -> tuple[profile.Profile, Path]:
            nonlocal number
            number += 1
            return self._interrupted_protection(f"peer-{number}", key_file=number % 2 == 0)

        def layouts(prof: profile.Profile) -> dict[str, list[bytes]]:
            peers = [self._row(prof, b"40", b"35"), self._row(prof, b"41", b"36")]
            elsewhere = self.tmp / "else where" / "cipher"
            elsewhere.mkdir(parents=True, exist_ok=True)
            own = mount_field(storage.Container(prof.path).cipher)
            foreign = self._row(prof, b"40", b"35").replace(own, mount_field(elsewhere))
            sshfs = b"42 41 0:99 / " + mount_field(prof.path) + b" rw,nosuid - fuse.sshfs host:/home rw"
            return {
                "peers": peers,
                "alone": [self._row(prof, b"40", b"35")],
                "stacked": [*peers, self._row(prof, b"42", b"40"), self._row(prof, b"43", b"41")],
                "own over foreign": [foreign, self._row(prof, b"41", b"40")],
                "foreign over own": [self._row(prof, b"40", b"35"), foreign.replace(b"40 35 ", b"41 40 ", 1)],
                "foreign with a peer": [foreign, foreign.replace(b"40 35 ", b"41 36 ", 1)],
                "folder alone": [self._row(prof, b"40", b"35", root=b"/sub")],
                "sshfs over a peer": [*peers, sshfs],
            }

        undone = [
            ("the volume and its peer, the first reached", "peers", b"40"),
            ("the volume and its peer, the second reached", "peers", b"41"),
            ("the volume alone", "alone", b"40"),
        ]
        for name, layout, reached in undone:
            prof, staging = interrupted()
            rows = layouts(prof)[layout]
            with self.subTest(name), self._table(rows, reached=reached) as table:
                self.assertEqual(storage.recover_interrupted(prof.path), "undone")
                self.assertEqual(table, [])  # unmounted, both peers too
                self.assertEqual((prof.path / "bookmarks.txt").read_text(), MARKER)
                self.assertFalse(staging.exists())
                self.assertFalse(storage.Container(prof.path).root.exists())
        # The other callers of the undo: `nulavio run` and the chooser (is_encrypted), which settle it on their way.
        prof, staging = interrupted()
        with self.subTest("the volume and its peer, nulavio run"), self._table(layouts(prof)["peers"], reached=b"41") as table:
            self.assertFalse(profiles.is_encrypted(prof))
            self.assertEqual(table, [])
            self.assertEqual((prof.path / "bookmarks.txt").read_text(), MARKER)
            self.assertFalse(staging.exists())

        twice = "the profile's volume is mounted at its folder more than once"
        hidden = "the profile's folder does not reach its volume: a file system is mounted over a folder above it"
        unread = "the profile's volume is mounted at its folder, and the mount that folder reaches cannot be read"
        another = "a volume of another encrypted folder is mounted at the profile's folder"
        refused = [
            ("a stacked bind with its peer", "stacked", b"42", twice),
            ("the volume and its peer hidden by a mount above P", "peers", b"99", hidden),
            ("the volume and its peer, the mount P reaches unknown", "peers", None, unread),
            ("the volume over another folder's volume", "own over foreign", b"41", another),
            ("another folder's volume over the volume", "foreign over own", b"41", another),
            ("another folder's volume with a peer", "foreign with a peer", b"40", another),
            ("another file system over a peer of the volume", "sshfs over a peer", b"42", "another file system is mounted"),
            ("a folder of the volume alone", "folder alone", b"40", "a folder of the profile's volume, not the whole volume"),
            ("the volume alone, hidden by a mount above P", "alone", b"99", hidden),
            ("the volume alone, the mount P reaches unknown", "alone", None, unread),
        ]
        for name, layout, reached, words in refused:
            prof, staging = interrupted()
            root, rows = storage.Container(prof.path).root, layouts(prof)[layout]
            with self.subTest(name), self._table(rows, reached=reached) as table:
                with self.assertRaises(storage.StorageError) as ctx:
                    storage.recover_interrupted(prof.path)
                self.assertEqual(ctx.exception.code, "storage-failed")
                self.assertIn(words, str(ctx.exception))
                self.assertIn("the interrupted protection is not undone", str(ctx.exception))
                self.assertEqual(table, rows)  # nothing was unmounted
                self.assertEqual((staging / "bookmarks.txt").read_text(), MARKER)
                self.assertTrue(prof.path.is_dir())
                self.assertTrue(root.is_dir())
                self.assertEqual(storage._migration_id(root), storage._migration_id(staging))

        # Anything but a folder at the staging path, with the peers at P: the entry's refusal (UnsafeStaging, which a
        # lock request goes on past), not the undo's "storage-failed"; with a stacked bind there, the undo's.
        for layout, reached, refusal in (("peers", b"41", storage.UnsafeStaging), ("stacked", b"42", None)):
            prof, staging = interrupted()
            shutil.rmtree(staging)
            staging.write_text("a file a sync tool left")
            rows = layouts(prof)[layout]
            with self.subTest("a file at the staging path", layout=layout), self._table(rows, reached=reached) as table:
                with self.assertRaises(storage.StorageError) as ctx:
                    storage.recover_interrupted(prof.path)
                if refusal is None:
                    self.assertNotIsInstance(ctx.exception, storage.UnsafeStaging)
                    self.assertEqual(ctx.exception.code, "storage-failed")
                    self.assertIn("more than once", str(ctx.exception))
                else:
                    self.assertIsInstance(ctx.exception, refusal)
                self.assertEqual(table, rows)
                self.assertEqual(staging.read_text(), "a file a sync tool left")

    def test_the_volume_under_a_peer_stacked_bind_or_a_later_mount_is_not_the_visible_volume(self):
        # What the peers above do not loosen. The whole volume bind-mounted over itself under a folder above P bound
        # over itself (four rows, two peers each) still reads as mounted more than once. And a handle on P that
        # reached the volume before a bind of it was stacked there (an unlock's or records()' handle, taken before
        # the table is read) does not make the volume, now covered, the visible one.
        prof, _ = self.encrypted_profile()
        cases = {
            "a stacked bind with its peer": (
                [
                    self._row(prof, b"40", b"35"),
                    self._row(prof, b"41", b"36"),
                    self._row(prof, b"42", b"40"),
                    self._row(prof, b"43", b"41"),
                ],
                b"42",
            ),
            "a handle on the volume, covered since": ([self._row(prof, b"40", b"35"), self._row(prof, b"41", b"40")], b"40"),
        }
        watched = {"a stacked bind with its peer": True, "a handle on the volume, covered since": False}
        for name, (rows, reached) in cases.items():
            with self._table(rows, reached=reached):
                box = profiles.container(prof)
                with self.subTest(name, reader="own_volume_refusal"):
                    self.assertIsNotNone(box.own_volume_refusal())
                with self.subTest(name, reader="serves_own_volume"):
                    self.assertEqual(box.serves_own_volume(), watched[name])  # the reached row: the whole volume?
                with self.subTest(name, reader="mount_kinds"):
                    self.assertEqual(box.mount_kinds(strict=True), (True, True))  # covered: still decrypted
        with self._table(cases["a stacked bind with its peer"][0], reached=b"42"):
            self.assertIn("more than once", profiles.container(prof).own_volume_refusal())

    def _cover_parent(self, prof: profile.Profile, *, height: int = 1) -> Path:
        """Mount a gocryptfs volume of another folder over P's parent folder (`height` 1) or a folder higher up, with a
        folder named as P in it at P's place: the rows at P stay in the mount table, and a path lookup of P reaches
        that folder in the cover."""
        cover, cover_vault = self.new_container("cover")
        above = prof.path.parents[height - 1]
        cover._gocryptfs(["-q", "-nonempty", str(cover.cipher), str(above)], storage.storage_password(cover_vault))
        self.addCleanup(subprocess.run, ["fusermount3", "-u", "-z", str(above)], check=False, capture_output=True)
        self.assertIn(str(above.resolve()), storage.mounted_paths())
        prof.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        prof.path.mkdir(mode=0o700)
        return prof.path

    def test_a_volume_hidden_by_a_file_system_mounted_over_a_folder_above_it_is_not_the_visible_volume(self):
        # Case 2: the profile's volume is open at P and another file system is mounted over P's parent folder. The
        # volume's row at P read as visible, so an unlock of the open profile checked the record it found through the
        # cover and said the profile was open, and `status` vouched through it.
        prof, _ = self.encrypted_profile()
        vault = profiles.unlock(prof, password=PASSWORD)
        box = profiles.container(prof)
        self.assertIsNone(box.own_volume_refusal())
        self.assertTrue(box.records(vault))
        record = (prof.path / storage.STATE_DIR / "state.json").read_bytes()
        key_file = box.vault_path.read_bytes()
        hidden = self._cover_parent(prof)
        # What the cover holds at P looks like the profile's own: its record and its key file.
        (hidden / storage.STATE_DIR).mkdir(mode=0o700)
        (hidden / storage.STATE_DIR / "state.json").write_bytes(record)
        box.root.mkdir(mode=0o700)
        box.vault_path.write_bytes(key_file)
        os.chmod(box.vault_path, 0o600)
        self.assertTrue(box.gocryptfs_mounted())  # the volume's row is still at P
        self.addCleanup(vault.lock)
        with self.subTest(reader="own_volume_refusal"):
            self.assertIsNotNone(box.own_volume_refusal())
        with self.subTest(reader="serves_own_volume"):
            self.assertFalse(box.serves_own_volume())
        with self.subTest(reader="mount_kinds"):
            self.assertEqual(box.mount_kinds(), (True, True))  # covered: the volume is still decrypted (#992 review)
        with self.subTest(reader="status"):
            state = profiles.status(prof)
            self.assertEqual((state["locked"], state.get("other_mount")), (False, True))
        with self.subTest(reader="records"):
            self.assertFalse(box.records(vault))
        with self.subTest(reader="an unlock of the open profile"):
            with self.assertRaises(storage.StorageError) as ctx:
                profiles.unlock(prof, password=PASSWORD)
            self.assertEqual(ctx.exception.code, "storage-failed")

    def _lock_hidden(self, *, refused: bool) -> None:
        # Case 2, the lock: it read the engine's lock through the cover (Profile.running_pid), and with --force it
        # signalled the engine of whatever profile the cover has there. With P.vault refused, it ran fusermount on
        # P, which reaches the cover, and ended `busy`. It now refuses at once, reads no engine lock and unmounts
        # nothing.
        prof, _ = self.encrypted_profile()
        profiles.unlock(prof, password=PASSWORD).lock()
        self._cover_parent(prof)
        box = storage.Container(prof.path)
        if refused:
            os.symlink(self.tmp / "nowhere", box.root)
        with (
            mock.patch.object(profile.Profile, "running_pid", side_effect=AssertionError("read through the cover")),
            mock.patch.object(storage.subprocess, "run", side_effect=AssertionError("nothing is unmounted")),
            self.assertRaises(profiles.OtherFileSystem) as ctx,
        ):
            profiles.lock(prof, force=True)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertIn("above", str(ctx.exception))
        self.assertTrue(box.gocryptfs_mounted())

    def test_a_lock_refuses_a_volume_hidden_by_a_file_system_mounted_over_a_folder_above_it(self):
        self._lock_hidden(refused=False)  # P.vault is not in the cover: the profile reads as protected by its volume

    def test_a_lock_with_the_vault_folder_refused_refuses_a_volume_hidden_by_a_mount_above_it(self):
        self._lock_hidden(refused=True)  # P.vault a link in the cover: the rule of #1111, by the type of the rows

    def test_the_watcher_refuses_a_volume_hidden_by_a_mount_above_its_folder_before_it_reads_the_engines_lock(self):
        # #1496, route 1: with P.vault in order, the watcher's _Engine read the engine's lock by path, through a file
        # system mounted over a folder above P, and then ran fusermount at P. Only the route with P.vault refused
        # looked at the stack first (_volume_visible_or_refuse). It now looks before every read of the engine's lock,
        # as a lock request does since #992: it stops, reads no lock, unmounts nothing and logs the type. So does a
        # mount made at P inside such a cover (route 3), which a handle on P reaches. Both from the start, and once
        # it has followed an engine (the cover made while the engine ran).
        prof, _ = self.encrypted_profile()
        volume = self._row(prof, b"40", b"35")
        inside = b"41 50 0:77 / " + mount_field(prof.path) + b" rw,nosuid - fuse.sshfs host:/home rw"
        cases = [
            ("the volume hidden by a mount above P", [volume], b"99"),
            ("a mount at P inside a cover over the volume", [volume, inside], b"41"),
        ]
        for name, rows, hidden in cases:
            for followed in (False, True):
                reach = [b"40" if followed else hidden]

                def pid(_prof, *, strict=False, folder=None, reach=reach, rows=rows, hidden=hidden):
                    if reach[0] == hidden:
                        return None
                    table[:] = rows  # the cover is made while the engine runs, which is gone at the next look
                    reach[0] = hidden
                    return 4242

                with (
                    self.subTest(name, followed=followed),
                    self._table([volume] if followed else rows, reached=None) as table,
                    mock.patch.object(storage, "reached_mount_id", side_effect=lambda _handle, reach=reach: reach[0]),
                    mock.patch.object(profile.Profile, "running_pid", autospec=True, side_effect=pid) as read,
                    mock.patch.object(profiles.log, "event") as event,
                ):
                    self.assertEqual(profiles.autolock(prof, grace=0.3, poll=0.01), "other-file-system")
                    self.assertEqual(read.call_count, 1 if followed else 0)
                    self.assertEqual(table, rows)  # nothing was unmounted
                    self.assertIn("vault.lock-other-mount", [call.args[0] for call in event.call_args_list])

    def _lock_bare_covered(self, *, refused: bool, height: int = 1) -> None:
        # #1496, route 2: nothing mounted at P and a file system mounted over P's parent folder, or a folder higher up
        # (#1496 review: whoever mounts the cover chooses its height), with a P and a P.vault in it. The bare-folder
        # route of a lock (#1073) read the engine's lock through the cover and with --force signalled the engine it
        # named. There is no row at P to compare with what a handle on P reaches; the mount it reaches is a FUSE file
        # system mounted by the user, which the lock now refuses before it reads anything at P, at any height.
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        self.assertFalse(box.mounted())
        key_file = box.vault_path.read_bytes()
        self._cover_parent(prof, height=height)
        if refused:
            os.symlink(self.tmp / "nowhere", box.root)
        else:
            box.root.mkdir(mode=0o700)  # the profile's key file in the cover: it reads as protected
            box.vault_path.write_bytes(key_file)
            os.chmod(box.vault_path, 0o600)
        with (
            mock.patch.object(profile.Profile, "running_pid", side_effect=AssertionError("read through the cover")),
            mock.patch.object(profile.Profile, "may_signal", side_effect=AssertionError("signalled")),
            self.assertRaises(profiles.OtherFileSystem) as ctx,
        ):
            profiles.lock(prof, force=True)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertIn("above", str(ctx.exception))
        self.assertNotIn("Unmount", str(ctx.exception))  # no step to take by hand: it may be an interrupted protection
        # Only what holds (#1496 review): since the maintainer's decision (item 1) _container() settles nothing when its
        # own look refuses P, but a cover mounted between that look and the settling is still read through (R95).
        self.assertNotIn("nothing was read", str(ctx.exception))
        self.assertIn("not said to be locked", str(ctx.exception))

    def test_a_lock_of_a_bare_folder_refuses_a_file_system_mounted_over_its_parent_folder(self):
        self._lock_bare_covered(refused=False)

    def test_a_lock_of_a_bare_folder_with_the_vault_folder_refused_refuses_a_cover_over_its_parent_folder(self):
        self._lock_bare_covered(refused=True)

    def test_a_lock_of_a_bare_folder_refuses_a_file_system_mounted_over_a_folder_higher_up(self):
        # #1496 review: the cover over P's grandparent folder. No row at P's parent, and handles on P and on its parent
        # both reach the cover, so the check of P's parent alone passed and the lock read the engine's lock through it.
        self._lock_bare_covered(refused=False, height=2)

    def test_a_lock_of_a_bare_folder_goes_by_whether_the_mount_it_reaches_is_a_fuse_file_system_of_the_users(self):
        # #1496 review: with nothing at P, a FUSE file system mounted by the user (type fuse, fuseblk or fuse.*, its
        # super options naming the user's own uid) that a handle on P reaches, or one at P's parent folder, is refused,
        # at any height: in the launcher's mount namespace it is the usual cover the user's processes can make over a
        # folder of theirs (TB6). Any other file system there, one mounted at the profiles folder itself (a disk of
        # its own) or a FUSE one mounted by root, is the file system P is on: the lock reads the engine's lock as
        # before, and with no engine the profile is locked.
        prof, _ = self.encrypted_profile()
        uid = str(os.getuid()).encode()
        parent, higher = mount_field(prof.path.parent), mount_field(prof.path.parent.parent)

        def row(mount: bytes, at: bytes, kind: bytes, options: bytes, parent_id: bytes = b"1") -> bytes:
            return mount + b" " + parent_id + b" 0:77 / " + at + b" rw,nosuid - " + kind + b" src " + options

        user = b"rw,user_id=" + uid + b",group_id=" + uid
        cases = [
            ("ext4 at the profiles folder", [row(b"60", parent, b"ext4", b"rw")], b"60", False),
            ("tmpfs at the profiles folder", [row(b"60", parent, b"tmpfs", b"rw,mode=700")], b"60", False),
            ("the user's FUSE at the profiles folder", [row(b"60", parent, b"fuse.sshfs", user)], b"60", True),
            ("the user's FUSE higher up", [row(b"61", higher, b"fuse.gocryptfs", user)], b"61", True),
            ("the user's plain fuse higher up", [row(b"61", higher, b"fuse", user)], b"61", True),
            ("the user's fuseblk higher up", [row(b"61", higher, b"fuseblk", user)], b"61", True),
            (
                "the user's FUSE at the profiles folder, under another file system",
                [row(b"60", parent, b"fuse.sshfs", user), row(b"62", parent, b"ext4", b"rw", b"60")],
                b"62",
                True,
            ),
        ]
        # user_id is a whole option: a uid that merely starts with the user's is someone else's
        cases.append(("another uid", [row(b"61", higher, b"fuse.sshfs", b"rw,user_id=" + uid + b"0")], b"61", False))
        if os.getuid() != 0:  # run as root, root's FUSE mount is the user's
            root = b"rw,user_id=0,group_id=0"
            cases.append(("a FUSE file system of root's", [row(b"60", parent, b"fuseblk", root)], b"60", False))
        for name, rows, reached, refused in cases:
            with (
                self.subTest(name),
                self._table(rows, reached=reached) as table,
                mock.patch.object(profile.Profile, "running_pid", autospec=True, return_value=None) as read,
                mock.patch.object(profile.Profile, "may_signal", side_effect=AssertionError("signalled")),
            ):
                if refused:
                    with self.assertRaises(profiles.OtherFileSystem) as ctx:
                        profiles.lock(prof, force=True)
                    self.assertEqual(ctx.exception.code, "storage-failed")
                    read.assert_not_called()
                else:
                    profiles.lock(prof, force=True)  # locked: no engine on the bare folder
                    read.assert_called_once()
                self.assertEqual(table, rows)

    def test_a_lock_of_a_bare_folder_refuses_when_its_folder_is_not_on_its_parents_mount(self):
        # #1496, route 2, fail-closed: with no row at P, a handle on P must reach the mount a handle on P's parent
        # reaches. Another one (a mount at P made after the table was read, say), or one that cannot be read, is
        # refused before the engine's lock is read; nothing at P at all is a locked profile, as before.
        prof, _ = self.encrypted_profile()
        parent = str(prof.path.parent)
        for name, there in (("another mount", b"987654"), ("not known", None)):

            def reached(handle, there=there):
                at = os.readlink(f"/proc/self/fd/{handle}")
                return there if at == str(prof.path) else storage._mount_id(handle) if at == parent else None

            with (
                self.subTest(name),
                mock.patch.object(storage, "reached_mount_id", side_effect=reached),
                mock.patch.object(profile.Profile, "running_pid", side_effect=AssertionError("read")),
            ):
                with self.assertRaises(storage.StorageError) as ctx:
                    profiles.lock(prof, force=True)
                self.assertEqual(ctx.exception.code, "storage-failed")
        with mock.patch.object(profile.Profile, "running_pid", return_value=None):
            profiles.lock(prof, force=True)  # the honest bare folder: locked

    def test_a_lock_refuses_a_mount_at_its_folder_inside_a_file_system_mounted_over_a_folder_above_it(self):
        # #1496, route 3: the volume open at P, a file system mounted over P's parent folder, and another volume
        # mounted at P inside it. A handle on P reaches that mount, a row at P, so MountLook.hidden() was False and the
        # lock read the engine's lock through it (with --force, signalled the engine it named). Its parent is the
        # cover, not the mount the volume's row is on, and it is not the volume: refused as hidden, before anything is
        # read, and nothing is unmounted. With P.vault refused (a link) too. The table is the one `unshare -rm` showed
        # (the volume 814 on 140, a cover 818 on 140 over P's parent, and 821 on 818 at P, reached): a FUSE file system
        # cannot be mounted inside the gocryptfs cover here, as fusermount cannot reach it without allow_root. The
        # inner mount is tmpfs, or a gocryptfs volume that a FUSE program names as the profile's own (type, source and
        # root as the volume's), which only its device tells from the volume.
        prof, _ = self.encrypted_profile()
        volume = self._row(prof, b"814", b"140").replace(b" 0:98 ", b" 0:112 ")
        cover = b"818 140 0:113 / " + mount_field(prof.path.parent) + b" rw - tmpfs cover rw"
        inners = {
            "tmpfs": b"821 818 0:114 / " + mount_field(prof.path) + b" rw - tmpfs inner rw",
            "named as the volume": self._row(prof, b"821", b"818").replace(b" 0:98 ", b" 0:114 "),
        }
        box = storage.Container(prof.path)
        link, moved = box.root, box.root.with_name(box.root.name + ".kept")
        for (inner, inside), refused in itertools.product(inners.items(), (False, True)):
            rows = [volume, cover, inside]
            if refused:
                link.rename(moved)
                os.symlink(self.tmp / "nowhere", link)
            try:
                with (
                    self.subTest(inner=inner, vault_folder_refused=refused),
                    self._table(rows, reached=b"821") as table,
                    mock.patch.object(profile.Profile, "running_pid", side_effect=AssertionError("read through the cover")),
                ):
                    with (
                        mock.patch.object(storage.subprocess, "run", side_effect=AssertionError("nothing is unmounted")),
                        self.assertRaises(profiles.OtherFileSystem) as ctx,
                    ):
                        profiles.lock(prof, force=True)
                    self.assertEqual(ctx.exception.code, "storage-failed")
                    self.assertIn("above", str(ctx.exception))
                    self.assertEqual(table, rows)
            finally:
                if refused:
                    link.unlink()
                    moved.rename(link)

    # -- #1496, the maintainer's decision of 2026-12-16: items 1 and 2 (and so 3) ------------------------------------

    def _engine_in(self, folder: Path) -> int:
        """A stand-in engine on the profile folder `folder`: a child that holds its `.parentlock` (hold_parentlock) and
        the `+` lock link naming it, made after it started, as an engine makes them. Returns its PID."""
        pid, _end = hold_parentlock(self, folder)
        (folder / "lock").symlink_to(f"127.0.1.1:+{pid}")
        return pid

    def _swap_after(self, owner, name: str, swap):
        """`owner.name` patched to run as it is, then `swap()` once: the look a lock makes at P passed, and only then
        is another folder put at P (the checked one moved aside), or a file system mounted over a folder above P."""
        real = getattr(owner, name)
        done = []

        def after(*args, **kwargs):
            result = real(*args, **kwargs)
            if not done:
                done.append(swap())
            return result

        return mock.patch.object(owner, name, side_effect=after, autospec=True)

    def _decoy_at(self, prof: profile.Profile, *, engine: bool = True) -> tuple[Path, list, object]:
        """A swap for _swap_after: P moved aside to `aside`, and a folder put at P with an engine of its own (its PID
        in the list once made; with `engine` false, an empty folder and None). Returns `aside`, that list and the
        swap."""
        aside, decoy = prof.path.with_name(prof.path.name + ".checked"), []

        def swap():
            os.rename(prof.path, aside)
            prof.path.mkdir(mode=0o700)
            decoy.append(self._engine_in(prof.path) if engine else None)

        return aside, decoy, swap

    @staticmethod
    def _alive(pid: int) -> bool:
        try:
            fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
        except OSError:
            return False
        return fields[0] != b"Z"

    def test_a_lock_of_a_bare_folder_reads_the_engines_lock_in_the_folder_it_checked(self):
        # #1496, item 2: with nothing mounted at P, the lock looked at what a handle on P reaches (the bare-folder
        # rule) and then read the engine's lock by P's path again (Profile.running_pid), so another folder put at P
        # between the two, or a file system mounted over a folder above P meanwhile, was what it read: here a folder
        # whose lock names a live engine, which made the lock answer bare-folder-in-use for an engine that is not on
        # the folder it checked. It now reads the lock through the handle whose mount it checked: the checked folder
        # has no engine, so the profile is locked, and the other folder's engine is left alone.
        prof, _ = self.encrypted_profile()
        self.assertFalse(storage.Container(prof.path).mounted())
        aside, decoy, swap = self._decoy_at(prof)
        with self._swap_after(profiles, "_bare_folder_or_refuse", swap):
            profiles.lock(prof)  # not EngineOnBareFolder
        self.assertEqual(len(decoy), 1)
        self.assertTrue(self._alive(decoy[0]))
        self.assertTrue(aside.is_dir())

    def test_a_forced_lock_of_a_bare_folder_signals_only_the_engine_of_the_folder_it_checked(self):
        # #1496, item 2, with --force: the engine's lock was read by path after the look, and so were the engine's
        # marks that decide the signal (Profile.may_signal: the `+` link, and the lock's age), and the folder's repair
        # opened P by path too. With another folder put at P between the look and the read, the lock signalled that
        # folder's engine and made that folder read-only. Now the lock, the marks and the repair go through the
        # checked handle: the checked folder's engine is stopped and its folder made read-only; the other one's
        # engine runs on and its folder keeps its mode.
        prof, _ = self.encrypted_profile()
        os.chmod(prof.path, 0o700)  # as a protection stopped before its mount leaves it (#1054)
        checked = self._engine_in(prof.path)
        aside, decoy, swap = self._decoy_at(prof)
        with self._swap_after(profiles, "_bare_folder_or_refuse", swap):
            profiles.lock(prof, force=True, wait=5)
        self.assertEqual(len(decoy), 1)
        self.assertTrue(self._alive(decoy[0]), "the engine of the folder put at P was signalled")
        wait_for(lambda: not self._alive(checked))
        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o700)  # the folder put at P: as it was
        self.assertEqual(stat.S_IMODE(os.stat(aside).st_mode), 0o500)  # the checked folder: read-only

    def test_a_forced_lock_of_a_bare_folder_leaves_a_folder_put_at_p_with_no_engine_as_it_is(self):
        # #1496 review: the bare folder's repair after --force went through the checked handle, but under the state
        # lock, whose release repaired P again by its path (_lock_bare_if_locked): a folder put at P after the look,
        # with no engine in it to keep its mode, was made read-only too (a cover mounted then, its P). The holder that
        # repaired through the handle now leaves the release's repair by path out.
        prof, _ = self.encrypted_profile()
        os.chmod(prof.path, 0o700)  # as a protection stopped before its mount leaves it (#1054)
        checked = self._engine_in(prof.path)
        aside, decoy, swap = self._decoy_at(prof, engine=False)
        with self._swap_after(profiles, "_bare_folder_or_refuse", swap):
            profiles.lock(prof, force=True, wait=5)
        self.assertEqual(decoy, [None])
        wait_for(lambda: not self._alive(checked))
        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o700)  # the folder put at P: as it was
        self.assertEqual(stat.S_IMODE(os.stat(aside).st_mode), 0o500)  # the checked folder: read-only

    def test_the_repair_of_a_bare_folder_through_a_held_handle_takes_no_copy_of_it(self):
        # #1496 review: the forced lock's repair of the bare folder took a copy (os.dup) of the handle that lock()
        # holds open until it ends, one descriptor more than a repair that opens P itself. Near the descriptor limit,
        # the parent check's open then failed and the folder was left as it was (vault.bare-folder-unchecked). The
        # repair now works on the caller's handle and leaves it open for the caller to close.
        prof, _ = self.encrypted_profile()
        os.chmod(prof.path, 0o700)  # as a protection stopped before its mount leaves it (#1054)
        box = storage.Container(prof.path)
        held = os.open(prof.path, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with mock.patch.object(os, "dup", side_effect=AssertionError("a copy of the caller's handle")):
                box._lock_bare_mountpoint(held)
            os.fstat(held)  # still open: the caller closes it
        finally:
            os.close(held)
        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o500)

    def test_a_lock_of_a_bare_folder_whose_held_open_finds_nothing_reads_no_engines_lock(self):
        # #1496, item 3: when the held open of P answered ENOENT (or ENOTDIR), the bare-folder look returned at once
        # and the lock then read the engine's lock by path, where a folder could be by then (a crafted FUSE program
        # answers so at the open, then shows a folder; here the open is made to answer so). Now nothing at the held
        # open is no engine to read: nothing is read, and the profile is locked.
        prof, _ = self.encrypted_profile()
        os.chmod(prof.path, 0o700)
        engine = self._engine_in(prof.path)
        real_open, real_mounted, armed = os.open, storage.Container.mounted, []

        def mounted(box, *, strict=False):
            if strict:
                armed.append(True)  # the lock's own look: the next held open of P answers ENOENT
            return real_mounted(box, strict=strict)

        def opened(path, flags, *args, **kwargs):
            if armed and Path(path) == prof.path and flags & os.O_PATH and flags & os.O_NOFOLLOW:
                armed.clear()
                raise FileNotFoundError(errno.ENOENT, "gone", str(path))
            return real_open(path, flags, *args, **kwargs)

        with (
            mock.patch.object(storage.Container, "mounted", autospec=True, side_effect=mounted),
            mock.patch.object(os, "open", opened),
        ):
            profiles.lock(prof)  # not EngineOnBareFolder: nothing was there at the open that counts
        self.assertTrue(self._alive(engine))

    def test_a_lock_whose_handle_on_its_folder_cannot_be_taken_reads_nothing(self):
        # #1496 review: a handle on P that cannot be taken for another reason than nothing there (EACCES, say) is a
        # failed look, "storage-failed", never a lock said done nor a read of the engine's lock by P's path instead.
        # Nothing mounted at P and an engine on the bare folder: with the volume open, the same.
        prof, _ = self.encrypted_profile()
        engines = []
        for opened in (True, False):
            if opened:
                vault = profiles.unlock(prof, password=PASSWORD)
            else:
                vault = None
                os.chmod(prof.path, 0o700)  # as a protection stopped before its mount leaves it (#1054)
                engines.append(self._engine_in(prof.path))
            with (
                self.subTest(opened=opened),
                mock.patch.object(profiles, "_hold_folder", side_effect=PermissionError(errno.EACCES, "denied")),
                mock.patch.object(profile.Profile, "running_pid", side_effect=AssertionError("read")),
                mock.patch.object(profile.Profile, "may_signal", side_effect=AssertionError("signalled")),
                mock.patch.object(storage.Container, "unmount", side_effect=AssertionError("unmounted")),
                self.assertRaises(storage.StorageError) as ctx,
            ):
                profiles.lock(prof, force=True)
            self.assertEqual(ctx.exception.code, "storage-failed")
            if vault is not None:
                self.assertTrue(storage.Container(prof.path).gocryptfs_mounted())  # nothing was unmounted
                vault.lock()
                profiles.lock(prof)  # unpatched, for the bare folder's case next
                self.assertFalse(storage.Container(prof.path).mounted())
        self.assertTrue(self._alive(engines[0]))

    def test_a_lock_of_a_folder_replaced_by_a_link_after_its_check_reads_nothing_through_it(self):
        # #1496 review, item 3 with ENOTDIR: a link put at P after _refuse_profile_link() looked. The held open of P
        # (O_NOFOLLOW) answers ENOTDIR: nothing at P that counts, so no engine's lock to read, never one read through
        # the link. Here the link leads to a folder with a live engine on it, which is not signalled.
        prof, _ = self.encrypted_profile()
        aside, elsewhere = prof.path.with_name(prof.path.name + ".checked"), self.tmp / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        engine = self._engine_in(elsewhere)

        def swap():
            os.rename(prof.path, aside)
            os.symlink(elsewhere, prof.path)

        with self._swap_after(profiles, "_refuse_profile_link", swap):
            profiles.lock(prof, force=True, wait=5)  # not EngineOnBareFolder, nothing signalled
        self.assertTrue(prof.path.is_symlink())
        self.assertTrue(self._alive(engine))
        self.assertEqual(stat.S_IMODE(os.stat(elsewhere).st_mode), 0o700)

    def test_the_watcher_waits_a_handle_on_its_folder_that_cannot_be_taken_as_an_unreadable_lock(self):
        # #1496 review: the watcher's _Engine takes a handle on P of its own before every read of the engine's lock.
        # One that cannot be taken (EACCES, say) is an engine's lock that cannot be read: an engine for one grace
        # period, then none, logged once as such, never a lock read by P's path instead nor no engine at once.
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        denied = PermissionError(errno.EACCES, "denied")
        with (
            mock.patch.object(profiles, "_hold_folder", side_effect=denied),
            mock.patch.object(profile.Profile, "running_pid", side_effect=AssertionError("read")),
            mock.patch.object(profiles.log, "event") as event,
        ):
            engine = profiles._Engine(prof, box, grace=60)
            self.assertTrue(engine())
            self.assertTrue(engine.deferring)
            engine = profiles._Engine(prof, box, grace=0)
            self.assertFalse(engine())
        event.assert_any_call("vault.autolock-unreadable-lock", profile=prof.name, code="EACCES")

    def test_the_watcher_reads_the_engines_lock_in_the_folder_it_looked_at(self):
        # #1496, item 2: the watcher's _Engine looked at the stack at P and then read the engine's lock by P's path.
        # A folder put at P between the two was what it read, and its engine kept the watcher waiting (with a volume
        # at P, a file system mounted over a folder above P meanwhile was read the same way). It now reads the lock
        # through the handle its look went by.
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        aside, decoy, swap = self._decoy_at(prof)
        engine = profiles._Engine(prof, box, grace=0)
        with self._swap_after(storage.Container, "_look_at_mountpoint", swap):
            self.assertFalse(engine())  # the checked folder has no engine
        self.assertEqual(len(decoy), 1)
        self.assertTrue(aside.is_dir())
        self.assertTrue(engine())  # the next look goes by what is at P now

    def test_a_forced_lock_of_an_open_profile_signals_only_the_engine_its_look_reached(self):
        # #1496, item 2, the volume open at P: the lock looked at the stack at P (#992) and then read the engine's
        # lock, and the marks that decide the signal, by P's path again. A file system mounted over a folder above P
        # between the two, with a P of its own and a lock in it naming a live process, was what it read and signalled.
        # Now it reads them through the handle its look went by: the volume's engine is stopped, the other is not.
        prof, _ = self.encrypted_profile()
        profiles.unlock(prof, password=PASSWORD)
        box = storage.Container(prof.path)
        self.assertTrue(box.gocryptfs_mounted())
        engine = self._engine_in(prof.path)
        decoy = []

        def cover():
            hidden = self._cover_parent(prof)
            decoy.append(self._engine_in(hidden))

        with (
            self._swap_after(profiles, "_bare_folder_or_refuse", cover),  # the mounted route's look too (#1496 review)
            mock.patch.object(storage.Container, "unmount", autospec=True),  # the read and the signal, not the unmount
        ):
            profiles.lock(prof, force=True, wait=5)
        self.assertEqual(len(decoy), 1)
        self.assertTrue(self._alive(decoy[0]), "the engine in the cover was signalled")
        wait_for(lambda: not self._alive(engine))

    def test_a_forced_lock_whose_volume_went_before_its_look_refuses_a_cover_mounted_meanwhile(self):
        # #1496 review: lock() took the mounted route from a read of the table by P's path, made before its handle on
        # P. With the volume gone after that read and a FUSE file system of the user's mounted over P's parent before
        # the handle, the held look found no row at P, so nothing hid P (MountLook.hidden() with no rows), and no bare
        # folder rule ran: the lock read the cover's P/lock through the handle and --force signalled the process both
        # of its marks named. With no row at P the mounted route now applies the bare folder's rule as well.
        prof, _ = self.encrypted_profile()
        profiles.unlock(prof, password=PASSWORD)
        box = storage.Container(prof.path)
        self.assertTrue(box.gocryptfs_mounted())
        decoy = []

        def swap():
            tool = shutil.which("fusermount3") or shutil.which("fusermount") or "fusermount3"
            subprocess.run([tool, "-u", "-z", str(prof.path)], check=True, capture_output=True)
            decoy.append(self._engine_in(self._cover_parent(prof)))

        real = profiles._hold_folder_or_refuse

        def held(*args, **kwargs):
            if not decoy:
                swap()
            return real(*args, **kwargs)

        with (
            mock.patch.object(profiles, "_hold_folder_or_refuse", side_effect=held),
            self.assertRaises(profiles.HiddenVolume) as ctx,
        ):
            profiles.lock(prof, force=True, wait=5)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertEqual(len(decoy), 1)
        self.assertTrue(self._alive(decoy[0]), "the engine in the cover was signalled")

    def _lock_with_no_open_of_the_folder_after_its_volume_went(self, *, with_engine: bool) -> None:
        """#1496 fix check: on the mounted route, a held open of P that found nothing (None, what _hold_folder() gives
        for ENOENT and ENOTDIR) left a look by P's path with no bare folder's rule. With the volume lazily unmounted and
        a FUSE file system of the user's mounted over P's parent before that open, the look found no row at P, the
        unmount found nothing mounted, and its repair by P's path read the cover's P/lock and, with no engine named
        there, made the cover's P read-only (0500). The parent half of the bare folder's rule now applies there, as
        _covered() applies it."""
        prof, _ = self.encrypted_profile()
        profiles.unlock(prof, password=PASSWORD)
        self.assertTrue(storage.Container(prof.path).gocryptfs_mounted())
        decoy = []

        def held(*args, **kwargs):
            tool = shutil.which("fusermount3") or shutil.which("fusermount") or "fusermount3"
            subprocess.run([tool, "-u", "-z", str(prof.path)], check=True, capture_output=True)
            hidden = self._cover_parent(prof)
            decoy.append(self._engine_in(hidden) if with_engine else None)
            return None  # the cover answers ENOENT to that one open

        with (
            mock.patch.object(profiles, "_hold_folder_or_refuse", side_effect=held),
            self.assertRaises(profiles.HiddenVolume) as ctx,
        ):
            profiles.lock(prof, force=True, wait=5)
        self.assertEqual(ctx.exception.code, "storage-failed")
        self.assertEqual(len(decoy), 1)
        if with_engine:
            self.assertTrue(self._alive(decoy[0]), "the engine in the cover was signalled")
        self.assertEqual(stat.S_IMODE(os.stat(prof.path).st_mode), 0o700)  # the cover's P: not repaired

    def test_a_forced_lock_whose_open_of_the_folder_finds_nothing_after_its_volume_went_refuses_a_cover(self):
        self._lock_with_no_open_of_the_folder_after_its_volume_went(with_engine=False)

    def test_a_forced_lock_whose_open_of_the_folder_finds_nothing_refuses_a_cover_with_an_engine_in_it(self):
        self._lock_with_no_open_of_the_folder_after_its_volume_went(with_engine=True)

    def _covered_bare_profile(self) -> tuple[profile.Profile, Path]:
        """A protected profile with nothing mounted at P, and a gocryptfs volume of another folder mounted over P's
        parent folder (_cover_parent) holding a P (0700) and a P.vault with the profile's key file and gocryptfs.conf:
        through the cover the profile reads as protected and locked, its folder as one to repair (audit V6)."""
        prof, _ = self.encrypted_profile()
        box = storage.Container(prof.path)
        key_file, conf = box.vault_path.read_bytes(), (box.cipher / "gocryptfs.conf").read_bytes()
        hidden = self._cover_parent(prof)
        box.cipher.mkdir(mode=0o700, parents=True)
        box.vault_path.write_bytes(key_file)
        os.chmod(box.vault_path, 0o600)
        (box.cipher / "gocryptfs.conf").write_bytes(conf)
        self.assertTrue(box.exists())
        self.assertEqual(stat.S_IMODE(os.stat(hidden).st_mode), 0o700)
        return prof, hidden

    def test_a_lock_through_a_cover_settles_and_repairs_nothing_before_it_refuses(self):
        # #1496, item 1: a lock request and the watcher (_container(closing=True)) settled an interrupted protection
        # and a new key, and repaired the bare folder (audit V6), before the lock's look at the stack at P: through a
        # file system mounted over a folder above P, those read P/lock and made the cover's P read-only (0500). The
        # look now comes first when closing: refused, none of them runs, and the lock then refuses as before.
        prof, hidden = self._covered_bare_profile()
        for name, request in (
            ("_container(closing=True)", lambda: profiles._container(prof, closing=True)),
            ("lock --force", lambda: profiles.lock(prof, force=True)),
            ("the watcher", lambda: profiles.autolock(prof, grace=0, poll=0.01)),
        ):
            with (
                self.subTest(name),
                mock.patch.object(profiles, "recover_interrupted", side_effect=AssertionError("settled")),
                mock.patch.object(profiles, "recover_rekey", side_effect=AssertionError("settled")),
                mock.patch.object(storage.Container, "secure_if_locked", side_effect=AssertionError("repaired")),
            ):
                if name == "lock --force":
                    with self.assertRaises(profiles.OtherFileSystem) as ctx:
                        request()
                    self.assertEqual(ctx.exception.code, "storage-failed")
                else:
                    request()
                self.assertEqual(stat.S_IMODE(os.stat(hidden).st_mode), 0o700)

    def test_a_lock_through_a_cover_whose_first_open_of_the_folder_fails_settles_nothing(self):
        # #1496 review: _container()'s first look took a held open of P that found nothing (ENOENT, ENOTDIR) or failed
        # (EACCES, EIO) for "not covered", and settled and repaired by path through the cover: a FUSE program of the
        # user's can answer so to that one lookup and show a P afterwards (FUSE keeps no error answer). Its P/lock was
        # read and its P made read-only before the lock's own look refused. The parent half of the bare folder's rule
        # now still applies: a FUSE file system of the user's that P's parent reaches is a cover, nothing is settled.
        prof, hidden = self._covered_bare_profile()
        real = profiles._hold_folder
        # None: what _hold_folder() gives for ENOENT and ENOTDIR; any other error it raises.
        for answer in (None, PermissionError(errno.EACCES, "Permission denied"), OSError(errno.EIO, "I/O error")):
            calls = []
            os.chmod(hidden, 0o700)

            def held(box, answer=answer, calls=calls):
                calls.append(True)
                if len(calls) == 1:  # _covered()'s, the first: the cover answers so once
                    if isinstance(answer, OSError):
                        raise answer
                    return answer
                return real(box)

            with (
                self.subTest(answer=answer),
                mock.patch.object(profiles, "_hold_folder", side_effect=held),
                mock.patch.object(log, "event") as event,
                self.assertRaises(profiles.OtherFileSystem) as ctx,
            ):
                profiles.lock(prof, force=True)
            self.assertEqual(ctx.exception.code, "storage-failed")
            self.assertEqual(stat.S_IMODE(os.stat(hidden).st_mode), 0o700, answer)  # the cover's P: not repaired
            event.assert_any_call("vault.closing-not-settled", profile=prof.name)

    def test_a_lock_through_a_cover_leaves_the_covers_folder_mode_as_it_is(self):
        # #1496, item 1, unpatched: the cover's P was made read-only by the repair that ran before the lock's look.
        prof, hidden = self._covered_bare_profile()
        with self.assertRaises(profiles.OtherFileSystem):
            profiles.lock(prof, force=True)
        self.assertEqual(stat.S_IMODE(os.stat(hidden).st_mode), 0o700)

    def test_a_lock_with_its_volume_hidden_settles_nothing_before_it_refuses(self):
        # #1496, item 1, the volume open at P and hidden by a mount over a folder above P (#992): the lock request
        # settled an interrupted protection, which reads P/lock, before its own look refused the hidden volume.
        prof, _ = self.encrypted_profile()
        with (
            self._table([self._row(prof, b"40", b"35")], reached=b"99"),
            mock.patch.object(profiles, "recover_interrupted", side_effect=AssertionError("settled")),
            mock.patch.object(profiles, "recover_rekey", side_effect=AssertionError("settled")),
            mock.patch.object(profile.Profile, "running_pid", side_effect=AssertionError("read through the cover")),
            mock.patch.object(log, "event") as event,
            self.assertRaises(profiles.OtherFileSystem) as ctx,
        ):
            profiles.lock(prof, force=True)
        self.assertEqual(ctx.exception.code, "storage-failed")
        event.assert_any_call("vault.closing-not-settled", profile=prof.name)  # what was not settled is in the log

    def test_a_plain_profile_under_a_cover_is_still_not_encrypted_first(self):
        # #1496, item 1, the pinned order: the look _container() now makes first when closing does not raise. A plain
        # profile under a cover is still "not-encrypted" (#970), before any refusal of the cover, for the lock and the
        # watcher; a plain profile whose mount table cannot be read is still "storage-failed" (#1050).
        prof = profile.create("plain")
        self._cover_parent(prof)
        with self.assertRaises(VaultError) as ctx:
            profiles.lock(prof, force=True)
        self.assertEqual(ctx.exception.code, "not-encrypted")
        self.assertEqual(profiles.autolock(prof, grace=0, poll=0.01), "not-encrypted")

        def lines(*, strict=False):
            if strict:
                raise OSError(errno.ENOMEM, "Cannot allocate memory")
            return []

        with mock.patch.object(storage, "mountinfo_lines", side_effect=lines), self.assertRaises(storage.StorageError) as ctx:
            profiles.lock(prof)
        self.assertEqual(ctx.exception.code, "storage-failed")


FUSERMOUNT = shutil.which("fusermount3") or shutil.which("fusermount") or "fusermount3"


class UnlockCleanUpTest(StorageCase):
    """#991, the maintainer's decision of 2026-12-17: after a failed generation check, an unlock's clean-up ran
    `fusermount -u P`, which takes the top mount at P: a file system mounted over P between the unlock's mount and that
    clean-up was unmounted in place of the volume. The clean-up now compares the mount a handle on P reaches with the
    one a handle taken right after the mount (or the one the check used) reached, by mount id, right before every
    fusermount, and unmounts nothing else: the volume stays mounted, the check's own reason is still the error, and
    `vault.unlock-cleanup-refused` is logged with a code. Real gocryptfs mounts; the failed check is a stand-in that
    brings the cover first, or a file held open in the volume that makes the first fusermount fail (busy), after which
    the cover comes.

    A file system over the volume itself at P takes more than a plain process of the user's (fusermount cannot reach
    the volume without allow_other), but a lookup of P reaches one without that: a process of the user's renames a
    folder above P aside, makes P again and mounts its own file system there (_swap_cover), and `fusermount -u P` then
    unmounted it, with the volume left mounted, decrypted, at the renamed path. A cover over P's parent folder
    (_cover_above) was not unmounted before either: fusermount enters P's parent and unmounts P's last name there."""

    def _cover_above(self, folder: Path) -> Path:
        """Another container's gocryptfs volume mounted over the parent of the profile's folder `folder` (P), with a P
        made in it (mount_other), detached at the test's end. Returns the path of the cover's own file."""
        kept = self.mount_other(folder.parent, "cover", nonempty=True)
        self.addCleanup(subprocess.run, [FUSERMOUNT, "-u", "-z", str(folder.parent)], check=False, capture_output=True)
        folder.mkdir(mode=0o700)
        return kept

    def _swap_cover(self, folder: Path) -> tuple[Path, Path]:
        """What a process of the user's can do with no privilege: rename P's parent folder aside (the volume goes with
        it, still mounted), make P again and mount another container's gocryptfs volume there. Returns the path of the
        cover's own file and the volume's new path. The test's clean-up detaches both (unmount_under)."""
        aside = Path(tempfile.mkdtemp(prefix="aside-", dir=self.tmp)) / folder.parent.name
        os.rename(folder.parent, aside)
        folder.parent.mkdir(mode=0o700)
        return self.mount_other(folder, f"cover-{aside.parent.name}"), aside / folder.name

    @contextlib.contextmanager
    def _fusermounts(self, after=None):
        """Yields the arguments of every fusermount run from here on. `after(ran, result)`: called after each, with that
        list (its last item is this run's)."""
        real_run, ran = subprocess.run, []

        def run(argv, *args, **kwargs):
            result = real_run(argv, *args, **kwargs)
            if Path(argv[0]).name.startswith("fusermount"):
                ran.append([str(arg) for arg in argv[1:]])
                if after is not None:
                    after(ran, result)
            return result

        with mock.patch.object(storage.subprocess, "run", side_effect=run):
            yield ran

    def _failed_check(self, *, open_first: bool, cover=None, name: str = "work", made=None, raised=None):
        """Unlock a protected profile whose generation check fails ("rollback", or `raised` when given) after it called
        `cover(prof)`. `open_first`: the profile is already open (the unlock's shortcut, _already_open), else the unlock
        mounts the volume itself. `made`: called once the profile is made. Returns the profile, its container, the
        error and the events logged."""
        prof, _ = self.encrypted_profile(name)
        if made is not None:
            made()
        box = profiles.container(prof)
        if open_first:
            first = profiles.unlock(prof, password=PASSWORD)
            self.addCleanup(first.lock)

        def check(_box, _vault, *_args, **_kwargs):
            if cover is not None:
                cover(prof)
            if raised is not None:
                raise raised
            raise storage.StorageError("rollback", "vault.json is older than the profile it protects")

        events: list = []
        with (
            mock.patch.object(storage.Container, "_check_state", autospec=True, side_effect=check),
            mock.patch.object(log, "event", lambda name, **fields: events.append((name, fields))),
            self.assertRaises(storage.StorageError) as ctx,
        ):
            profiles.unlock(prof, password=PASSWORD)
        return prof, box, ctx.exception, events

    @staticmethod
    def _volume_at(box: storage.Container) -> bool:
        """Whether the profile's own whole volume still has a row at P, visible, covered or hidden."""
        return any(box._whole_own_volume(row) for row in box._look_at_mountpoint().rows)

    @staticmethod
    def _refusals(events: list) -> list:
        return [fields.get("code") for name, fields in events if name == "vault.unlock-cleanup-refused"]

    @staticmethod
    def _left_open(error: BaseException) -> bool:
        """Whether the unlock's error says that its clean-up left the volume mounted (#1570): only after a refusal."""
        return getattr(error, "left_open", None) is True

    def test_the_clean_up_unmounts_the_volume_when_nothing_was_mounted_over_it(self):
        for open_first in (False, True):
            with self.subTest(open_first=open_first):
                prof, box, error, events = self._failed_check(open_first=open_first, name=f"work-{open_first:d}")
                self.assertEqual(error.code, "rollback")
                self.assertFalse(box.mounted())
                self.assertEqual(mode(prof.path), 0o500)
                self.assertEqual(self._refusals(events), [])
                self.assertFalse(self._left_open(error))  # unmounted: the usual words, nothing was opened (#1570)

    def test_the_clean_up_runs_no_fusermount_when_a_file_system_was_mounted_over_the_folder(self):
        # The cover comes before the clean-up's first fusermount: a folder above P renamed aside, P made again and
        # another file system mounted there, which `fusermount -u P` took in the volume's place.
        for open_first in (False, True):
            with self.subTest(open_first=open_first), self._fusermounts() as ran:
                swapped: list = []

                def cover(prof, swapped=swapped, ran=ran):
                    swapped.append((len(ran), *self._swap_cover(prof.path)))

                _prof, _box, error, events = self._failed_check(open_first=open_first, cover=cover, name=f"work-{open_first:d}")
                start, kept, aside = swapped[0]
                self.assertEqual(error.code, "rollback")  # the check's own reason, as before
                self.assertEqual(ran[start:], [])  # nothing at P was unmounted, the cover least of all
                self.assertEqual(kept.read_text(), MARKER)  # the cover is still mounted
                self.assertIn(str(aside), storage.mounted_paths())  # and the volume, decrypted, where it was moved
                self.assertEqual(self._refusals(events), ["other-mount"])
                self.assertTrue(self._left_open(error))  # and the error says it was left unlocked (#1570)

    def test_the_clean_up_compares_again_before_every_later_fusermount(self):
        # A file held open in the volume makes the first `fusermount -u P` fail (busy), and the cover comes right after
        # it: before the next attempt (an unlock of the open profile, which never detaches, and a fresh unlock), or
        # before the detach a fresh unlock makes once its 2 seconds are over. The clean-up's clock is held still, so a
        # slow cover never takes it past those 2 seconds, and is moved past them inside that first attempt only for
        # the detach. The comparison is made again before each, with the id the first handle had.
        for open_first, at_detach in ((True, False), (False, False), (False, True)):
            with self.subTest(open_first=open_first, at_detach=at_detach):
                swapped: list = []
                held: list = []
                now = [time.monotonic()]
                clock = mock.Mock(wraps=time)  # storage's clock only: it stands still unless the detach case moves it
                clock.monotonic.side_effect = lambda now=now: now[0]

                def hold(prof, held=held):
                    held.append(os.open(prof.path / "held.txt", os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC, 0o600))
                    os.write(held[-1], MARKER.encode())
                    self.addCleanup(os.close, held[-1])

                def after(ran, result, held=held, swapped=swapped, at_detach=at_detach, now=now):
                    argv = ran[-1]
                    if held and not swapped and argv[:1] == ["-u"] and result.returncode != 0:
                        swapped.append((len(ran), argv, *self._swap_cover(Path(argv[-1]))))
                        if at_detach:
                            now[0] += 2.5  # the clean-up's 2 seconds are over: the next step is the detach

                with self._fusermounts(after) as ran, mock.patch.object(storage, "time", clock):
                    _prof, _box, error, events = self._failed_check(
                        open_first=open_first, cover=hold, name=f"held-{open_first:d}{at_detach:d}"
                    )
                self.assertEqual(len(swapped), 1)  # the first attempt failed, busy, and the cover came
                start, first, kept, aside = swapped[0]
                self.assertEqual(error.code, "rollback")
                self.assertEqual(ran[start:], [])  # no fusermount after the cover: neither an attempt nor a detach
                self.assertEqual(first, ["-u", str(kept.parent)])
                self.assertEqual(kept.read_text(), MARKER)  # the cover is still mounted
                self.assertEqual((aside / "held.txt").read_text(), MARKER)  # and the volume, decrypted, moved aside
                self.assertEqual(self._refusals(events), ["other-mount"])
                self.assertTrue(self._left_open(error))

    def _assert_left_above(self, *, open_first: bool) -> None:
        kept: list[Path] = []
        _prof, box, error, events = self._failed_check(
            open_first=open_first, cover=lambda prof: kept.append(self._cover_above(prof.path))
        )
        self.assertEqual(error.code, "rollback")
        self.assertEqual(kept[0].read_text(), MARKER)  # the cover is still mounted
        self.assertTrue(self._volume_at(box))  # and the refused volume, hidden under it
        self.assertEqual(self._refusals(events), ["other-mount"])
        self.assertTrue(self._left_open(error))

    def test_a_fresh_unlocks_clean_up_leaves_a_file_system_mounted_over_a_folder_above_the_profile(self):
        self._assert_left_above(open_first=False)

    def test_an_open_profiles_clean_up_leaves_a_file_system_mounted_over_a_folder_above_the_profile(self):
        self._assert_left_above(open_first=True)

    def test_the_clean_up_refuses_a_cover_its_own_handle_reached_and_a_folder_it_could_not_open(self):
        # The handle taken right after the mount is compared, and the mount it reached must be the profile's own volume
        # too: a cover mounted between gocryptfs and that handle (over P's parent folder, real) is what both handles
        # reach, and it is refused as not the volume ("not-own-volume"). A handle that could not be taken at all is
        # refused too ("no-handle"). A fresh unlock in both.
        for case, code in (("cover", "not-own-volume"), ("no handle", "no-handle")):
            with self.subTest(case):
                real_anchor, kept, armed = storage.Container._anchor, [], []

                def anchor(this, case=case, kept=kept, armed=armed, real_anchor=real_anchor):
                    if armed and not kept:  # the first handle after the profile was made: right after the unlock's mount
                        if case == "no handle":
                            kept.append(None)
                            return None
                        kept.append(self._cover_above(this.mountpoint))
                    return real_anchor(this)

                with mock.patch.object(storage.Container, "_anchor", autospec=True, side_effect=anchor):
                    prof, box, error, events = self._failed_check(
                        open_first=False, name=case.replace(" ", "-"), made=lambda armed=armed: armed.append(True)
                    )
                self.assertEqual(error.code, "rollback")
                if kept[0] is not None:
                    self.assertEqual(kept[0].read_text(), MARKER)  # the cover is still mounted
                    subprocess.run([FUSERMOUNT, "-u", str(prof.path.parent)], check=True, capture_output=True)
                self.assertTrue(self._volume_at(box))
                self.assertEqual(self._refusals(events), [code])
                self.assertTrue(self._left_open(error))
                box.unmount()
                self.assertFalse(box.mounted())

    def test_the_clean_up_unmounts_nothing_when_the_volumes_mount_id_cannot_be_read(self):
        # Two unreadable ids are not one mount (#1502): the refused volume is left mounted, and decrypted. While ids
        # still cannot be read, it reads as unlocked with another file system there, so `nulavio run` refuses it, and an
        # unlock of it is refused before any check; once they can be read again, it reads as open (R98).
        for open_first in (False, True):
            with self.subTest(open_first=open_first):
                unreadable = mock.patch.object(storage, "_mount_id", return_value=None)
                started: list = []
                try:
                    prof, box, error, events = self._failed_check(
                        open_first=open_first,
                        cover=lambda _prof, started=started, unreadable=unreadable: started.append(unreadable.start()),
                        name=f"work-{open_first:d}",
                    )
                    self.assertEqual(box.mount_kinds(strict=True), (True, True))  # `nulavio run` refuses
                    shown = profiles.status(prof)
                    self.assertFalse(shown["locked"])
                    self.assertTrue(shown.get("other_mount"))
                    with (
                        mock.patch.object(storage.Container, "_check_state", autospec=True) as check,
                        self.assertRaises(storage.StorageError) as again,
                    ):
                        profiles.unlock(prof, password=PASSWORD)
                    self.assertEqual(again.exception.code, "storage-failed")
                    self.assertFalse(self._left_open(again.exception))  # refused before any check: no clean-up
                    check.assert_not_called()
                finally:
                    if started:
                        unreadable.stop()
                self.assertEqual(error.code, "rollback")
                self.assertTrue(self._volume_at(box))
                self.assertEqual(self._refusals(events), ["mount-id-unreadable"])
                self.assertTrue(self._left_open(error))
                self.assertEqual(box.mount_kinds(strict=True), (True, False))  # read as open: no new check
                box.unmount()  # by hand, for the next round
                self.assertFalse(box.mounted())

    def test_an_open_volume_that_cannot_be_opened_is_unmounted_only_while_it_is_the_mount_at_its_folder(self):
        # _already_open(): the open of the volume for its check failed, and the volume was unmounted by path once the
        # mount table showed the profile's own volume alone at P. A cover mounted after that look was unmounted in its
        # place. That look now goes with a handle on P, whose mount the clean-up compares before fusermount runs.
        prof, _ = self.encrypted_profile()
        box = profiles.container(prof)
        self.addCleanup(profiles.unlock(prof, password=PASSWORD).lock)
        again = box.load_vault()
        again.unlock_password(PASSWORD)
        self.addCleanup(again.lock)
        real_open, real_refusal = os.open, storage.Container.own_volume_refusal
        failed: list = []
        events: list = []

        def opening(path, flags, *args, **kwargs):  # the open of the volume for its check
            if os.fspath(path) == os.fspath(prof.path) and flags == os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC:
                failed.append(True)
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), os.fspath(path))
            return real_open(path, flags, *args, **kwargs)

        with self._fusermounts() as ran:

            def refusal(this, *args, **kwargs):
                said = real_refusal(this, *args, **kwargs)
                if len(failed) == 1:  # the look right before the clean-up: the cover comes just after it
                    failed.append((len(ran), *self._swap_cover(prof.path)))
                return said

            with (
                mock.patch.object(storage.os, "open", side_effect=opening),
                mock.patch.object(storage.Container, "own_volume_refusal", autospec=True, side_effect=refusal),
                mock.patch.object(log, "event", lambda name, **fields: events.append((name, fields))),
                self.assertRaises(storage.StorageError) as ctx,
            ):
                box.mount(again)
        self.assertEqual((ctx.exception.code, str(ctx.exception)), ("storage-failed", "PermissionError"))
        self.assertEqual(len(failed), 2)  # the open failed, and the cover came after the look that followed
        start, kept, aside = failed[1]
        self.assertEqual(ran[start:], [])
        self.assertEqual(kept.read_text(), MARKER)  # the cover is still mounted
        self.assertIn(str(aside), storage.mounted_paths())  # and the volume, decrypted, where it was moved
        self.assertEqual(self._refusals(events), ["other-mount"])
        self.assertTrue(self._left_open(ctx.exception))

    def test_an_open_volume_that_cannot_be_opened_logs_the_clean_up_it_refuses(self):
        # _already_open(): the open of the volume for its check failed, and the O_PATH handle on P that the clean-up
        # would compare could not be taken ("no-handle"), or reached something other than the profile's own volume
        # alone ("not-own-volume"). Nothing is unmounted, the error is the open's, and the refusal is logged.
        prof, _ = self.encrypted_profile()
        box = profiles.container(prof)
        self.addCleanup(profiles.unlock(prof, password=PASSWORD).lock)
        again = box.load_vault()
        again.unlock_password(PASSWORD)
        self.addCleanup(again.lock)
        real_open, real_refusal = os.open, storage.Container.own_volume_refusal

        def opening(path, flags, *args, **kwargs):  # the open of the volume for its check
            if os.fspath(path) == os.fspath(prof.path) and flags == os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC:
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), os.fspath(path))
            return real_open(path, flags, *args, **kwargs)

        def refusal(this, *args, **kwargs):  # a handle on P reaches something other than the volume alone
            return "another file system" if len(args) == 1 else real_refusal(this, *args, **kwargs)

        for case, code in (("no handle", "no-handle"), ("not own", "not-own-volume")):
            with self.subTest(case):
                events: list = []
                patched = (
                    mock.patch.object(storage.Container, "_anchor", return_value=None)
                    if case == "no handle"
                    else mock.patch.object(storage.Container, "own_volume_refusal", autospec=True, side_effect=refusal)
                )
                with (
                    self._fusermounts() as ran,
                    patched,
                    mock.patch.object(storage.os, "open", side_effect=opening),
                    mock.patch.object(log, "event", lambda name, _events=events, **fields: _events.append((name, fields))),
                    self.assertRaises(storage.StorageError) as ctx,
                ):
                    box.mount(again)
                self.assertEqual((ctx.exception.code, str(ctx.exception)), ("storage-failed", "PermissionError"))
                self.assertEqual(ran, [])  # nothing was unmounted
                self.assertTrue(self._volume_at(box))
                self.assertEqual(box.mount_kinds(strict=True), (True, False))  # still the profile's own volume alone
                self.assertEqual(self._refusals(events), [code])
                self.assertTrue(self._left_open(ctx.exception))
        box.unmount()
        self.assertFalse(box.mounted())

    def _api_unlock(self, prof: profile.Profile, *, cover=None) -> dict:
        """The helper's answer (`vault api`, _api) to an unlock of `prof` whose generation check fails ("rollback")
        after it called `cover(prof)`, as the Shell's pages and the chooser read it."""

        def check(_box, _vault, *_args, **_kwargs):
            if cover is not None:
                cover(prof)
            raise storage.StorageError("rollback", "vault.json is older than the profile it protects")

        request = {"op": "unlock", "path": str(prof.path), "method": "password", "secret": PASSWORD}
        out = io.StringIO()
        with (
            mock.patch.object(storage.Container, "_check_state", autospec=True, side_effect=check),
            mock.patch.object(sys, "stdin", io.StringIO(json.dumps(request))),
            contextlib.redirect_stdout(out),
        ):
            self.assertEqual(vault_cli._api(argparse.Namespace()), 0)
        return json.loads(out.getvalue())

    def test_a_damaged_record_after_a_refused_clean_up_is_said_storage_failed_left_unlocked(self):
        # #1570 review: a check that fails with an OSError or ValueError (a damaged state.json, say) is said as
        # "storage-failed"; after a refused clean-up that error is marked too, and the helper answers
        # "storage-failed-left-open". Both places that turn such an error into "storage-failed": a fresh unlock (mount)
        # and an unlock of the open profile (_already_open).
        for open_first in (False, True):
            with self.subTest(open_first=open_first):
                _prof, _box, error, events = self._failed_check(
                    open_first=open_first,
                    cover=lambda prof: self._swap_cover(prof.path),
                    name=f"damaged-{open_first:d}",
                    raised=ValueError("state.json is not JSON"),
                )
                self.assertEqual(error.code, "storage-failed")
                self.assertEqual(self._refusals(events), ["other-mount"])
                self.assertTrue(self._left_open(error))
                self.assertEqual(vault_cli.answer_code(error), "storage-failed-left-open")
                said = vault_cli.refusal(error, "fallback")
                self.assertEqual(said, vault_cli.LEFT_OPEN["storage-failed"])
                # no check may have run for storage-failed (a P that could not be opened): none named (#1571 review)
                self.assertIn("Nulavio could not lock the profile again, so it was left unlocked: lock it", said)
        _prof, _box, usual, _events = self._failed_check(open_first=False, name="damaged-usual", raised=ValueError("x"))
        self.assertEqual((usual.code, self._left_open(usual)), ("storage-failed", False))

    def test_after_a_refused_clean_up_the_unlocks_error_says_the_profile_was_left_open(self):
        # #1570: a refused clean-up leaves the volume mounted and decrypted, and the unlock still fails with the check's
        # own error, whose words said that nothing was opened: in the CLI (refusal(), what `nulavio vault unlock` and
        # `nulavio run` say) and in the helper's answer, which the Shell's pages and the chooser word by its code. Both
        # say now that the profile was left unlocked and what to do; the usual case, the volume unmounted, keeps its words.
        _prof, _box, usual, _events = self._failed_check(open_first=False, name="usual")
        self.assertEqual(vault_cli.refusal(usual, "fallback"), vault_cli.MESSAGES["rollback"])
        self.assertIn("nothing was opened", vault_cli.refusal(usual, "fallback"))

        for open_first in (False, True):
            with self.subTest(open_first=open_first):
                _prof, _box, error, _events = self._failed_check(
                    open_first=open_first, cover=lambda prof: self._swap_cover(prof.path), name=f"left-{open_first:d}"
                )
                said = vault_cli.refusal(error, "fallback")
                self.assertEqual(said, vault_cli.LEFT_OPEN["rollback"])
                self.assertTrue(said.startswith("the profile's key file is older than the profile (restored from a backup?); "))
                self.assertIn(
                    "could not lock the profile again after the check, so it was left unlocked: "
                    "lock it (`nulavio vault lock`), or check what is mounted at its folder",
                    said,
                )
                self.assertNotIn("nothing was opened", said)

        usual_prof, _ = self.encrypted_profile("api-usual")
        self.assertEqual(self._api_unlock(usual_prof), {"error": "rollback"})
        left_prof, _ = self.encrypted_profile("api-left")
        self.assertEqual(
            self._api_unlock(left_prof, cover=lambda prof: self._swap_cover(prof.path)), {"error": "rollback-left-open"}
        )

    def test_a_phone_unlocks_failure_after_a_refused_clean_up_says_the_profile_was_left_open(self):
        # #1570: a phone unlock's failure reaches the unlock page through the session's status (`error`), not through
        # the helper's answer: the same code there.
        for flagged, code in ((False, "rollback"), (True, "rollback-left-open")):
            with self.subTest(left_open=flagged):
                error = storage.StorageError("rollback", "vault.json is older than the profile it protects")
                if flagged:
                    error.left_open = True
                sessions: list = []

                def unlock(session, _request, _emit, error=error, sessions=sessions):
                    sessions.append(session)
                    raise error

                request = io.StringIO(json.dumps({"kind": "unlock", "path": str(self.tmp / "work")}))
                read, write = os.pipe()
                with (
                    os.fdopen(read) as answer,
                    mock.patch.object(sys, "stdin", request),
                    mock.patch.object(sys, "stdout", os.fdopen(write, "w")),
                    mock.patch.object(phone_session, "unlock", side_effect=unlock),
                    mock.patch.object(phone_session, "_serve", return_value=mock.Mock()),
                    mock.patch.object(phone_session, "socket_path", return_value=self.tmp / "phone.sock"),
                    mock.patch.object(phone_session, "LINGER", 0),
                ):
                    self.assertEqual(phone_session.main(), 0)
                    self.assertEqual(json.loads(answer.readline()), {"error": code})
                self.assertEqual(sessions[0].status()["error"], code)

    def test_a_profile_removed_after_its_failed_check_is_not_said_left_open(self):
        # #1570: a new protected profile (profiles.create) and a protection of an existing one (encrypt_existing) mount
        # the volume and check it too. When their clean-up is refused, what follows removes the volume (destroy(),
        # _undo()), so the error that reaches the person does not say it was left unlocked.
        def check(_box, _vault, *_args, **_kwargs):
            raise storage.StorageError("rollback", "vault.json is older than the profile it protects")

        refused = ("other-mount", "a lookup of the profile's folder reaches another file system than its volume")
        with (
            mock.patch.object(storage.Container, "_check_state", autospec=True, side_effect=check),
            mock.patch.object(storage.Container, "_cleanup_refusal", return_value=refused),
        ):
            with self.assertRaises(storage.StorageError) as made:
                self.encrypted_profile("made")
            plain = self.tmp / "plain"
            plain.mkdir()
            (plain / "places.sqlite").write_text(MARKER)
            box = storage.Container(plain)
            box.root.mkdir(mode=0o700)
            vault = Vault.create(box.vault_path)
            vault.add_password(PASSWORD, FAST)
            with self.assertRaises(storage.StorageError) as protected:
                storage.encrypt_existing(plain, vault)
        for error in (made.exception, protected.exception):
            self.assertEqual(error.code, "rollback")
            self.assertFalse(self._left_open(error))
        self.assertEqual((plain / "places.sqlite").read_text(), MARKER)
        self.assertFalse(box.root.exists())
        self.assertEqual(storage.mounted_paths() & {str(plain)}, set())


if __name__ == "__main__":
    unittest.main()
