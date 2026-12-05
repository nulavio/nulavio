"""Temporary profiles: a fresh engine profile that is deleted when its browser closes.

Where it lives: ``$XDG_RUNTIME_DIR/nulavio/temporary/tmp-<random>/``. On
systemd desktops that directory is a per-user tmpfs, so the profile is kept
in memory and also disappears at logout or reboot. Memory pages can still
reach a swap device; :func:`storage` reports which case applies, and the UI
only says "kept in memory" when no swap on disk is active (a zram device
without a backing device is memory; anything else, or what cannot be read,
counts as disk). Without a private
runtime directory the profile goes to the cache directory on disk and is
reported as such.

Lifecycle: :func:`create` makes the directory and takes an exclusive
``flock`` on its guard file. Whoever holds that lock deletes the profile:
the supervising ``nulavio run --temporary`` process, or a detached reaper
started for the browser (:func:`spawn_reaper`), which waits for the engine
to take the profile and then for it to exit. A directory whose guard lock is
free and whose engine is gone is an orphan (the reaper was killed); the next
:func:`create` removes it.

Deletion is limited to directories directly under the temporary root that
carry the marker file, never through a symlink.
"""

from __future__ import annotations

import datetime as _dt
import fcntl
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import log, paths, profile

MARKER = "nulavio-temporary.json"
GUARD = "nulavio-temporary.lock"
PREFIX = "tmp-"
SCHEMA = 1

# Written into the new profile's prefs.js. Each one follows from "deleted on close".
PREFS: dict[str, bool | str] = {
    "nulavio.profile.temporary": True,  # the Shell shows the temporary identity
    "browser.download.manager.addToRecentDocs": False,  # downloads stay out of the desktop's recent files
    "signon.rememberSignons": False,  # a password saved here would be deleted with the profile
    "browser.sessionstore.resume_from_crash": False,  # nothing to restore after a crash
    "browser.shell.checkDefaultBrowser": False,  # not the place to ask
    "browser.startup.homepage_override.mstone": "ignore",  # no "what's new" page on every start
}


class TemporaryError(RuntimeError):
    def __init__(self, code: str, message: str | None = None):
        super().__init__(message or code)
        self.code = code


@dataclass
class Temporary:
    path: Path
    in_memory: bool
    swap_on_disk: bool
    guard_fd: int

    @property
    def profile(self) -> profile.Profile:
        return profile.Profile(name="temporary", path=self.path)

    def release(self) -> None:
        try:
            os.close(self.guard_fd)
        except OSError:
            pass


# -- where ---------------------------------------------------------------------------


def root() -> Path:
    runtime = paths.runtime_home()
    base = runtime / "temporary" if runtime else paths.cache_home() / "temporary"
    return paths.ensure_private_dir(base)


def filesystem_type(path: Path, mountinfo: str | None = None) -> str | None:
    """Type of the filesystem holding `path` (longest matching mount point).

    The mount table is read and split as the Vault reads it (`paths.mountinfo_lines`): as bytes, split on " "
    only, so a name with other white space (a non-breaking space) is not cut there, and each name unescaped, then
    decoded as paths are, so another mount's name that is not UTF-8 does not stop a temporary profile (#942). A
    caller's own table (`mountinfo`) is encoded as paths are first."""
    lines = paths.mountinfo_lines() if mountinfo is None else os.fsencode(mountinfo).split(b"\n")
    target = os.path.realpath(path)
    best, best_type = "", None
    for line in lines:
        before, sep, after = line.partition(b" - ")
        fields = before.split(b" ")
        if not sep or len(fields) < 5 or not after:
            continue
        mount_point = paths.unescape_mount_field(fields[4])
        inside = target == mount_point or target.startswith(mount_point.rstrip("/") + "/")
        if inside and len(mount_point) >= len(best):
            best, best_type = mount_point, os.fsdecode(after.split(b" ")[0])
    return best_type


def swap_on_disk(swaps: str | None = None) -> bool:
    """True if a swap area other than compressed RAM (zram) without a backing device may be active.

    A row counts as memory only when it is a zram block device (`_zram_in_memory`): its name alone does not say so
    (#958). Whatever cannot be read or told apart counts as possible swap on disk."""
    if swaps is None:
        try:
            swaps = os.fsdecode(Path("/proc/swaps").read_bytes())  # a swap file's name need not be UTF-8 (#942)
        except OSError:
            return True  # unknown: do not claim memory only
    for line in swaps.split("\n")[1:]:
        # Columns are separated by spaces and tabs only (a name may hold other white space); a name's own spaces
        # and tabs are escaped. Only a zram device is in memory: a swap file is on the disk that holds it, whatever
        # its path starts with (#951 review, round 1).
        fields = [field for field in re.split(r"[ \t]+", line) if field]
        if not fields:
            continue
        kind = fields[1] if len(fields) > 1 else ""
        if kind != "partition" or not re.fullmatch(r"/dev/zram[0-9]+", fields[0]) or not _zram_in_memory(fields[0]):
            return True
    return False


def _zram_major() -> int | None:
    """zram's block-device major number, from the "Block devices:" part of /proc/devices; None if not listed."""
    try:
        devices = Path("/proc/devices").read_bytes()
    except OSError:
        return None
    block = False
    for line in devices.split(b"\n"):
        if line.endswith(b":"):
            block = line == b"Block devices:"
            continue
        fields = line.split()
        if block and len(fields) == 2 and fields[1] == b"zram" and fields[0].isdigit():
            return int(fields[0])
    return None


def _zram_in_memory(node: str) -> bool:
    """True if the swap area named `node` is a zram device that writes nothing to a disk (#958).

    The node must be a block device whose major number is zram's: an administrator can make a disk partition's node
    under a zram name. The device must have no backing device (`backing_dev` "none" or empty): with one, zram writes
    idle or incompressible pages to that partition. A zram device takes a backing device only before it is set up,
    so this does not change while it is swap. A `backing_dev` that is missing (a kernel without writeback) or cannot
    be read is not known to be none. The node is read as it is now at that name: a node an administrator mounts over
    the name after `swapon` is not told apart (root is out of scope, residual risks)."""
    zram_major = _zram_major()
    if zram_major is None:
        return False
    try:
        st = os.stat(node)
    except (OSError, ValueError):
        return False
    if not stat.S_ISBLK(st.st_mode) or os.major(st.st_rdev) != zram_major:
        return False
    entry = Path("/sys/dev/block") / f"{os.major(st.st_rdev)}:{os.minor(st.st_rdev)}"
    try:
        backing = (entry / "backing_dev").read_bytes()
    except OSError:
        return False
    return backing.strip() in (b"", b"none")


def storage(path: Path) -> tuple[bool, bool]:
    """(in_memory, swap_on_disk) for a profile at `path`."""
    in_memory = filesystem_type(path) in ("tmpfs", "ramfs")
    return in_memory, swap_on_disk() if in_memory else False


# -- create and delete -------------------------------------------------------------


def _hold(path: Path) -> int:
    fd = os.open(path / GUARD, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, paths.PRIVATE_FILE_MODE)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise
    return fd


def create() -> Temporary:
    """A new, empty temporary profile; the caller holds its guard lock until it deletes it."""
    base = root()
    cleanup(base)
    path = base / f"{PREFIX}{secrets.token_hex(6)}"
    os.mkdir(path, paths.PRIVATE_DIR_MODE)
    fd = _hold(path)
    in_memory, swap = storage(path)
    now = _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds")
    marker = {"schema": SCHEMA, "created": now, "in_memory": in_memory, "swap_on_disk": swap}
    paths.write_private_file(path / MARKER, json.dumps(marker, indent=2) + "\n")
    prof = profile.Profile(name="temporary", path=path)
    prof.save_settings(
        {
            "schema": profile.SETTINGS_SCHEMA,
            "created": now,
            "baseline_version": profile.BASELINE_VERSION,
            "provider": "builtin",
            "locale": profile.ui_language(),
            "seeded": {},
            "pending_prefs": {},
            "temporary": True,
        }
    )
    lines = ["// Nulavio: temporary profile, deleted when its browser closes"]
    lines += [f"user_pref({json.dumps(name)}, {json.dumps(value)});" for name, value in PREFS.items()]
    paths.write_private_file(path / "prefs.js", "\n".join(lines) + "\n")
    log.event("temporary.create", in_memory=in_memory, swap_on_disk=swap)
    return Temporary(path=path, in_memory=in_memory, swap_on_disk=swap, guard_fd=fd)


def _checked(path: Path) -> Path:
    """`path` if it is a temporary profile directory Nulavio may delete; raises otherwise."""
    base = root().resolve()
    path = Path(path)
    if path.is_symlink() or path.parent.resolve() != base or not path.name.startswith(PREFIX):
        raise TemporaryError("not-temporary", f"not a temporary profile: {path}")
    if not (path / MARKER).is_file():
        raise TemporaryError("not-temporary", f"no marker in {path}")
    return path


def remove(path: Path, *, attempts: int = 20, pause: float = 0.5) -> None:
    """Delete a temporary profile. Its engine must be gone (helper processes may still be closing files)."""
    path = _checked(path)
    if profile.Profile(name="temporary", path=path).running_pid():
        raise TemporaryError("in-use", "the temporary profile is still open")
    if not shutil.rmtree.avoids_symlink_attacks:  # Linux has the fd-based version, which never follows links
        raise TemporaryError("unsafe-platform")
    for attempt in range(attempts):
        try:
            shutil.rmtree(path)
            break
        except FileNotFoundError:
            break
        except OSError:
            if attempt == attempts - 1:
                raise
            time.sleep(pause)  # a closing helper process was still writing a file
    log.event("temporary.delete")


def cleanup(base: Path | None = None) -> int:
    """Delete orphaned temporary profiles: nobody holds the guard lock and no engine uses them."""
    base = base or root()
    removed = 0
    for entry in base.iterdir():
        if not entry.name.startswith(PREFIX) or entry.is_symlink() or not entry.is_dir():
            continue
        if not (entry / MARKER).is_file():
            continue  # half-created a moment ago, or not ours
        try:
            fd = _hold(entry)
        except BlockingIOError:
            continue  # its supervisor or reaper is alive
        except OSError:
            continue
        try:
            if profile.Profile(name="temporary", path=entry).running_pid():
                continue
            remove(entry)
            removed += 1
        except (OSError, TemporaryError):
            continue
        finally:
            os.close(fd)
    if removed:
        log.event("temporary.cleanup", removed=removed)
    return removed


# -- the reaper (profiles opened by the browser) ------------------------------------


def reap(path: Path, guard_fd: int | None = None, *, grace: float = 120.0, poll: float = 0.5) -> str:
    """Delete the profile once its engine has come and gone. Returns what happened, for the log."""
    path = _checked(path)
    if guard_fd is not None:
        fcntl.flock(guard_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # inherited: already ours; fails loudly otherwise
    prof = profile.Profile(name="temporary", path=path)
    deadline = time.monotonic() + grace
    while not prof.running_pid():
        if time.monotonic() > deadline:
            remove(path)
            return "unused"
        time.sleep(poll)
    while prof.running_pid():
        time.sleep(poll)
    remove(path)
    return "closed"


def spawn_reaper(temp: Temporary, *, grace: float = 120.0) -> subprocess.Popen:
    """A detached process that inherits the guard lock and deletes the profile after its browser closes."""
    launcher_dir = Path(__file__).resolve().parents[1]
    bootstrap = "import sys; sys.path.insert(0, sys.argv[1]); from nulavio_launcher.cli import main; sys.exit(main(sys.argv[2:]))"
    os.set_inheritable(temp.guard_fd, True)
    try:
        return subprocess.Popen(
            [sys.executable, "-I", "-c", bootstrap, str(launcher_dir), "temporary", "reap",
             "--path", str(temp.path), "--guard-fd", str(temp.guard_fd), "--grace", str(grace)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            pass_fds=(temp.guard_fd,),
        )  # fmt: skip
    finally:
        os.set_inheritable(temp.guard_fd, False)


# -- helper API for the browser (Shell) --------------------------------------------


def api_request(request: dict) -> dict:
    op = request.get("op")
    if op == "create":
        temp = create()
        try:
            spawn_reaper(temp)
        except OSError:
            remove(temp.path)
            raise
        finally:
            temp.release()  # the reaper holds the lock now
        return {"path": str(temp.path), "inMemory": temp.in_memory, "swapOnDisk": temp.swap_on_disk}
    raise TemporaryError("bad-request", "op")
