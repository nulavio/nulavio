"""A folder at `P.plaintext-migrating` with a file system mounted at a folder inside it, on a real engine (#991, #1493).

The helper refuses it as "storage-failed", with the entry and what it is beside the code, since it may be the
protection's own folder, and keeps it as it is, the mount included; the Shell says it as "staging-mounted-inside".
The integration tests that show its words on each surface set it up here, in the same way: a protection of a plain
profile stopped after its rename (its files staged, no key file yet, as tests/lib/vault_interrupt.py stops it), then
another container's gocryptfs volume, mounted by this user at a folder inside the staged one, with a file of its own in
it (TB6). Nothing stays mounted and no engine stays on the profile after the test, whatever failed: both are clean-ups
of the test case, registered when this is made.

Kept apart from vault_interrupt.py, which the launcher's unit tests import too: this one needs the harness, which sets
the environment of the process that imports it.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import harness
from fuse_cleanup import unmount_under
from vault_interrupt import INTERRUPTED_MIGRATION

from nulavio_launcher.vault import storage
from nulavio_launcher.vault.core import Vault

MARKER = "the mount's own file"


class StagedMount:
    """The staged folder of profile folder `path` and the mount inside it, for test case `case`.

    `engines` lists the engines on `path` (the caller's own reading, which tells an engine from the Vault's watcher);
    `tmp` is the session's temporary folder, where the script and the other container go, named by `tag`.
    """

    def __init__(self, case, path: Path, *, tmp: Path, password: str, engines: Callable[[], list[int]], tag: str):
        self.case = case
        self.path = path
        self.staging = path.with_name(path.name + ".plaintext-migrating")
        self.sub = self.staging / "sub"
        self.box = storage.Container(path)
        self.files = [f"file{i}.txt" for i in range(10)]
        self.interrupted = False
        self._tmp, self._password, self._engines, self._tag = tmp, password, engines, tag
        case.addCleanup(self._unmount)
        case.addCleanup(self._stop)  # run first (last in, first out); an error in it does not skip the unmount

    def interrupt(self) -> None:
        """A protection of the plain profile at `path` stopped after its rename: its files in the staged folder, no
        key file yet (#1023)."""
        for name in self.files:
            (self.path / name).write_text(f"kept {name}")
        script = self._tmp / f"vault-interrupt-{self._tag}.py"
        script.write_text(INTERRUPTED_MIGRATION)
        launcher = Path(storage.__file__).resolve().parents[2]
        done = subprocess.run(  # nosemgrep: nulavio-py-secret-in-argv -- artificial password of a throwaway test vault
            [sys.executable, "-I", str(script), str(launcher), str(self.path), "kill-after-rename", self._password],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.case.assertEqual(done.returncode, -signal.SIGKILL, done.stderr)
        self.case.assertTrue(self.staging.is_dir())
        self.case.assertFalse(self.path.exists())
        self.case.assertFalse(self.box.vault_path.exists())
        self.interrupted = True

    def mount(self) -> None:
        """Another container's volume, mounted at a folder inside the staged one, with a file of its own in it. The
        staged folder is the one interrupt() left, or one the caller made."""
        other = storage.Container(self._tmp / f"montado-{self._tag}-other")
        other.root.mkdir(mode=0o700)
        vault = Vault.create(other.vault_path)
        vault.add_password(self._password, {"ops": 1, "mem": 8 * 1024 * 1024})
        vault.save()
        other.init(vault)
        self.sub.mkdir()
        other._gocryptfs(["-q", "-nosyslog", str(other.cipher), str(self.sub)], storage.storage_password(vault))
        self.case.assertTrue(os.path.ismount(self.sub))
        (self.sub / "kept.txt").write_text(MARKER)

    def assert_kept(self) -> None:
        """Kept as it was: the staged files, the mount and its file; after interrupt(), no P and no key file made."""
        self.case.assertTrue(self.staging.is_dir())
        if self.interrupted:
            names = sorted(p.name for p in self.staging.iterdir())
            self.case.assertTrue(set(self.files) <= set(names), names)
        self.case.assertTrue(os.path.ismount(self.sub))
        self.case.assertEqual((self.sub / "kept.txt").read_text(), MARKER)
        if self.interrupted:
            self.case.assertFalse(self.path.exists())
            self.case.assertFalse(self.box.vault_path.exists())

    def release(self) -> None:
        """The mount alone goes: the next use of the profile settles what is staged."""
        subprocess.run(["fusermount3", "-u", str(self.sub)], check=True, capture_output=True)

    def _stop(self) -> None:
        # A failure must not leave an engine on P: asked to stop, then killed if it did not, each through a handle
        # checked to be that engine (harness.signal_checked).
        for sig, wait in ((signal.SIGTERM, 30), (signal.SIGKILL, 10)):
            harness.signal_checked(self._engines(), sig, lambda pid: pid in self._engines())
            if harness.wait_until(lambda: not self._engines(), timeout=wait):
                return

    def _unmount(self) -> None:
        # Nothing stays mounted, whatever failed: the folder inside the staged one, or inside P had it been moved back
        # there with the mount (an undo that went past it). Detached lazily, as the unit tests' clean-up does, and
        # never under an engine still on P: one that outlived the kill leaves the mounts to the session's clean-up,
        # which stops its processes before it unmounts (#1038).
        for root in (self.staging, self.path):
            if self._engines():
                return
            unmount_under(Path(os.path.realpath(root)), storage.mounted_paths())
