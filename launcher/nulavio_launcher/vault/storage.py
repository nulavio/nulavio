"""Encrypted profile storage (ADR 0006, decision D2): one gocryptfs container per profile.

Layout, for a profile directory P (what the engine opens with --profile):

    P            mount point: empty and read-only (0500) while locked, and read-only
                 underneath the volume while unlocked
    P.vault/     vault.json (envelopes) and cipher/ (gocryptfs, XChaCha20-Poly1305)

The volume password is derived from the profile DEK (`storage/gocryptfs`), so
only an unlock method that releases the DEK can open it. It goes to gocryptfs
on stdin, never on the command line or disk. A locked mount point is
read-only, so an engine started on it directly cannot write plaintext there.
Inside the volume, `.nulavio-vault/state.json` mirrors the vault's generation
to detect a rolled-back vault.json (threat model U-T21). A change to the unlock
methods records the new generation there even while the profile is locked
(`Container.recording`), through a mount of its own that no profile path sees.

A new key for the volume (`rekey`, ADR 0015): a second volume under P.vault/rekey/, made for a new
DEK, takes a checked copy of the files and then the first one's place.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import signal
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import NamedTuple

from .. import log, paths, profile
from ..paths import mountinfo_lines, unescape_mount_field
from . import sodium
from .core import Vault, VaultError, _generation, kdf, printable, read_key_file

LOCKED_MODE = 0o500
# What reading or writing the record inside the volume can raise besides a StorageError: the
# volume gone, or a record that is not what this program wrote (one nested too deep for the JSON
# decoder too, #1011 review, and one whose generation reads as infinity, round 2).
RECORD_ERRORS = (OSError, ValueError, TypeError, AttributeError, RecursionError, OverflowError)
STATE_DIR = ".nulavio-vault"
# The most any read of that record takes (Container._refuse_older): the record Nulavio writes is a profile id and a
# counter, well under 100 bytes. A larger one is never read whole, which could end the read with a MemoryError: for
# `status` it vouches for nothing (#1061 review, round 3), and an unlock, a mount, a change to the unlock methods and a
# new key refuse it as "storage-failed" (#1079).
RECORD_READ_LIMIT = 64 * 1024
TIMEOUT = 60
# How long the end of an unmount waits for the state lock before it leaves the bare folder to the holder: longer than
# a holder takes from its last look to letting the lock go (Container._lock_bare_unless_busy).
UNMOUNT_LOCK_WAIT = 2.0


class StorageError(VaultError):
    pass


class CleanupRefused(StorageError):
    """An unlock's clean-up after a failed generation check that refused to unmount (Container._unmount_checked, #991):
    nothing was unmounted, and the volume stays mounted and decrypted. "storage-failed", which the unlock leaves under
    the check's own error, marked `left_open` (Container._clean_up, #1570)."""

    def __init__(self, message: str):
        super().__init__("storage-failed", message)


def _left_open(exc: BaseException, refused: bool) -> BaseException:
    """`exc`, the error of an unlock whose generation check failed, marked as one whose clean-up refused to unmount the
    volume and left it mounted (VaultError.left_open, #1570) when `refused`. Another exception (an interrupt) is not."""
    if refused and isinstance(exc, VaultError):
        exc.left_open = True
    return exc


class EngineOnProfile(StorageError):
    """An interrupted protection that is not undone while an engine has the profile open (#1033): "in-use", as the
    helper's answer and the Shell's words have it. Or while one may have it open: its lock is there and cannot be
    read (`pid` None, "storage-failed", #1043 review). Only a lock request or the watcher goes on past it
    (profiles.container's `closing`)."""

    def __init__(self, pid: int | None):
        if pid is None:
            super().__init__(
                "storage-failed",
                "protecting this profile was interrupted, and its engine lock could not be read, so Nulavio may have it "
                "open: it is not undone, and nothing was changed",
            )
            return
        super().__init__(
            "in-use",
            f"protecting this profile was interrupted, and Nulavio has it open now (pid {pid}): it is not undone while "
            "the profile is open, and nothing was changed. Close the profile's windows, then use it again",
        )


class MigrationRunning(StorageError):
    """A folder of the user's at P.plaintext-migrating while another process holds the protection's lock, still there
    once recover_interrupted() has waited for it (#1191): a protection running now (encrypt_existing() holds that lock
    while it copies into the volume), or another call settling one that was stopped. "migrating", the code the Shell
    already says for a protection it cannot settle now, and nothing is settled or changed. recover_interrupted()
    returned None for it before, as for nothing to do, and every caller went on as if nothing were staged: `nulavio run`
    started an engine on a P that the holder was still copying into or was about to undo, or that it refused as no
    protection's. Only a lock request and the watcher go on past it (profiles.container's `closing`), as they did."""

    def __init__(self):
        super().__init__(
            "migrating",
            "protecting this profile is not finished, and another process is protecting it or settling it now: nothing "
            "was changed",
        )


class UnsafeStaging(StorageError):
    """What is at P.plaintext-migrating is not a protection's staged files (#1032): a link (one that leads nowhere
    too), a file, or a folder of another user's. encrypt_existing() only ever makes a folder of the user's there, by
    renaming the profile's folder; anything else, taken for that, had the undo delete P and put the entry in its
    place. P and the entry are left as they are. Only a lock request or the watcher goes on past it
    (profiles.container's `closing`).

    "staging-refused" (#1069), with `entry` and `what` for the person, who moves the entry away (vault.cli's
    refusal()). Except when what is there could not be read (`known` False: a look-up that failed, a mount table that
    could not be read): that may be the protection's own folder, never one to move away on a guess, so
    "storage-failed". And except a folder whose records match this profile's protection while the protected copy
    cannot be shown to be complete (`recognized`, #1181): it may hold the only copy that opens, so "staging-unproven",
    whose words say to keep both folders and move neither. And except a folder of the user's there refused because the
    profile's own folder P is a file, a link or another user's empty folder (`profile_folder`, #1192: _left_by_protection):
    moving the entry away is no fix there (P still cannot be opened, and through a link at P `nulavio run` opened the
    folder it leads to), so "profile-folder-refused", with `what` saying what P is, whose words name P and say to move
    nothing."""

    def __init__(self, what: str, entry: Path, *, known: bool = True, recognized: bool = False, profile_folder: bool = False):
        if not known:
            code = "storage-failed"
        elif recognized:
            code = "staging-unproven"
        else:
            code = "profile-folder-refused" if profile_folder else "staging-refused"
        said = f"the profile's own folder is {what}, and a folder" if profile_folder else what
        super().__init__(
            code,
            f"protecting this profile was interrupted, and {said} is where its files were set aside: it is not taken "
            "for them, and nothing was changed",
        )
        self.entry = entry
        self.what = what


class MountedAtProfile(StorageError):
    """A plain profile not protected because a file system is mounted at its folder P or at P.vault itself, refused
    by a protection before anything is made or moved (_start_migration). "storage-failed", as before, with the same
    detail, so the helper's answer and the Shell are as they were; `mount` is the folder the mount table names (P or
    P.vault as resolved) and `at_vault` which of the two it is, which vault.cli's refusal() names (#1526): the code's
    own words, about encrypted storage a plain profile does not have yet, named neither the mount nor its folder."""

    def __init__(self, mount: str, *, at_vault: bool):
        super().__init__("storage-failed", "a mounted directory cannot be used to stage a protection")
        self.mount = mount
        self.at_vault = at_vault


class MountedInProfile(StorageError):
    """A plain profile with a file system mounted at a folder inside it, refused by a protection before anything is
    moved (#991, _start_migration): the rename moved that mount along, the copy read its files into the volume, and the
    staged folder's deletion took them away through it. "storage-failed", as the helper's answer and the Shell know it
    (their words are #1493's); `mount` is the first such mount point, which vault.cli's refusal() names: the code's own
    words, about encrypted storage that a plain profile does not have yet, gave no way to find it (#991 review)."""

    def __init__(self, mount: str):
        super().__init__(
            "storage-failed",
            f"a file system is mounted at {printable(mount)}, a folder inside the profile's folder: it is not protected, "
            "and nothing was changed",
        )
        self.mount = mount


# What a folder at P.plaintext-migrating with a file system mounted at a folder inside it is said to be (#991):
# "storage-failed", and vault.cli names the entry with words of their own, which say what to unmount.
MOUNTED_INSIDE = "a folder with a file system mounted inside it"


def _staged_folder(staging: Path) -> bool:
    """Whether a protection's staged files are at `staging` (#1032): False when nothing is there, True for a real
    folder of this user's; UnsafeStaging for anything else. Read with lstat, so a link is seen as one, a link that leads
    nowhere too, as the Shell's readers see it (NulavioProfiles' #staging, the chooser's staging()).

    What it does not do: hold the folder for the caller, who goes on by its path. Only a process of the user's could
    put something else there in between, and that is out of the threat model (TB6), as for Container.check_root()."""
    try:
        st = os.lstat(staging)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise UnsafeStaging(f"an entry that cannot be read ({type(exc).__name__})", staging, known=False) from None
    if stat.S_ISLNK(st.st_mode):
        raise UnsafeStaging("a link", staging)
    # A file system mounted there (the user's SSHFS, a bind mount) has a folder of the user's as its root, and the undo
    # deleted P and P.vault before the rename of that mount point failed (EBUSY), or the "finished" branch deleted the
    # files in it (#1068 review, round 2). The rename that makes the staged folder fails on a mount point, so a protection
    # never leaves one there. Read by the mount table's mount point field alone (no type, source or id: #1017), and
    # strictly: a table that cannot be read is no proof that nothing is mounted there. Read before what the entry is, so
    # that a mounted file or a mount whose root is another user's is said to be mounted, which cannot be moved away
    # before it is unmounted (#1121 review); a table that cannot be read leaves a file or another user's folder as it is.
    # A mount point below it (the user's bind mount at P.plaintext-migrating/sub) is read from the same field, by path
    # components (#991): the rename that stages the folder moves one with it, so it may be the protection's own folder,
    # but the "finished" branch deleted the files on that mount and the undo moved it to P. "storage-failed", as a
    # folder whose mounts cannot be checked is, and left as it is, the mount included (MOUNTED_INSIDE, #991 review).
    try:
        where = staging.parent.resolve() / staging.name
        mounts = mounted_paths(strict=True)
        mounted, inside = str(where) in mounts, any(_mounted_in(mount, where) for mount in mounts)
    except (OSError, RuntimeError) as exc:  # RuntimeError: a link loop above it, on Python 3.11 and 3.12
        mounted, inside = exc, False
    if mounted is True:
        raise UnsafeStaging("a mounted file system", staging)
    if not stat.S_ISDIR(st.st_mode):
        raise UnsafeStaging("a file", staging)
    if st.st_uid != os.getuid():
        raise UnsafeStaging("a folder of another user's", staging)
    if mounted is not False:
        raise UnsafeStaging(f"a folder whose mounts cannot be checked ({type(mounted).__name__})", staging, known=False)
    if inside:
        raise UnsafeStaging(MOUNTED_INSIDE, staging, known=False)
    return True


def _mounted_in(mount: str, folder: Path) -> bool:
    """Whether a mount table's mount point (mounted_paths) is a folder below `folder` (resolved), by path components:
    P.plaintext-migrating-x is not below P.plaintext-migrating, nor is the folder itself."""
    return Path(mount) != folder and Path(mount).is_relative_to(folder)


def _staged(path: Path, staging: Path) -> bool:
    """_staged_folder(), read before the migration lock is asked for and again under it (#1068 review, round 1): an
    entry that is not a protection's is refused even while another run holds the lock, or when the lock itself cannot
    be taken. A refusal reads the mount table first, by its type field and the volume's source and root, with the mount
    a handle on P reaches (_protection_volume, #1017, #801, #1512): with another file system, a volume of another
    encrypted folder, or anything else but the protection's own volume alone (its peer included), at P it stays
    "storage-failed" (StorageError), which a lock request does not go on past (#1043 review), as the undo refuses it;
    UnsafeStaging, which it goes on past, only with nothing or the protection's volume at P.
    That read is strict (#1068 review, round 2): a mount table that cannot be read is "storage-failed" too
    (mount_check_failed), never taken for nothing at P. So is a P that is a link loop, on every Python (resolved_folder:
    UnresolvedFolder, #1109): never an exception the helper's answer does not read (a RuntimeError on Python 3.11 and
    3.12), nor nothing at P (from 3.13, where a lenient resolve returns the loop as given and the refusal stayed
    UnsafeStaging, which a lock request went on past). Any other P that cannot be resolved strictly is resolved
    leniently, as by the undo: a P that is gone is no reason to refuse otherwise."""
    try:
        return _staged_folder(staging)
    except UnsafeStaging:
        _check_staging_mount(path)
        raise


def _check_staging_mount(path: Path) -> None:
    """_protection_volume()'s strict look at P, for _staged() and a finished copy's marker: a look that failed (a mount
    table that cannot be read, a link loop at P) is mount_check_failed(); a refusal of what is at P keeps its own
    words and its type (StorageError), as in _undo(): the look read P and refused what it found (#1517)."""
    try:
        _protection_volume(Container(path), strict=True)
    except UnresolvedFolder as exc:  # P a link loop (#1109): a failed look
        raise mount_check_failed(path.name, exc) from None
    except StorageError:  # what is at P, refused: its own words (a StorageError is a RuntimeError)
        raise
    except (OSError, RuntimeError) as exc:
        raise mount_check_failed(path.name, exc) from None


def _present(entry: Path) -> bool:
    """os.path.lexists(), but a look-up that fails for another reason than "not there" (EIO, say) is not taken for
    nothing there: "storage-failed" (#1068 review, round 1)."""
    try:
        os.lstat(entry)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise StorageError("storage-failed", f"{entry} cannot be looked up ({type(exc).__name__})") from None
    return True


def _mount_id(fd: int) -> bytes | None:
    """The id of the mount an open handle is on, as the mount table's first field writes it: `mnt_id` in
    /proc/self/fdinfo (Linux 3.15 and later). The one reader of it (#1502), for the mount a handle on P reaches
    (reached_mount_id, #992), for the bare folder's repair (Container._on_parent_mount, #991) and for the clean-up
    after a failed generation check (Container._unmount_checked, #991). None when it cannot
    be read: the file cannot be read, has no `mnt_id`, or one that is not a number. Two Nones are not one mount. An id
    means something only while its handle is held open, as ids are per mount namespace and a freed one is reused
    (#979's caution). Nothing is read through the handle itself."""
    try:
        text = Path(f"/proc/self/fdinfo/{fd}").read_bytes()
    except OSError:
        return None
    for line in text.split(b"\n"):
        name, _, value = line.partition(b":")
        if name == b"mnt_id":
            value = value.strip()
            return value if value.isdigit() else None
    return None


def _remove_tree(top: Path, *, keep_top: bool = False, code: str = "storage-failed") -> None:
    """Delete the folder `top` and everything in it, never through another mount (#991): the clean-up's deletion of
    P.vault (destroy(), the undo) and of the staged folder ("finished"). `keep_top`: only what is in it (the undo keeps
    P.vault and its record until the profile is back). Nothing there is nothing to do.

    A look at the mount table first is not enough: a file system mounted in the folder after it (an automounter, a
    process of the user's) was walked, made writable and deleted through by shutil.rmtree, which goes by path. This
    walks through handles instead (O_NOFOLLOW: never a link), and every folder's handle must be on the mount `top`'s
    parent is on, by mount id (_mount_id, /proc/self/fdinfo), before anything in it is listed, made writable or
    removed; a folder whose mount id cannot be read is refused too. By the mount id alone, not the device: a Btrfs
    subvolume in the folder has a device of its own on the same mount, and is deleted as shutil.rmtree deleted it.
    So a file system mounted at `top` or at a folder in it before its handle is taken is refused, and one mounted
    there after it is not what the handle holds: what is removed through it is the folder underneath, and the
    removal of that folder's name, or of a file with a file system mounted over it, fails on the mount point (EBUSY).
    Either way StorageError(`code`), with what is left kept as it is, the mount included. A folder that is not
    owner-writable and listable is made so (0700), through its handle, before it is emptied, as the walk by path
    did."""
    try:
        parent = os.open(top.parent, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    except FileNotFoundError:
        return
    try:
        home = _mount_id(parent)
        if home is None:
            raise StorageError(code, f"the mount of {printable(top.parent.name)} cannot be read: {printable(top.name)} is kept")
        try:
            _remove_folder(parent, top.name, home, top, keep=keep_top, code=code)
        except FileNotFoundError:
            pass
    finally:
        os.close(parent)


def _remove_folder(parent: int, name: str, home: bytes, top: Path, *, keep: bool, code: str) -> None:
    """_remove_tree()'s walk of the folder `name` in the folder whose handle is `parent`."""
    held = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        if _mount_id(held) != home:
            raise StorageError(code, f"a file system is mounted in {printable(top.name)}, or its mount is unknown: it is kept")
        mode = stat.S_IMODE(os.fstat(held).st_mode)
        if mode & 0o700 != 0o700:
            os.chmod(f"/proc/self/fd/{held}", 0o700)
        folder = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=held)  # "." never crosses a mount
    finally:
        os.close(held)
    try:
        for entry in os.listdir(folder):
            try:
                if stat.S_ISDIR(os.lstat(entry, dir_fd=folder).st_mode):
                    _remove_folder(folder, entry, home, top, keep=False, code=code)
                else:
                    os.unlink(entry, dir_fd=folder)
            except FileNotFoundError:
                continue
            except OSError as exc:
                if exc.errno == errno.EBUSY:
                    raise StorageError(code, f"a file system is mounted in {printable(top.name)}: it is kept") from None
                raise
    finally:
        os.close(folder)
    if not keep:
        try:
            os.rmdir(name, dir_fd=parent)
        except OSError as exc:
            if exc.errno == errno.EBUSY:
                raise StorageError(code, f"a file system is mounted at {printable(top.name)} or in it: it is kept") from None
            raise


def _copy_staged(staging: Path, target: Path) -> None:
    """Copy the staged folder's files into the protection's volume mounted at `target` (#991), as shutil.copytree and
    shutil.copy2 did (links as links, modes, times, extended attributes), but read through handles, never through
    another mount. The strict look before the rename refuses a file system mounted inside P; one mounted in the staged
    folder after it was read by path, its files copied into the volume in place of the ones it covers, and the receipt
    then published for a copy without them. Here every folder and file is opened with O_NOFOLLOW relative to its
    folder's handle, and must be on the mount the staged folder's parent is on (by mount id, _mount_id, as
    _remove_tree() goes) before anything is read from it; one whose mount id cannot be read is refused too. A refusal
    is "storage-failed" before the receipt, so the caller undoes the protection and the staged files and the mount are
    kept. Anything but a folder, a link or a regular file (a FIFO, a socket) is refused, as the copy by path failed on
    it."""
    parent = os.open(staging.parent, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        home = _mount_id(parent)
        if home is None:
            raise StorageError("storage-failed", f"the mount of {printable(staging.parent.name)} cannot be read: nothing copied")
        _copy_folder(parent, staging.name, home, staging, target, top=True)
    finally:
        os.close(parent)


def _copy_folder(parent: int, name: str, home: bytes, staging: Path, dest: Path, *, top: bool) -> None:
    """_copy_staged()'s walk of the folder `name` in the folder whose handle is `parent`, into `dest` (made here, with
    the folder's modes and times once it is full, unless `top`: the volume's root keeps its own)."""
    refused = f"a file system is mounted in {printable(staging.name)}, or its mount is unknown: nothing on it is copied"
    held = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        if _mount_id(held) != home:
            raise StorageError("storage-failed", refused)
        folder = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=held)  # "." never crosses a mount
    finally:
        os.close(held)
    try:
        if not top:
            os.mkdir(dest)
        for entry in os.listdir(folder):
            info = os.stat(entry, dir_fd=folder, follow_symlinks=False)
            to = dest / entry
            if stat.S_ISLNK(info.st_mode):
                os.symlink(os.readlink(entry, dir_fd=folder), to)
                os.utime(to, ns=(info.st_atime_ns, info.st_mtime_ns), follow_symlinks=False)
            elif stat.S_ISDIR(info.st_mode):
                _copy_folder(folder, entry, home, staging, to, top=False)
            elif stat.S_ISREG(info.st_mode):
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC
                source = os.open(entry, flags, dir_fd=folder)
                try:
                    if _mount_id(source) != home or not stat.S_ISREG(os.fstat(source).st_mode):
                        raise StorageError("storage-failed", refused)
                    shutil.copy2(f"/proc/self/fd/{source}", to)  # the file this handle holds, not a lookup by name
                finally:
                    os.close(source)
            else:
                raise StorageError("storage-failed", f"{printable(entry)} in {printable(staging.name)} is not a file or a folder")
        if not top:
            shutil.copystat(f"/proc/self/fd/{folder}", dest)
    finally:
        os.close(folder)


class UnsafeVaultPath(StorageError, paths.UnsafePathError):
    """P.vault, or a file in it, that the Vault would follow to another folder or share with another file (I9, #841).
    A StorageError ("storage-failed") for the helper's answer and `nulavio vault`; a paths.UnsafePathError for the
    callers that refuse those already (the phone request, `nulavio` itself)."""


def tools_available() -> bool:
    return (
        bool(shutil.which("gocryptfs"))
        and bool(shutil.which("fusermount3") or shutil.which("fusermount"))
        and os.access("/dev/fuse", os.R_OK | os.W_OK)
    )


def storage_password(vault: Vault) -> str:
    """64 hex characters derived from the DEK; gocryptfs wraps its own master key with it."""
    if not vault.unlocked:
        raise StorageError("locked")
    key = kdf(vault.dek, "storage/gocryptfs", vault.profile_id)
    try:
        return bytes(key).hex()
    finally:
        sodium.memzero(key)


def mounted_paths(*, strict: bool = False) -> set[str]:
    """`strict`: a mount table that cannot be read raises its OSError instead of reading as an empty one
    (paths.mountinfo_lines)."""
    lines = mountinfo_lines(strict=strict)
    return {unescape_mount_field(fields[4]) for fields in (line.split(b" ") for line in lines) if len(fields) > 4}


class MountCheckFailed(StorageError):
    """mount_check_failed()'s error, "storage-failed". By its type the watcher tells a look at the mount table that
    could not be read, which it makes again after its poll, from any other failure (#1059). `os_error`: whether that
    look met an OSError, and its errno (a link loop at P, UnresolvedFolder, is none: the watcher stops at it); `spent`:
    how long the unmount it stopped had run (profiles._unmount_unless_taken sets it)."""

    os_error = False
    errno: int | None = None
    spent = 0.0


def mount_check_failed(name: str, exc: OSError | RuntimeError) -> MountCheckFailed:
    """The storage error of a lock that could not read the mount table, or resolve the profile's folder (a link loop:
    UnresolvedFolder), at one of its looks: never read as nothing mounted (#1050). `os_error` only for an OSError, the
    table that could not be read: a link loop is no passing failure, and the watcher stops at it (#1059, #1109)."""
    failed = MountCheckFailed("storage-failed", f"could not check whether profile '{name}' is mounted ({check_detail(exc)})")
    if isinstance(exc, OSError):
        failed.os_error, failed.errno = True, exc.errno
    return failed


def check_detail(exc: BaseException) -> str:
    """What a failed look at P says of itself, in one line: an OSError's own words, the resolve's for a link loop."""
    if isinstance(exc, UnresolvedFolder):
        text = exc.detail
    elif isinstance(exc, OSError) and exc.strerror:
        text = exc.strerror
    else:
        text = str(exc)
    return " ".join(text.split())


class UnresolvedFolder(StorageError):
    """The profile's folder P, or a folder above it, met as a symbolic link loop where it is resolved: "storage-failed"
    (mount_check_failed's words), the same on every Python (#1071, #1109). A lenient Path.resolve() of a loop raises
    RuntimeError on Python 3.11 and 3.12, which went past the handlers of a new key's recovery as a traceback, and from
    3.13 returns the path as given, which no row of the mount table names: a lock read nothing mounted at P and said
    the profile was locked. A RuntimeError still, as the one it replaces, so a look that already refused a failed resolve
    refuses this one; `detail` is the resolve's own words."""

    def __init__(self, path: Path, detail: str):
        self.detail = " ".join(detail.split())
        super().__init__("storage-failed", f"could not check whether profile '{printable(path.name)}' is mounted ({self.detail})")


def resolved_folder(path: Path, *, strict: bool = False) -> Path:
    """The profile's folder P resolved for a look at the mount table, the same way on every Python (#1071, #1109):
    strictly first, so that a link loop at P or above it raises UnresolvedFolder ("storage-failed"), never read as the
    path given (3.13 and later) nor a bare RuntimeError (3.11, 3.12). Any other failure of that strict resolve is raised
    with `strict` (`nulavio run`'s looks, mount_kinds); without, P is resolved leniently as before: a P that is gone,
    one this user cannot reach (EACCES), or the profile's volume with its gocryptfs daemon gone (ENOTCONN at P), which
    a lock still unmounts."""
    try:
        return path.resolve(strict=True)
    except (RecursionError, NotImplementedError):  # RuntimeErrors that are no link loop: as they are
        raise
    except RuntimeError as exc:  # a link loop, on Python 3.11 and 3.12
        raise UnresolvedFolder(path, str(exc)) from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:  # a link loop, from Python 3.13
            raise UnresolvedFolder(path, exc.strerror or str(exc)) from None
        if strict:
            raise
    try:
        return path.resolve()
    except (RecursionError, NotImplementedError):
        raise
    except RuntimeError as exc:  # a loop made since the strict look, on Python 3.11 and 3.12
        raise UnresolvedFolder(path, str(exc)) from None


def _engine_in_bare(folder: int) -> bool:
    """Whether an engine runs on the bare folder that `folder`, a handle on it, holds: an engine's lock is there (the link
    "<ip>:+<pid>"), and the folder's `.parentlock` is locked (fcntl), as the engine holds it for its whole session.
    The kernel lets that lock go when the process ends, and only a process that opened this folder's file holds it:
    the PID in the link is not enough, since a lock left by a crash can name a process that got the number later,
    another user's or an engine on another profile (#1076 review, round 3). Both are read through the handle, never
    by path: a file system mounted over P, or another folder put there for a while, is never what is read, nor what
    can make the read wait (round 3, #1087). Nothing here takes a lock: an engine starting meanwhile gets its own.
    A lock that cannot be read, or a `.parentlock` that is not a file, is no engine here: a single look cannot wait a
    grace period, so the folder is made read-only as before."""
    try:
        if not re.search(r":\+\d+$", os.readlink("lock", dir_fd=folder)):
            return False
    except OSError:
        return False
    held = profile.parentlock_holder(folder)  # the same F_GETLK as Profile.running_pid's (#1083)
    return held is not None and held[0]


def reached_mount_id(handle: int) -> bytes | None:
    """The id of the mount that `handle` is on (_mount_id): the mount a path lookup of P really reached, which the
    rows of the table at P need not be (#992). None when it cannot be read. A name of its own for what P reaches, which
    the tests that fake the mount table patch (tests/lib/mount_reach.py); the bare folder's repair reads _mount_id
    itself, so those fakes never decide it."""
    return _mount_id(handle)


class _MountRow(NamedTuple):
    """A row of the mount table at P: mount id, parent id, the root of the mount in its file system, type and source
    (the source as the table writes it, neither unescaped nor decoded), the device of its file system ("major:minor"),
    which a FUSE program cannot choose as it chooses its type and source (#1496), and its super options, which the
    kernel writes (user_fuse(), #1496 review)."""

    mount: bytes
    parent: bytes
    root: bytes
    kind: bytes
    source: bytes
    dev: bytes = b""
    options: bytes = b""


def user_fuse(kind: bytes | None, options: bytes) -> bool:
    """Whether a mount of the mount table, by its type and super options, is a FUSE file system mounted by this user
    (#1496 review): type `fuse`, `fuseblk` or `fuse.<subtype>`, with `user_id=<os.getuid()>` one of its super options,
    which the kernel writes from the uid that mounted it (fusermount's caller), not the FUSE program. In the
    launcher's mount namespace it is the usual file system the user's own processes can mount over a folder of theirs
    (TB6), through fusermount; any other needs root, a mount the administrator allows the user (an fstab `user`
    entry) or a setuid mount helper (residual-risks.md, R95). `fuseblk` is the same FUSE mount on a block
    device (ntfs-3g, say): mounted by root (udisks) it carries user_id=0 and is not the user's."""
    if kind is None or not (kind in (b"fuse", b"fuseblk") or kind.startswith(b"fuse.")):
        return False
    return b"user_id=" + str(os.getuid()).encode() in options.split(b",")


class MountLook(NamedTuple):
    """One look at the profile's folder P (Container._look_at_mountpoint): the rows of the mount table at P, the id of
    the mount a handle on P reaches (None when it could not be read), and that mount's type when the table has a row
    of it anywhere (a file system mounted over a folder above P, say)."""

    rows: list[_MountRow]
    reached: bytes | None
    reached_kind: bytes | None
    reached_options: bytes = b""  # that mount's super options, when the table has a row of it (#1496 review)

    def reached_user_fuse(self) -> bool:
        """Whether the mount a handle on P reaches is a FUSE file system mounted by this user (user_fuse())."""
        return self.reached is not None and user_fuse(self.reached_kind, self.reached_options)

    def visible(self) -> _MountRow | None:
        """The mount visible at P: the one a handle on P reached when it is a row there (_reached_row), else the
        table's (_visible_row)."""
        reached = _reached_row(self.rows, self.reached)
        return reached if reached is not None else _visible_row(self.rows)

    def hidden(self) -> bool:
        """Whether something is mounted at P and a handle on P is known to reach a mount that is none of the rows
        there: P's branch is covered by a file system mounted over a folder above it (#992). Or two rows at P that no
        row there covers are on different parent mounts and are not one mount at two places (the same device, mount
        root, type and source): one of them was mounted at P inside a file system mounted over a folder above P, which
        hides the other, and a handle on P reaches the one inside (#1496). Which of the two is P's own is not in the
        table, so either is refused. A peer of the volume, which a shared mount tree adds under a folder above P
        bind-mounted over itself (#992 review), or its copy under a recursive bind of that folder, is the volume: one
        mount, not hidden."""
        if not self.rows:
            return False
        if self.reached is not None and not any(row.mount == self.reached for row in self.rows):
            return True
        covered = {row.parent for row in self.rows}
        tops = [row for row in self.rows if row.mount not in covered]
        return any(one.parent != other.parent and _same_mount(one) != _same_mount(other) for one in tops for other in tops)


def _same_mount(row: _MountRow) -> tuple[bytes, bytes, bytes, bytes]:
    """What one mount shows at every place it is mounted (MountLook.hidden()): its root, type, source and device."""
    return row.root, row.kind, row.source, row.dev


def _visible_row(rows: list[_MountRow]) -> _MountRow | None:
    """The mount visible at P by the table alone: the last row there that no other row there has as its parent."""
    covered = {row.parent for row in rows}
    visible = [row for row in rows if row.mount not in covered]
    return visible[-1] if visible else None


def _reached_row(rows: list[_MountRow], reached: bytes | None) -> _MountRow | None:
    """The row at P of the mount a handle on P reached, when no other row there has it as its parent; None otherwise.
    The table can have more than one row at P that no other row there covers: with a folder above P bind-mounted over
    itself on a shared mount tree (the systemd default), a mount at P gets a peer at the same path under that bind,
    each with its own parent, and only the one the lookup reaches is visible (#992 review). A row the handle reached
    that another row at P covers was covered after the handle was taken: not visible. Compared with ==, row by row,
    last first: a test's stand-in id (tests/lib/mount_reach.py) equals any id, and then means the table's last
    uncovered row, as _visible_row() reads it."""
    if reached is None:
        return None
    covered = {row.parent for row in rows}
    for row in reversed(rows):
        if row.mount not in covered and row.mount == reached:
            return row
    return None


class Container:
    def __init__(self, mountpoint: Path):
        self.mountpoint = Path(mountpoint)
        self.new_volume = False  # made by this object's init() and not mounted yet: it has no record
        self._lock_owner: int | None = None  # the thread that holds the state lock through this object

    @property
    def root(self) -> Path:
        return self.mountpoint.with_name(self.mountpoint.name + ".vault")

    @property
    def cipher(self) -> Path:
        return self.root / "cipher"

    @property
    def vault_path(self) -> Path:
        return self.root / "vault.json"

    @property
    def state_path(self) -> Path:
        return self.mountpoint / STATE_DIR / "state.json"

    def exists(self) -> bool:
        return self.vault_path.exists() and (self.cipher / "gocryptfs.conf").exists()

    def mounted(self, *, strict: bool = False) -> bool:
        """Whether anything is mounted at the profile's directory. `strict`: a mount table that cannot be read raises
        its OSError instead of reading as nothing mounted, for a lock, which would otherwise do nothing and say the
        profile was locked (#1050). The directory is resolved by resolved_folder() either way: a link loop there raises
        UnresolvedFolder on every Python, never read as nothing mounted (#1071, #1109), and any other directory that
        cannot be resolved strictly is resolved leniently, so a lock still tries to unmount a volume whose folder it
        cannot reach (its daemon gone, say)."""
        return str(resolved_folder(self.mountpoint)) in mounted_paths(strict=strict)

    def serves_own_volume(self) -> bool:
        """Whether the profile's directory is mounted by gocryptfs from this profile's own P.vault/cipher, by the
        mount table's fields alone: nothing in P.vault is read or resolved. mounted() says only that something is
        mounted there (SSHFS, say); with P.vault refused, that is not enough to watch it and unmount it (#964 review,
        round 2). gocryptfs keeps the encrypted directory's path as given, so the parent may be named resolved too.
        Only the mount visible at P counts: one mounted over the volume there (SSHFS on top) has the volume's row as its
        parent, and that hidden row is not enough (round 3). The mount visible at P is the one a handle on P reaches
        (_reached_row, #992), and it must serve the whole volume (mount root "/"): not the volume's row when a path
        lookup of P reaches another mount (one over a folder above P, which a lock refuses as HiddenVolume), nor a bind
        mount of one of its folders. Unlike own_volume_refusal(), the whole volume bind-mounted over itself at P is
        accepted: it is still the profile's own volume, decrypted, and a lock takes both rows (#1001), so the
        lock-on-exit watcher is started for it, as before #992."""
        look = self._look_at_mountpoint()
        top = _reached_row(look.rows, look.reached)
        return top is not None and self._whole_own_volume(top)

    def _serves_own(self, at_target: list[_MountRow], reached: bytes | None) -> bool:
        """Whether the mount visible at P is this profile's own volume by the strict rule of _own_refusal(), on rows
        already read from the mount table at P and the mount a handle on P reached (_look_at_mountpoint): the rule
        mount_kinds() and own_volume_refusal() go by. serves_own_volume() is looser: it accepts the whole volume
        bind-mounted over itself (#992 review)."""
        return self._own_refusal(at_target, reached) is None

    def _own_refusal(self, at_target: list[_MountRow], reached: bytes | None) -> str | None:
        """Why the mount visible at P is not this profile's own volume, or None when it is (#801, #992). It is when it
        is the mount a handle on P reaches (_reached_row: a file system mounted over a folder above P hides P's whole
        branch, while the volume's row stays in the table), a gocryptfs volume served from this profile's own
        P.vault/cipher with the whole of it (mount root "/": a bind mount of one of its folders has the volume's type
        and source too), with no other row of the whole volume under it in the stack at P (the whole volume
        bind-mounted over itself has the same fields: the volume under it is covered). A peer of the volume at the
        same path, one a shared mount tree propagated under a folder above P bind-mounted over itself, is not under
        it: the lookup reaches one of them, and an unmount at P takes both. `reached` None (the handle could not be
        taken or its mount read) is not the volume."""
        top = _reached_row(at_target, reached)
        shown = top if top is not None else _visible_row(at_target)
        if shown is None or shown.kind != b"fuse.gocryptfs" or not self._own_source(shown.source):
            return "a volume of another encrypted folder is mounted at the profile's folder"
        if shown.root != b"/":
            return "a folder of the profile's volume, not the whole volume, is mounted at the profile's folder"
        if top is None:
            if reached is not None and any(row.mount == reached for row in at_target):
                return "another mount was made over the profile's volume at its folder"
            return "the profile's folder does not reach its volume: a file system is mounted over a folder above it"
        by_id = {row.mount: row for row in at_target}
        seen, below = {top.mount}, by_id.get(top.parent)
        while below is not None and below.mount not in seen:
            if self._whole_own_volume(below):
                return "the profile's volume is mounted at its folder more than once"
            seen.add(below.mount)
            below = by_id.get(below.parent)
        return None

    def _whole_own_volume(self, row: _MountRow) -> bool:
        return row.kind == b"fuse.gocryptfs" and row.root == b"/" and self._own_source(row.source)

    def _own_source(self, source: bytes) -> bool:
        """Whether a mount table's source field names this profile's own P.vault/cipher, as given or with its parent
        resolved (gocryptfs keeps the encrypted directory's path as it was given). Nothing in P.vault is read."""
        sources = {str(self.cipher), str(self.root.parent.resolve() / self.root.name / self.cipher.name)}
        return unescape_mount_field(source) in sources

    def own_volume_refusal(self, handle: int | None = None) -> str | None:
        """From one read of the mount table: None when what is mounted at P is this profile's own volume (gocryptfs
        alone at P, the mount visible there served from this profile's own P.vault/cipher, as _own_refusal() reads
        it), and otherwise why it is not. Another file system there, alone, over or under a volume, or nothing
        any more, is never the open profile (#984); neither is a gocryptfs volume of another encrypted folder mounted
        at P, which the type field alone took for it (#801): an unlock would have said the profile was open and the
        engine written there. Nor is the volume's row when a path lookup of P reaches another mount (one over a
        folder above P), nor a bind mount of the volume at P (#992). `handle`: a handle the caller holds on P, whose
        mount is the one compared; without, one is taken for the look."""
        look = self._look_at_mountpoint(handle=handle)
        kinds = [row.kind for row in look.rows]
        if not kinds or any(kind != b"fuse.gocryptfs" for kind in kinds):
            return "another file system is mounted at the profile's folder"
        return self._own_refusal(look.rows, look.reached)

    def gocryptfs_mounted(self, *, strict: bool = False) -> bool:
        """Whether a gocryptfs volume is mounted at the profile's directory, visible there or covered by another file
        system mounted over it, by the mount table's type field alone: its source is not looked at, nothing in P.vault
        is read. A profile whose P.vault is gone (renamed or deleted while the profile is open) still has its
        decrypted volume mounted there, and a lock runs as for any protected profile (#970 review). `strict`, for a
        lock: a mount table that cannot be read raises its OSError instead of reading as no volume; the directory is
        resolved as in mounted() (#1050 review), a link loop there raising UnresolvedFolder (#1109)."""
        rows = self._mounts_at_mountpoint(strict_table=strict)
        return any(kind == b"fuse.gocryptfs" for _mount, _parent, kind, _source in rows)

    def volume_alone(self) -> bool:
        """Whether this profile's own volume alone is mounted at the profile's directory, by the rule an unlock goes by
        (_own_refusal(), #1494): the mount a handle on P reaches is the whole volume served from P.vault/cipher, with
        no other row of it under it; and one thing more, every row at P is that whole volume. A peer of the volume at P
        (a folder above P bind-mounted over itself on a shared mount tree, #992) is the volume. Not alone: another file
        system over, under or instead of it, a second volume or a bind of the volume over or under it, a volume of
        another encrypted folder alone, or under the profile's own (an unlock takes the own volume over it for the open
        profile, #1438),
        the volume hidden by a mount over a folder above P, and a handle on P that could not be taken or whose mount
        could not be read (the watcher then waits its grace period, _Engine; a hidden volume never gets there, as
        _Engine refuses it before it reads the engine's lock, #1496). With the volume's daemon gone, a handle
        on P is still taken: O_PATH opens nothing in the file system it reaches. The undo of an interrupted protection
        takes the protection's volume by the same rule (_alone_refusal, _protection_volume, #1512)."""
        look = self._look_at_mountpoint()
        return bool(look.rows) and self._alone_refusal(look.rows, look.reached) is None

    def _alone_refusal(self, at_target: list[_MountRow], reached: bytes | None) -> str | None:
        """Why the rows at P (at least one) and the mount a handle on P reached are not this profile's own whole volume
        alone there, in words that say what is at P; None when they are. The one rule of volume_alone() (#1494) and of
        the undo of an interrupted protection (_protection_volume, #1512): every row at P is the whole volume served
        from P.vault/cipher (_whole_own_volume), and the unlock's rule (_own_refusal) takes the row the handle reached.
        So a peer of the volume at P is the volume, whichever of the two the lookup reaches. What the table says of
        each row is said first, as it is known whatever the handle reached: another file system, a volume of another
        encrypted folder, a folder of the volume; then a handle whose mount could not be read; then the unlock's words
        (the volume mounted more than once, hidden by a mount over a folder above P)."""
        if any(row.kind != b"fuse.gocryptfs" for row in at_target):
            return "another file system is mounted at the profile's folder"
        if any(not self._own_source(row.source) for row in at_target):
            return "a volume of another encrypted folder is mounted at the profile's folder"
        if any(row.root != b"/" for row in at_target):
            return "a folder of the profile's volume, not the whole volume, is mounted at the profile's folder"
        if reached is None:
            return "the profile's volume is mounted at its folder, and the mount that folder reaches cannot be read"
        return self._own_refusal(at_target, reached)

    def mount_kinds(self, *, strict: bool = False) -> tuple[bool, bool]:
        """From one read of the mount table: (whether a gocryptfs volume is mounted at the profile's directory, as
        gocryptfs_mounted(); whether something other than the profile's own volume is, such as SSHFS, a bind mount or a
        tmpfs, alone or over or under a volume there). One read, so the two never describe mounts that were not there
        together (#1011 review). Another file system is never read as the profile's open volume: `status` does not say
        unlocked for it alone, `nulavio run` starts no engine on it, and an unlock does not say the profile is open
        (#984). Neither is gocryptfs alone at P whose visible volume is not served from this profile's own
        P.vault/cipher, by the rule an unlock goes by (own_volume_refusal(), _serves_own(), #801): it reads as
        (False, True), so `status` says locked with `other_mount`, and `nulavio run` and the AI Bridge start no engine
        on it (#1438). The profile's own whole volume at P whose visible mount, though served from P.vault/cipher, is
        not cleanly that volume reads as (True, True), covered: it is still decrypted, so `status` says unlocked with
        `other_mount`, and `nulavio run`, the AI Bridge and hold_for_engine() refuse it as another file system there,
        as own_volume_refusal() does for an unlock (#992). That is the volume bind-mounted over itself, a bind mount
        of one of its folders over it, the volume hidden by a file system mounted over a folder above P, a handle on P
        that reached a row there covered since, and a handle on P whose mount could not be read (_own_volume_covered).
        With another file system at P too, the type field decides, as before. `strict`, for
        `nulavio run`'s looks before it starts the engine: a mount table that cannot be read raises its OSError
        instead of reading as an empty one (paths.mountinfo_lines), and a directory that cannot be resolved (EACCES,
        ENOENT, a link loop) raises too, instead of being looked up as the path given (#1050)."""
        look = self._look_at_mountpoint(strict_table=strict, strict_path=strict)
        kinds = [row.kind for row in look.rows]
        gocryptfs, other = b"fuse.gocryptfs" in kinds, any(kind != b"fuse.gocryptfs" for kind in kinds)
        if gocryptfs and not other and not self._serves_own(look.rows, look.reached):
            # Never the open profile (#1438, #992). The profile's own volume covered by a bind mount of it, or hidden
            # by a mount over a folder above P, is still decrypted: covered (#992 review). Another encrypted folder's
            # volume visible at P, or a bind mount of one of the volume's folders alone there, is not the volume.
            return self._own_volume_covered(look.rows, look.reached), True
        return gocryptfs, other

    def _own_volume_covered(self, at_target: list[_MountRow], reached: bytes | None) -> bool:
        """Whether the profile's own whole volume has a row at P while the mount visible there (the one a handle on P
        reaches, else the table's) is served from P.vault/cipher too, or P's branch is hidden by a mount above P and
        the table's visible row is: the volume is still decrypted at P (mount_kinds(), #992)."""
        top = _reached_row(at_target, reached)
        shown = top if top is not None else _visible_row(at_target)
        if shown is None or shown.kind != b"fuse.gocryptfs" or not self._own_source(shown.source):
            return False
        return any(self._whole_own_volume(row) for row in at_target)

    def _mounts_at_mountpoint(
        self, *, strict_table: bool = False, strict_path: bool = False
    ) -> list[tuple[bytes, bytes, bytes, bytes]]:
        """The mount table's rows at the profile's directory: (mount id, parent id, type, source), in its order. The
        source is the table's field as it is, neither unescaped nor decoded. Its one reader, gocryptfs_mounted(), reads
        the type alone (#996 review, round 3); the looks that compare the source with _own_source() (an unlock, the
        open profile, the undo of a protection, #801, #1512) read P through _look_at_mountpoint(), with the mount a
        handle on P reaches. `strict_table`: a mount table that cannot be read raises; `strict_path`: so does a
        directory that cannot be resolved, as mount_kinds() asks of _look_at_mountpoint(). A link loop at the directory
        raises UnresolvedFolder either way (resolved_folder, #1109)."""
        target = str(resolved_folder(self.mountpoint, strict=strict_path))
        at_target = []
        for line in mountinfo_lines(strict=strict_table):
            before, _, after = line.partition(b" - ")
            head, fields = before.split(b" "), after.split(b" ")
            if len(head) > 4 and len(fields) > 1 and unescape_mount_field(head[4]) == target:
                at_target.append((head[0], head[1], fields[0], fields[1]))
        return at_target

    def _look_at_mountpoint(
        self, *, strict_table: bool = False, strict_path: bool = False, handle: int | None = None
    ) -> MountLook:
        """The rows at P as _mounts_at_mountpoint() reads them, with their mount root, and the mount that a handle on P
        reaches (reached_mount_id, #992): `handle` when the caller holds one, else an O_PATH handle taken for this
        look, which opens nothing in the file system it reaches. The handle comes before the table: a mount made at P
        or over a folder above it after the handle was taken is in the table and is not what the handle reaches, so
        it is never read as reached. A handle that cannot be taken reaches nothing (None)."""
        target = resolved_folder(self.mountpoint, strict=strict_path)
        if handle is not None:
            reached = reached_mount_id(handle)
        else:
            reached = None
            with contextlib.suppress(OSError):
                held = os.open(target, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    reached = reached_mount_id(held)
                finally:
                    os.close(held)
        rows, kind, options = [], None, b""
        for line in mountinfo_lines(strict=strict_table):
            before, _, after = line.partition(b" - ")
            head, fields = before.split(b" "), after.split(b" ")
            if len(head) > 4 and len(fields) > 1:
                said = fields[2] if len(fields) > 2 else b""
                if unescape_mount_field(head[4]) == str(target):
                    rows.append(_MountRow(head[0], head[1], head[3], fields[0], fields[1], head[2], said))
                if head[0] == reached:
                    kind, options = fields[0], said
        return MountLook(rows, reached, kind, options)

    def load_vault(self) -> Vault:
        self.check_root()
        return Vault.load(self.vault_path)

    def key_file_gone(self) -> bool:
        """Whether neither vault.json nor its .bak is there, looked for without reading them and only once P.vault
        itself is checked (#964 review, rounds 1 to 3). A refused P.vault, or a key file there in any form, is False:
        the profile may be protected and open with it. So is a look-up that fails for any other reason than "not
        there" (EIO, say)."""
        try:
            self.check_root()
        except StorageError:
            return False
        for saved in (self.vault_path, self.vault_path.with_suffix(".json.bak")):
            try:
                os.lstat(saved)
            except FileNotFoundError:
                continue
            except OSError:
                return False
            return False
        return True

    def keyring_entries(self) -> list[dict[str, str]]:
        """The computer-login entries that this P.vault's key files name (vault.json and its .bak, both read), for
        the deferred undo of an interrupted protection to take back once it has removed them (#974). Only what
        add_os_keyring() writes counts: an os-keyring envelope whose attributes are exactly a Nulavio item's for the
        profile that key file names, so no attributes a damaged or foreign file holds can name another program's
        item. A key file that cannot be read gives none: what it names is not known, and its entries stay. The MAC is
        not checked (no key is at hand); the caller checks that no other saved key file names an entry before it
        takes it back (profiles._used_elsewhere). Called once check_root() has passed."""
        found: list[dict[str, str]] = []
        for saved in (self.vault_path, self.vault_path.with_suffix(".json.bak")):
            try:
                named = keyring_attributes_in(saved)
            except ValueError:
                continue
            found += [attributes for attributes in named if attributes not in found]
        return found

    def check_root(self) -> None:
        """P.vault itself, before anything in it is read, locked, mounted or written (#841, I9): a folder of this
        user's, not a link, and at most 0700. A broader mode (a backup put back by hand) is made 0700 first, through
        the handle on the folder that was checked. The one check for every caller: the key file is read
        (load_vault), the state lock taken (_state_lock: mount, a change to the unlock methods, a new key) and the
        phone request's record looked for (phone_session.request_record: kept outside P.vault, named after its
        resolved path, #844) only after it. Missing, there is nothing to check: what was to be opened in it is not
        found. Otherwise UnsafeVaultPath ("storage-failed").

        What it does not do: hold the folder for the caller, who goes on by its path. Only a process of the user's
        could put a link there in between, and that is out of the threat model (TB6).

        A path handle (O_PATH), its mode changed through /proc as _lock_bare_mountpoint does: it needs no read
        permission on the folder, which a look-up of the key file by name does not need either (#952 review)."""
        try:
            fd = os.open(self.root, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return
        except OSError as exc:  # ENOTDIR: a link or not a folder; EACCES: not one this user can reach
            reason = errno.errorcode.get(exc.errno or 0, type(exc).__name__)
            raise UnsafeVaultPath("storage-failed", f"{self.root.name}: {reason}") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                raise UnsafeVaultPath("storage-failed", f"{self.root.name}: not a folder")
            if st.st_uid != os.getuid():
                raise UnsafeVaultPath("storage-failed", f"{self.root.name}: not owned by the current user")
            restored = False
            if stat.S_IMODE(st.st_mode) & ~paths.PRIVATE_DIR_MODE:
                os.chmod(f"/proc/self/fd/{fd}", paths.PRIVATE_DIR_MODE)
                restored = True
        except OSError as exc:
            raise UnsafeVaultPath("storage-failed", f"{self.root.name}: {type(exc).__name__}") from None
        finally:
            os.close(fd)
        if restored:
            log.event("vault.folder-mode-restored")

    def secure_if_locked(self) -> None:
        """Make the mount point read-only again when the volume is not mounted.

        unmount() does it after a clean lock; a crash, a reboot, a killed gocryptfs or its
        -idle timer leave it writable, and an engine started on it directly would write a
        new profile there in the clear (audit V6).
        """
        try:
            if self.exists() and self.mountpoint.is_dir() and not self.mounted():
                self._lock_bare_unless_busy()
        except (OSError, UnresolvedFolder):  # a repair: the caller's own look at P refuses a link loop there (#1071)
            pass
        self._clear_maintenance()

    def _lock_bare_unless_busy(self, wait: float = 0, handle: int | None = None) -> None:
        """_lock_bare_mountpoint() under the state lock, waiting `wait` seconds at most for it. mount() holds that
        lock while the folder is writable for fusermount (between its fchmod to 0700 and the mount): a launcher call
        on the locked profile then (`status`, the chooser, another unlock) or the end of a lock just before would make
        it 0500 again, and fusermount refuses to mount on it (#800). When the lock stays busy, nothing is changed:
        whoever holds it repairs the folder before letting it go (_state_lock, _lock_bare_if_locked), an unlock
        also right after it mounts. When no lock can be had on this file system, no unlock can mount either: the
        folder is locked without it.

        An unmount waits (unmount()): a holder that looked while the volume was still mounted, just before this
        unmount took it away, has nothing left to do but let the lock go, and its look found nothing to repair. A
        holder still there after the wait looks after this unmount, and finds the folder bare (#926 review, round
        2). `handle`: the folder to repair, as _lock_bare_mountpoint() takes it. With one, the lock's own repair on
        release (_lock_bare_if_locked), which opens P by its path, is left out: the folder was repaired through the
        handle, and what is at P by then may be another folder, or a file system mounted over a folder above P, that
        the caller never checked (#1496 review). A call that finds the lock busy meanwhile leaves its repair to this
        holder, which has repaired the checked folder through its handle already, as _lock_bare_mountpoint() decides
        (0500 with no engine on it, a broader mode narrowed to its owner's bits with one, left alone on another device or mount
        than P's parent or when a mount id cannot be read), and does not repair what is at P by its path."""
        if self._lock_owner == threading.get_ident():  # this call runs under the lock already (a lock after exit)
            self._lock_bare_mountpoint(handle)
            return
        try:
            with self._state_lock(wait=wait, repair=handle is None):
                self._lock_bare_mountpoint(handle)  # checks, through its handle, that nothing is mounted there now
        except StorageError as exc:
            if exc.code == "busy":
                return
            self._lock_bare_mountpoint(handle)

    def _lock_bare_if_locked(self) -> None:
        """Under the state lock, just before it is let go: the folder 0500 when the profile is protected and nothing
        is mounted there. A launcher call or the end of a lock that found the lock held left the folder alone; a
        holder that is not an unlock (a change to the unlock methods, a new key, an agent's engine start) would
        otherwise leave a folder made writable before (by a crash, or a version before U-T23's handle) writable
        after a lock, until the next launcher call (#926 review). A repair: when it cannot be made, nothing fails, also
        when P is met as a link loop (UnresolvedFolder), which replaced the storage-failed of the end of a supervised
        run's unmount with a traceback on Python 3.11 and 3.12 (#1071)."""
        # Never in place of the holder's own outcome (#926 review).
        with contextlib.suppress(OSError, ValueError, UnresolvedFolder):
            if self.exists() and self.mountpoint.is_dir() and not self.mounted():
                self._lock_bare_mountpoint()

    def _lock_bare_mountpoint(self, handle: int | None = None) -> None:
        """The profile's folder read-only (0500), through a handle on the folder itself and only when no volume is
        mounted on it. Its path reaches the root of a volume mounted there, and gocryptfs keeps that root's mode as
        the mode of P.vault/cipher: a chmod by path just after another request unlocked the profile would leave its
        encrypted folder read-only, and every later unlock a profile the engine cannot write to (#620). With a volume
        mounted, nothing is changed: mount() left the folder underneath it read-only. A path handle (O_PATH), changed
        through /proc: it needs no read permission on the folder, as a chmod by path did not (#783 review).

        Nor while an engine runs on the bare folder (_engine_in_bare): one started on the folder while it was writable
        (a protection stopped between making it writable for fusermount and the mount) would no longer create or
        replace a file in its profile, and the session breaks; the folder is made read-only once that engine is gone,
        at the next launcher call (#1054).

        The handle's mount is compared with its parent's, by device and by mount id (#991, point 3): a bind mount at P
        from the same disk has the parent's device, and its source folder was made 0500 (one left at P once a volume
        over it was unmounted, or one detached between the handle and the look). A mount id that cannot be read leaves
        the folder as it is, logged as `vault.bare-folder-unchecked`.

        `handle`: a handle on P that the caller holds and has checked (a lock of a bare folder, #1496), used in place
        of a new one opened by P's path, so the folder repaired is the one whose engine's lock was read; the checks
        above still run on it. The caller closes it."""
        bare = handle if handle is not None else os.open(self.mountpoint, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if os.fstat(bare).st_dev == os.stat(self.mountpoint.parent).st_dev and self._on_parent_mount(bare):
                if _engine_in_bare(bare):
                    # Its owner keeps what it had, nobody else anything, nor a setuid, setgid or sticky bit (I9), as
                    # the 0500 took away (#1076 review, rounds 1 and 2). The mode as it is after that look: one changed
                    # meanwhile (0755, say) is not left as it is, nor replaced by an older one (round 3).
                    mode = stat.S_IMODE(os.fstat(bare).st_mode)
                    if mode & ~0o700:
                        os.chmod(f"/proc/self/fd/{bare}", mode & 0o700)
                    log.event("vault.bare-folder-in-use")
                    return
                os.chmod(f"/proc/self/fd/{bare}", LOCKED_MODE)  # the handle's folder, also if a volume is mounted on it now
        finally:
            if handle is None:  # only the handle opened here: the caller's stays open, with no copy taken of it
                os.close(bare)

    def _on_parent_mount(self, bare: int) -> bool:
        """Whether the handle on P is on the same mount as P's parent, by mount id (#991, point 3), not the root of
        another mount there. One that cannot be read is not, nor are two (#1502): logged, and the folder is left as it
        is."""
        try:
            parent = os.open(self.mountpoint.parent, os.O_PATH | os.O_DIRECTORY)
            try:
                here, there = _mount_id(bare), _mount_id(parent)
            finally:
                os.close(parent)
        except OSError as exc:
            log.event("vault.bare-folder-unchecked", code=type(exc).__name__)
            return False
        if here is None or there is None:
            log.event("vault.bare-folder-unchecked", code="mount-id-unreadable")
            return False
        return here == there

    def _restore_cipher_mode(self) -> None:
        """P.vault/cipher back to 0700 when it is not. gocryptfs gives the volume's root the mode of that folder, and
        two overlapping unlocks in earlier versions left it at 0500: a profile whose top folder takes no file, not
        even the engine's lock (#620). Under the state lock, with nothing mounted; through a handle, never a link. A
        repair, not a check: when it cannot be made, the unlock goes on as before and the log says so."""
        try:
            root = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)  # P.vault itself, not a link
            try:
                cipher = os.open("cipher", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
            finally:
                os.close(root)
            try:
                if os.fstat(cipher).st_mode & 0o7777 != 0o700:
                    os.fchmod(cipher, 0o700)
                    log.event("vault.cipher-mode-restored")
            finally:
                os.close(cipher)
        except OSError as exc:
            log.event("vault.cipher-mode-not-restored", code=type(exc).__name__)

    def _clear_maintenance(self) -> None:
        """Unmount and remove what a change to the unlock methods left behind when its process was
        killed: the volume mounted at P.vault/maintenance-*, readable by the user while the profile
        counts as locked. Only when no change is running (the state lock is free)."""
        try:
            leftovers = list(self.root.glob("maintenance-*"))
        except OSError:
            return
        if not leftovers:
            return
        try:
            with self._state_lock(wait=0):
                for path in leftovers:
                    with contextlib.suppress(OSError, StorageError, subprocess.SubprocessError):
                        self._unmount_path(path, wait=2.0)
                        path.rmdir()
        except StorageError:
            pass  # a change is running: its own

    # -- lifecycle ----------------------------------------------------------------

    def _gocryptfs(self, args: list[str], password: str, timeout: float = TIMEOUT) -> None:
        # Not pipes for the output: the mounting daemon inherits them and would keep them open.
        with tempfile.TemporaryFile() as err:
            try:
                result = subprocess.run(["gocryptfs", *args], input=(password + "\n").encode(), stdout=subprocess.DEVNULL,
                                        stderr=err, timeout=timeout, check=False)  # fmt: skip
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise StorageError("storage-unavailable", type(exc).__name__) from None
            if result.returncode != 0:
                err.seek(0)
                message = err.read().decode(errors="replace").strip().splitlines()
                # gocryptfs exit codes: 12 = wrong password; 10, 19 = mount problems.
                raise StorageError("wrong-key" if result.returncode == 12 else "storage-failed", (message or [""])[-1][:200])

    def init(self, vault: Vault) -> None:
        """Create the encrypted volume for a vault (new, empty profile)."""
        self.check_root()
        if self.cipher.exists() or (self.mountpoint.exists() and any(self.mountpoint.iterdir())):
            raise StorageError("exists", printable(str(self.mountpoint)))
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.cipher.mkdir(mode=0o700)
        self.mountpoint.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self.mountpoint, LOCKED_MODE)
        # The password is 256 bits of key material, so gocryptfs's own scrypt can be cheap.
        self._gocryptfs(["-init", "-q", "-xchacha", "-scryptn", "10", str(self.cipher)], storage_password(vault))
        self.new_volume = True

    def mount(self, vault: Vault, idle_minutes: int | None = None, cancelled=None) -> bool:
        """`cancelled`: asked while the state lock is waited for, and again once it is had, before anything else.
        When it answers true (the person cancelled the phone session while this waited, for the auto-lock watcher
        closing the profile or another unlock), this raises "cancelled" and opens nothing (#783 review, round 3),
        at once rather than when the lock is let go (#832).

        Returns True when this call mounted the volume, and False when it found the volume open (another unlock
        mounted it, before this call or while it waited at the state lock). Only the unlock that mounted the volume
        locks it again when its own auto-lock watcher cannot start: the one that found it open leaves it to the
        watcher of the unlock that opened it (#793, #802)."""
        if not self.vault_path.exists():
            raise StorageError("not-encrypted")
        # The state lock before the volume is mounted: if it cannot be had, nothing is opened.
        with self._state_lock(cancelled=cancelled):
            if cancelled is not None and cancelled():
                raise StorageError("cancelled", "the request was cancelled while it waited")
            # Checked only under the lock, and only then for files in the folder: another unlock of this profile (a
            # second tab, the chooser, the phone, the command line) may have mounted it while this one waited. The
            # profile is then open, which is what this request asked for; going on would fail on the mounted folder,
            # or take the volume's own files for plaintext in a locked profile (#620). Never before the lock: the
            # other unlock holds it until its volume's generation is checked, and takes away a volume it refuses
            # (U-T21). Not with a key file that changed since this request read it, as when nothing is mounted
            # (#783 review).
            if self.mounted():
                self._already_open(vault)
                log.event("vault.already-unlocked")
                return False
            if any(self.mountpoint.iterdir()):
                raise StorageError("mountpoint-not-empty", "plaintext files appeared in a locked profile")
            # A new key that was interrupted is finished or undone first (ADR 0015): never the old volume
            # opened while the new one waits to take its place. If it was finished, the key file changed.
            self._settle_new_key()
            if not self.exists():  # after the above: while a new volume takes the old one's place, neither is at `cipher`
                raise StorageError("not-encrypted")
            self._refuse_changed(vault)
            self._restore_cipher_mode()
            # The mount point's mode is changed through a handle on the bare directory, taken before
            # anything is mounted there: never through the path, which would reach the root of a volume
            # mounted on it. fusermount needs it writable while it mounts; right after, it is read-only
            # again underneath the open volume, so a volume that goes away without a lock (a crash, a
            # reboot, a killed gocryptfs, its -idle timer) leaves an empty folder no engine can write to,
            # not a writable one (U-T23).
            try:
                bare = os.open(self.mountpoint, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except OSError as exc:
                raise StorageError("storage-failed", type(exc).__name__) from None
            try:
                if os.fstat(bare).st_dev != os.stat(self.mountpoint.parent).st_dev:
                    raise StorageError("storage-failed", "something is already mounted at the profile's folder")
                os.fchmod(bare, 0o700)
                args = ["-q", "-nosyslog"]
                if idle_minutes:
                    args += ["-idle", f"{int(idle_minutes)}m"]
                try:
                    self._gocryptfs([*args, str(self.cipher), str(self.mountpoint)], storage_password(vault))
                finally:
                    os.fchmod(bare, LOCKED_MODE)
            finally:
                os.close(bare)
            # Right after the mount, a handle on what a lookup of P reaches: the volume this unlock mounted, which the
            # clean-up below unmounts and nothing else (#991). Held until then, so its mount id stays its own.
            anchor = self._anchor()
            try:
                self._check_state(vault, new_volume=self.new_volume)
                self.new_volume = False
            except BaseException as exc:
                # Whatever went wrong with the check (a rollback, a damaged record, an I/O error):
                # a volume whose generation was not checked does not stay open, also when a file
                # in it is held open (it is then detached), and the reason given is the check's.
                # Only while the mount at P is still the one the handle reached (_unmount_checked); a refusal leaves
                # it mounted, and the error says so (_clean_up, #1570).
                held, anchor = anchor, None
                refused = self._clean_up(held, lazy_after=True)
                if isinstance(exc, RECORD_ERRORS):
                    raise _left_open(StorageError("storage-failed", type(exc).__name__), refused) from None
                _left_open(exc, refused)
                raise
            finally:
                if anchor is not None:
                    os.close(anchor)
            self._settle_recovery_code(vault)
            return True

    def _already_open(self, vault: Vault) -> None:
        """Under the state lock, with something mounted at P: go on only when it is this profile's own gocryptfs volume
        alone, served from its own P.vault/cipher (own_volume_refusal: another encrypted folder's volume there is
        refused as another file system is, #801), and only after the same generation check a fresh unlock makes
        (#984). Another file system there (SSHFS, alone or over or under a volume) is refused and left alone: it is
        not the profile's volume, and its files are not read as the volume's record. A volume whose check fails is
        refused too, and unmounted as a fresh unlock unmounts one (only while the mount at P is still the one the
        check's handle reached, _unmount_checked, #991), but never detached: an engine that has files open
        in it keeps them, and the volume stays mounted then (an unlock in an earlier version may have left a refused
        volume mounted under a cover, U-T21). `new_volume` is never assumed here: a volume mounted by another request
        had its record written by that request.

        The handle on P is taken before the mount table is read (#1011 review): a file system mounted over the
        volume before the handle is seen and refused, and one mounted after it is not what the handle reaches, so
        the check reads and writes the record in the volume or not at all. A volume whose folder cannot be opened
        is not checked, so it is refused, and unmounted when the profile's own volume alone is at P (#1011 review,
        round 2; its source too since #801), looked at through an O_PATH handle on P that the clean-up compares
        (#991); otherwise nothing is unmounted and the refusal is logged (`vault.unlock-cleanup-refused`, "no-handle"
        when that handle cannot be taken, "not-own-volume" when it reaches anything else). After any refused clean-up the
        error is marked `left_open`: its words say the profile was left unlocked (_clean_up, #1570). The table
        is read once before the handle too: another file system already at P is refused without opening it, so a FUSE
        mount whose directory open never answers does not hold the state lock (round 3). Another encrypted folder's
        volume is refused and left mounted like another file system: it is not the profile's to unmount (#801)."""
        refusal = self.own_volume_refusal()
        if refusal:
            raise StorageError("storage-failed", refusal)
        try:
            volume = os.open(self.mountpoint, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError as exc:
            anchor = self._anchor()  # O_PATH: it opens nothing in the file system it reaches
            try:
                refusal = None if anchor is None else self.own_volume_refusal(anchor)
            except BaseException:
                os.close(anchor)
                raise
            if anchor is None:
                log.event("vault.unlock-cleanup-refused", code="no-handle")
                refused = True
            elif refusal is None:
                refused = self._clean_up(anchor)
            else:
                os.close(anchor)
                log.event("vault.unlock-cleanup-refused", code="not-own-volume")
                refused = True
            raise _left_open(StorageError("storage-failed", type(exc).__name__), refused) from None
        try:
            refusal = self.own_volume_refusal(volume)  # the mount this handle reached, not only the table (#992)
            if refusal:
                raise StorageError("storage-failed", refusal)
            self._refuse_changed(vault)
        except BaseException:
            os.close(volume)
            raise
        try:
            self._check_state(vault, volume)
        except BaseException as exc:
            # The handle the check used is the volume's: the clean-up unmounts the mount at P only while it is that one,
            # and closes the handle before fusermount runs, as a handle held on the volume would keep it busy (#991).
            held, volume = volume, None
            refused = self._clean_up(held)
            if isinstance(exc, RECORD_ERRORS):
                raise _left_open(StorageError("storage-failed", type(exc).__name__), refused) from None
            _left_open(exc, refused)
            raise
        finally:
            if volume is not None:
                os.close(volume)

    def _anchor(self) -> int | None:
        """An O_PATH handle on the folder P resolves to, where fusermount's own lookup of P lands: the mount it reaches
        now (#991). It opens nothing in the file system it reaches, so a volume whose daemon is gone gives one too.
        None when it cannot be taken."""
        try:
            return os.open(resolved_folder(self.mountpoint), os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except (OSError, StorageError):
            return None

    def _clean_up(self, anchor: int | None, *, lazy_after: bool = False) -> bool:
        """_unmount_checked() for an unlock whose generation check failed, whose own failure is never the unlock's error
        (that stays the check's): True when it refused to unmount (CleanupRefused), which leaves the volume mounted and
        decrypted, and the unlock's error says so (`left_open`, #1570). False when it unmounted the volume, and when it
        failed otherwise (fusermount busy past its wait, an error of its own): the error's words stay the check's."""
        try:
            self._unmount_checked(anchor, lazy_after=lazy_after)
        except CleanupRefused:
            return True
        except (StorageError, subprocess.SubprocessError, OSError):
            pass
        return False

    def _unmount_checked(self, anchor: int | None, *, lazy_after: bool = False) -> None:
        """The clean-up of an unlock whose generation check failed (mount(), _already_open()): unmount the volume
        (unmount(), 2 seconds for files held open, then a detach with `lazy_after`), and only it (#991, the
        maintainer's decision of 2026-12-17). `anchor`: a handle on P that reached the volume, taken right after the
        unlock mounted it or the one its check used; this closes it.

        fusermount takes only a path and unmounts the mount a lookup of P reaches, so a file system mounted over P
        meanwhile, or at a P made again after a folder above it was renamed aside (no privilege needed), would go in the
        volume's place; a cover over a folder above P would not (fusermount unmounts P's last name inside P's parent),
        and is refused like the rest. Right before every fusermount (each attempt and the
        detach) a new handle on P is taken and its mount id compared with the anchor's (_mount_id), and the mount it
        reaches must be the profile's own volume alone at P (own_volume_refusal()). The first comparison is made while
        the anchor is held, so its id is still that mount's; the anchor is then closed, as a handle held on the volume
        keeps it busy, and later attempts compare with the id it had. Anything else is refused: nothing is unmounted,
        the volume stays mounted, `vault.unlock-cleanup-refused` is logged with a code ("other-mount", "not-own-volume",
        "mount-id-unreadable" when an id cannot be read, as two unreadable ids are not one mount, or "no-handle" when
        P cannot be opened; _already_open() logs "no-handle" and "not-own-volume" itself when it has no handle to give
        this, or one that reaches something else), and this raises CleanupRefused ("storage-failed"), which the unlock
        leaves under the check's own error, marked `left_open` so that its words say the profile was left unlocked (_clean_up,
        #1570).
        With nothing at P (a folder above it renamed aside, or a mount table that cannot be read at unmount()'s first look, which
        reads as nothing there; after a first attempt, at a later look), unmount() runs no fusermount, and after a first attempt
        none more while no gocryptfs volume is at P; nothing is refused or logged then. Between that comparison and fusermount's
        own lookup of P is a window no path-only tool closes (R98)."""
        held = [anchor] if anchor is not None else []
        try:
            expected = _mount_id(anchor) if anchor is not None else None

            def confirm() -> None:
                try:
                    refusal = self._cleanup_refusal(expected, anchored=anchor is not None)
                finally:
                    while held:  # before fusermount: a handle held on the volume would keep it busy
                        os.close(held.pop())
                if refusal is not None:
                    code, said = refusal
                    log.event("vault.unlock-cleanup-refused", code=code)
                    raise CleanupRefused(said)

            self.unmount(wait=2.0, lazy_after=lazy_after, confirm=confirm)
        finally:
            while held:
                os.close(held.pop())

    def _cleanup_refusal(self, expected: bytes | None, *, anchored: bool) -> tuple[str, str] | None:
        """Why the mount a handle on P reaches now is not the volume whose id is `expected` (_unmount_checked), as a
        code for the log and words; None when it is."""
        if not anchored:
            return "no-handle", "the profile's folder could not be opened right after it was mounted: nothing was unmounted"
        if expected is None:
            return "mount-id-unreadable", "the mount of the profile's volume cannot be read: nothing was unmounted"
        handle = self._anchor()
        if handle is None:
            return "no-handle", "the profile's folder cannot be opened: nothing was unmounted"
        try:
            reached = _mount_id(handle)
            refusal = None if reached != expected else self.own_volume_refusal(handle)
        finally:
            os.close(handle)
        if reached is None:
            return "mount-id-unreadable", "the mount at the profile's folder cannot be read: nothing was unmounted"
        if reached != expected:
            return (
                "other-mount",
                "a lookup of the profile's folder reaches another file system than its volume: nothing was unmounted",
            )
        return ("not-own-volume", refusal) if refusal else None

    def _settle_new_key(self) -> str | None:
        """Under the state lock: finish ("finished") or undo ("undone") what an interrupted new key left
        (ADR 0015); None when there was nothing, or when what an undone one left could not be removed yet
        (the profile itself is untouched by it, and it is tried again next time). A switch that was begun
        and cannot be finished now raises: until it is, the volume and the key file may not match."""
        # Begun: the copy is marked whole and the new volume or key file is not in place yet. With both in
        # place only clean-up is left (the old volume's directory, rekey/ itself): the pair matches.
        staging = self.root / REKEY

        def begun() -> bool:
            return (staging / REKEY_COMPLETE).exists() and any(
                (staging / name).exists() for name in ("cipher", "vault.json", "vault.json.bak")
            )

        try:
            return _rekey_settle(self)
        except StorageError as exc:
            if begun():
                raise
            log.event("vault.rekey-leftover", code=exc.code)
        except (OSError, subprocess.SubprocessError) as exc:
            if begun():
                raise StorageError("rekey-unfinished", type(exc).__name__) from None
            log.event("vault.rekey-leftover", code=type(exc).__name__)
        return None

    def _settle_recovery_code(self, vault: Vault) -> None:
        """A recovery code replacement nobody confirmed (#187), settled now that the profile opened:
        kept if this unlock used the new code, undone otherwise. Under the state lock, recorded like
        any change. Not settled is no reason to stay locked: both codes still open the profile."""
        if vault.pending_recovery_code() is None:
            return

        # A handle on the volume from before the save to the record, as in recording(): the record goes into
        # this volume or nowhere, also if the volume goes away in between (#187 review).
        # Whatever stops it is said (`vault.settled`, `vault.settle_warning`), never only logged: until it is
        # settled, the code it was to replace still opens the profile (#187 review).
        def unsettled(code: str) -> None:
            vault.settled = "unsettled"
            log.event("vault.recovery-code-not-settled", code=code)

        try:
            volume = os.open(self.mountpoint, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as exc:
            unsettled(type(exc).__name__)
            return
        try:
            if os.fstat(volume).st_dev == os.stat(self.mountpoint.parent).st_dev:
                unsettled("not-mounted")
                return
            before = json.loads(json.dumps(vault.meta))
            outcome = vault.settle_recovery_code()
            if outcome is None:
                return
            try:
                vault.save()
            except (VaultError, OSError) as exc:
                # A save can fail after the key file was already replaced (syncing its directory): what is said is
                # what is on disk, read again, not what was meant (#187 review, round 3). Read up to the key file's limit,
                # as load() reads it: one larger was put there by hand and is not known (#841).
                try:
                    disk = json.loads(read_key_file(vault.path))
                except (OSError, ValueError):
                    # Neither the save nor the file says what happened: not known, and said so (round 3).
                    vault.meta = before
                    vault.settled = "unknown"
                    log.event("vault.recovery-code-not-settled", code="unknown")
                    return
                if disk.get("pending_recovery") or disk.get("generation") == before.get("generation"):
                    vault.meta = before  # still waiting: both codes still open it; tried again at the next unlock
                    unsettled(getattr(exc, "code", type(exc).__name__))
                    return
                vault.meta = disk  # it was saved: settled, and said so; its record is tried below
                log.event("vault.recovery-code-saved-with-error", code=getattr(exc, "code", type(exc).__name__))
            vault.settled = outcome
            log.event("vault.recovery-code-settled", outcome=outcome)
            try:
                self._check_state(vault, volume)  # saved: a record left behind is written at the next unlock
            except (VaultError, *RECORD_ERRORS) as exc:
                vault.settle_warning = "not-recorded"
                log.event("vault.change-not-recorded", code=getattr(exc, "code", type(exc).__name__))
        finally:
            os.close(volume)

    @contextlib.contextmanager
    def _state_lock(self, wait: float = 120.0, cancelled=None, repair: bool = True):
        """One process at a time checks and writes the generation, or changes the unlock methods:
        two that each started from the same key file would otherwise both save "the next"
        generation, and the second would bring back what the first removed.

        `cancelled` (mount's): asked while the lock is held by another; when it answers true, StorageError
        ("cancelled") and the lock is not taken (#832). Only a hint: the caller asks it again under the lock.

        `repair`: the bare folder's repair by P's path just before the lock goes (_lock_bare_if_locked); false for a
        holder that repaired the folder through a handle it checked (_lock_bare_unless_busy, #1496 review).

        P.vault is checked first (check_root), and the lock file must be a regular file of this user's with no
        other name: one put back with a broader mode is made 0600, as the phone request's lock is (#841, I9)."""
        self.check_root()
        lock = self.root / "state.lock"
        # An existing one is checked and made 0600 through a path handle first, before it is opened for writing:
        # one put back read-only (0444) is repaired like one put back 0644, not refused (#952 review).
        self._private_lock_file(lock, must_exist=False)
        try:
            fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except OSError as exc:  # something else sits where the lock file goes: nothing is opened on that
            raise StorageError("storage-failed", f"state lock: {type(exc).__name__}") from None
        try:
            self._private_lock_file(fd)  # the file opened: also one made or put there since the look above
            deadline = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if cancelled is not None and cancelled():
                        raise StorageError("cancelled", "the request was cancelled while it waited") from None
                    if time.monotonic() >= deadline:
                        raise StorageError("busy", "another change to this profile is in progress") from None
                    time.sleep(0.2)
                except OSError as exc:  # a file system that does not lock
                    raise StorageError("storage-failed", f"state lock: {type(exc).__name__}") from None
            owner, self._lock_owner = self._lock_owner, threading.get_ident()
            try:
                yield
            finally:
                self._lock_owner = owner
                if repair:
                    self._lock_bare_if_locked()  # before the lock goes: a call that found it held left the folder to this
        finally:
            os.close(fd)  # releases the lock, also when the process dies

    @staticmethod
    def _private_lock_file(lock: Path | int, *, must_exist: bool = True) -> None:
        """The state lock (a path, or an open handle on it) is a regular file of this user's with no other name, and
        0600: not a FIFO, not someone else's file, and not a hard link, since its mode is changed here and that
        would change the other file's as well. A broader mode is made 0600. Otherwise UnsafeVaultPath, and any
        error of the look or the repair a StorageError ("storage-failed"): what the callers that go on without the
        lock expect (#952 review)."""
        try:
            fd = lock if isinstance(lock, int) else os.open(lock, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            if must_exist:
                raise StorageError("storage-failed", "state lock: FileNotFoundError") from None
            return
        except OSError as exc:
            raise StorageError("storage-failed", f"state lock: {type(exc).__name__}") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
                raise UnsafeVaultPath("storage-failed", "state lock: not a private regular file")
            if stat.S_IMODE(st.st_mode) & ~paths.PRIVATE_FILE_MODE:
                os.chmod(f"/proc/self/fd/{fd}", paths.PRIVATE_FILE_MODE)
        except OSError as exc:
            raise StorageError("storage-failed", f"state lock: {type(exc).__name__}") from None
        finally:
            if not isinstance(lock, int):
                os.close(fd)

    def _check_state(self, vault: Vault, volume_fd: int | None = None, *, new_volume: bool = False) -> None:
        """Compare the generation recorded inside the volume with the vault's, then record the
        vault's. `volume_fd`: an open handle on the volume's root; everything is done relative to
        it, so the record goes into that volume or nowhere, whatever happened to its mount point."""
        if volume_fd is None:
            volume_fd = os.open(self.mountpoint, os.O_RDONLY | os.O_DIRECTORY)
            try:
                return self._check_state(vault, volume_fd, new_volume=new_volume)
            finally:
                os.close(volume_fd)
        generation = int(vault.meta.get("generation", 0))
        flags = os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        try:
            state_dir = os.open(STATE_DIR, os.O_RDONLY | os.O_DIRECTORY | flags, dir_fd=volume_fd)
        except FileNotFoundError:
            # No directory, so no record. Refuse before anything is written: a mount that is about to
            # be refused leaves the volume as it found it (#412).
            self._refuse_missing(vault, new_volume=new_volume)
            with contextlib.suppress(FileExistsError):
                os.mkdir(STATE_DIR, 0o700, dir_fd=volume_fd)
            state_dir = os.open(STATE_DIR, os.O_RDONLY | os.O_DIRECTORY | flags, dir_fd=volume_fd)
        try:
            record = {"profile_id": vault.profile_id, "generation": generation}
            if self._refuse_older(vault, state_dir, new_volume=new_volume) == record:
                # In step already: nothing to write, so a full disk does not refuse it (#1011 review, round 2). The
                # folder is still synced: a change whose rename landed and whose sync failed ("not-recorded") is made
                # durable by the next unlock, as the message for it says (round 3).
                os.fsync(state_dir)
                return
            # Its own name: the profile's mount and a maintenance mount are two views of one directory. Something that
            # is not a regular file at that name is refused at once, never waited on with the state lock held (#1014):
            # a FIFO with no reader fails to open (ENXIO), one with a reader is refused once open.
            tmp = f"state.{os.getpid()}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NONBLOCK | flags, 0o600, dir_fd=state_dir)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise StorageError("storage-failed", "the record's temporary file is not a regular file")
                os.write(fd, json.dumps(record).encode())
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, "state.json", src_dir_fd=state_dir, dst_dir_fd=state_dir)
            os.fsync(state_dir)
        finally:
            os.close(state_dir)

    @staticmethod
    def _refuse_missing(vault: Vault, *, new_volume: bool = False) -> None:
        """The volume has no record: refuse a vault that says it had one.

        Every volume has its record from its first mount, and every key file saved since this check
        exists says `recorded` (core.py), so a missing record is refused (threat model U-T21). Only
        the first mount of a volume this very object made (`new_volume`) has none yet: the volume's own
        content cannot say so, since gocryptfs leaves out of a listing the names it cannot decrypt, which
        anyone who can write the encrypted files can arrange. A key file saved before has no `recorded`
        and is still let in."""
        if vault.meta.get("recorded") is True and not new_volume:
            raise StorageError("record-missing", "the profile's record of its key file is missing")

    @staticmethod
    def _refuse_older(vault: Vault, state_dir: int, *, new_volume: bool = False) -> object:
        """Read the record in the volume (`state_dir`: an open handle on its directory) and refuse a
        vault that is another profile's, or older than the record, or one whose record is missing
        (`_refuse_missing`). Returns the record read, None when there is none. A record that is not a regular file
        (a FIFO, a folder) is refused without waiting on it (#1011 review, round 2) and without keeping a handle on
        it, which would keep the volume busy (round 3). At most RECORD_READ_LIMIT bytes are read, and a longer
        record is refused ("storage-failed"), on every path: `status` (#1061 review, round 3), and the unlock, the
        mount, a change to the unlock methods and a new key, which read it whole before (#1079). The bound counts
        bytes, not decoded characters (#1079 review), and only then is the record decoded, as UTF-8."""
        flags = os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open("state.json", os.O_RDONLY | flags, dir_fd=state_dir)
        except FileNotFoundError:
            Container._refuse_missing(vault, new_volume=new_volume)
            return None
        try:  # checked before it is wrapped: fdopen() of a folder raises and leaves the handle open (round 3)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise StorageError("storage-failed", "the record is not a regular file")
            handle = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            data = handle.read(RECORD_READ_LIMIT + 1)
        if len(data) > RECORD_READ_LIMIT:
            raise StorageError("storage-failed", "the record is larger than any Nulavio writes")
        state = json.loads(data.decode("utf-8"))  # never the bytes: json.loads() would also take UTF-16, 32 and a BOM
        if state.get("profile_id") != vault.profile_id:
            raise StorageError("wrong-container")
        if int(state.get("generation", 0)) > int(vault.meta.get("generation", 0)):
            raise StorageError("rollback", "vault.json is older than the profile it protects")
        return state

    def records(self, vault: Vault) -> bool:
        """Whether the profile's own open volume has a record that names `vault`'s profile, states its generation as a
        whole number, and is no newer than it: what an unlock of the open profile checks (_already_open), read only,
        with no lock and nothing written or unmounted (`status`, #1061 review). False unless gocryptfs alone is at P
        and serves it from this profile's own P.vault/cipher (own_volume_refusal: another profile's volume mounted
        there would vouch for its own key file, round 2), and on any failure to read the record: the caller then
        reads the copy as unchecked. A record with no generation, or one that is no counter Nulavio writes (a
        fraction, a negative number, a bool), vouches for nothing: _refuse_older would read it as 0 or round it down
        (round 2). Like _already_open, the mount table is read before P is opened, so another file system there is
        never opened, and again after, so the handle reaches the volume. The record is read up to RECORD_READ_LIMIT, as
        every read of it is: a larger one vouches for nothing, and is never read whole, which could end `nulavio vault
        status` for every profile with a MemoryError (round 3)."""

        def own_volume(handle: int | None = None) -> bool:  # one read of the mount table for both (#801)
            return self.own_volume_refusal(handle) is None

        if not own_volume():
            return False
        try:
            volume = os.open(self.mountpoint, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError:
            return False
        try:
            if not own_volume(volume) or not vault.profile_id:  # the mount the handle reached (#992)
                return False
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
            state_dir = os.open(STATE_DIR, flags, dir_fd=volume)
            try:
                state = self._refuse_older(vault, state_dir)
            finally:
                os.close(state_dir)
            return isinstance(state, dict) and "generation" in state and _generation(state) is not None
        except (StorageError, *RECORD_ERRORS):
            return False
        finally:
            os.close(volume)

    def record_generation(self, vault: Vault) -> None:
        """After saving the vault while mounted: keep the mirror in step."""
        if self.mounted():
            with self._state_lock():
                self._check_state(vault)

    def _refuse_changed(self, vault: Vault) -> None:
        if not self._same_as_on_disk(vault):
            # A change to the unlock methods finished while this waited (for the lock, or for the phone): what was
            # read is no longer the key file (checking it would look like a rollback). A method that change removed
            # opens nothing, also when another unlock opened the profile meanwhile (U-T21).
            raise StorageError("changed", "the profile's key file changed since it was read; try again")

    def _same_as_on_disk(self, vault: Vault) -> bool:
        """Whether a fresh load would read the same file (vault.json or its .bak) with the same content as `vault`.
        Not only the file it was read from: a request that read the .bak (vault.json was damaged) while vault.json
        was then put back alone would otherwise go on with the copy, where a fresh unlock reads the file put back,
        with other methods or an older generation (#806). Asked without the .bak a fresh load may remove
        (Vault.as_on_disk); a key file a fresh load refuses is not the same."""
        try:
            fresh = Vault.as_on_disk(vault.path)
            if fresh.from_backup != vault.from_backup:
                return False
            # Compared as JSON, never as dicts: Python counts 1, 1.0 and true as equal, and a key file rewritten from
            # one to another reads as damaged at a fresh load (#1022), so it is not the file that was read (#1027
            # review).
            return json.dumps(fresh.meta, sort_keys=True) == json.dumps(vault.meta, sort_keys=True)
        except (VaultError, OSError, ValueError, TypeError):
            return False

    @contextlib.contextmanager
    def recording(self, vault: Vault):
        """Around a change to the unlock methods: yields what records the saved vault's generation
        inside the volume, whether or not the profile is unlocked.

        Entered with the vault unlocked, after every question this program asks and before
        anything changes. It holds the profile's state lock to the end, and refuses a vault that
        is no longer what is on disk: another change got there first, and saving this one would
        undo it. It keeps a handle on the volume for the whole change and writes the record
        through it, so the record lands in the volume or raises ("not-recorded"), never on a bare
        directory. A locked profile is mounted for this alone, at a private directory under
        P.vault/ (never at P: the browser and the launcher read "mounted at P" as "unlocked").
        Without the record, a method removed or replaced while the profile was locked left the
        mirror behind, and the earlier vault.json, put back, still opened the profile through the
        launcher (threat model U-T21). If the volume cannot be mounted the change does not happen.
        A rolled-back vault.json is refused here as it is at unlock.

        What it does not do: make the two writes one. The key file is saved first and the record
        written next; a process killed between them leaves the change without its record until
        the profile is next unlocked (which writes it). And while a locked profile's change runs,
        its files are readable at the maintenance directory by the user's own processes.
        """
        with self._state_lock():
            self._settle_new_key()  # as in mount(): an interrupted new key first
            if not self._same_as_on_disk(vault):
                raise StorageError("changed", "the profile's key file changed since it was read; try again")
            if not self.exists():
                raise StorageError("not-encrypted")
            mount = None
            try:
                if self.mounted():
                    where = self.mountpoint
                else:
                    self._clear_stale_dirs()
                    where = mount = Path(tempfile.mkdtemp(prefix="maintenance-", dir=self.root))
                    # -idle: should this process die here, gocryptfs unmounts by itself a minute later.
                    self._gocryptfs(["-q", "-nosyslog", "-idle", "1m", str(self.cipher), str(mount)], storage_password(vault))
                # In use from here on: the idle timer and an ordinary unmount leave it alone.
                try:
                    volume = os.open(where, os.O_RDONLY | os.O_DIRECTORY)
                except OSError as exc:
                    raise StorageError("storage-failed", type(exc).__name__) from None
                try:
                    # The handle is on the volume, not on the directory it was mounted on a moment ago.
                    if os.fstat(volume).st_dev == os.stat(where.parent).st_dev:
                        raise StorageError("storage-failed", "the volume is not mounted")

                    def record() -> None:
                        try:
                            self._check_state(vault, volume)
                        except RECORD_ERRORS as exc:  # the volume went away under the handle, or its record is damaged
                            raise StorageError("not-recorded", type(exc).__name__) from None
                        except StorageError as exc:  # a record or its temporary file not a regular file (#1014)
                            if exc.code != "storage-failed":
                                raise
                            raise StorageError("not-recorded", str(exc)) from None

                    try:
                        self._check_state(vault, volume)  # before anything changes: a failure here changed nothing
                    except RECORD_ERRORS as exc:
                        raise StorageError("storage-failed", type(exc).__name__) from None
                    yield record
                finally:
                    os.close(volume)
            finally:
                if mount is not None:
                    try:
                        self._unmount_path(mount)
                    except (StorageError, subprocess.SubprocessError, OSError):
                        pass  # the change itself stands; the next use of the profile unmounts what is left
                    with contextlib.suppress(OSError):
                        mount.rmdir()

    def _clear_stale_dirs(self) -> None:
        for stale in self.root.glob("maintenance-*"):  # left by a process that died; empty once gocryptfs let go
            with contextlib.suppress(OSError):
                stale.rmdir()

    @staticmethod
    def _is_mounted(path: Path) -> bool:
        return str(path.resolve()) in mounted_paths()

    def _unmount_path(self, path: Path, wait: float = 15.0) -> None:
        tool = shutil.which("fusermount3") or shutil.which("fusermount") or "fusermount3"
        deadline = time.monotonic() + wait
        while self._is_mounted(path):
            result = subprocess.run([tool, "-u", str(path)], capture_output=True, timeout=30, check=False)
            if result.returncode == 0:
                break
            if time.monotonic() > deadline:
                # Nothing but this process opened a file there: detach it rather than leave it.
                subprocess.run([tool, "-u", "-z", str(path)], capture_output=True, timeout=30, check=False)
                if self._is_mounted(path):
                    raise StorageError("busy", "the profile could not be locked again after the change")
                break
            time.sleep(0.3)

    def unmount(self, wait: float = 15.0, lazy_after: bool = False, unless=None, strict: bool = False, confirm=None) -> None:
        """Unmount; while files are still open, retry for `wait` seconds.

        `lazy_after`: then detach anyway (the volume disappears from the file
        system at once; files already open stay usable until closed). Used when
        the engine has exited and only its helpers are still closing files.

        `unless`: asked before every attempt and before the detach; when it answers
        true (an engine took the profile meanwhile), nothing more is tried and this
        raises "in-use", with the volume still mounted: the profile is then in
        use, and reads as unlocked.

        A last attempt that fails past `wait` looks again first: a volume gone
        meanwhile by other means ends as a lock, with the folder made 0500 (#1162).

        It acts on this profile's gocryptfs volume, not on whatever is mounted
        at P. The first attempt takes the mount visible at P, as before; the
        loop then goes on down while a gocryptfs volume is still there, covered
        or not, so another file system mounted over it does not leave it
        mounted under a lock said done (#1001). Before every later attempt, and
        after a failed last one or a detach, it asks whether a gocryptfs volume
        is still at P: when only another file system is left (the volume
        unmounted meanwhile, or the one a detach took was over another file
        system), the profile is locked and that file system stays mounted
        (#1101, #1144). A volume still there after the detach raises "busy".

        `strict`, for a lock and the watcher: every look at whether the volume
        is still mounted reads the mount table strictly, and one that cannot be
        read raises "storage-failed" (mount_check_failed), never read as
        unmounted, which skipped the unmount and told the caller the profile was
        locked (#1050 review; the watcher's, #1059). The folder is still made
        0500 before that error, as after a lock. Everyone else reads it as
        before.

        `confirm`: called right before every fusermount (each attempt and the
        detach), after `unless`; it raises to stop with nothing more unmounted
        (an unlock's clean-up, _unmount_checked, #991).
        """
        tool = shutil.which("fusermount3") or shutil.which("fusermount") or "fusermount3"
        deadline = time.monotonic() + wait

        def check() -> None:
            if unless is not None and unless():
                raise StorageError("in-use", "an engine took the profile while it was being locked")

        def look(ask) -> bool:
            if not strict:
                return ask()
            try:
                return ask(strict=True)
            except (OSError, RuntimeError) as exc:
                # The folder 0500 first, as the lenient look did by going on to the repair below: a detach that did
                # happen must not leave a bare folder made writable before writable (I8), when no state lock was had
                # to repair it on release (P.vault gone). Through a handle, not the table: with a volume still
                # mounted there, nothing changes (#1050 review, round 3). A repair never replaces this error: the state
                # lock's own repair on release resolves P too, and a link loop there raises UnresolvedFolder.
                with contextlib.suppress(OSError, RuntimeError, ValueError, StorageError):
                    self._lock_bare_unless_busy(wait=UNMOUNT_LOCK_WAIT)
                raise mount_check_failed(self.mountpoint.name, exc) from None

        def mounted() -> bool:  # anything at P
            return look(self.mounted)

        def volume() -> bool:  # a gocryptfs volume at P, visible or covered: this profile's to unmount
            return look(self.gocryptfs_mounted)

        attempted = late_success = succeeded = False
        while mounted():
            # The first attempt takes the mount visible at P, as before. Each later one only while a gocryptfs volume is
            # still there: another file system alone at P by then (the volume unmounted by hand and that one mounted
            # there, P.vault moved aside) is not this profile's, and the profile is locked (#1101).
            if attempted and not volume():
                break
            if succeeded:  # a success that left a volume pauses too: one mounted again as fast as it goes is not a spin
                time.sleep(0.3)
                if not volume():  # asked again after the pause, right before the attempt: gone meanwhile, locked (#1101)
                    break
            check()
            if confirm is not None:
                confirm()
            result = subprocess.run([tool, "-u", str(self.mountpoint)], capture_output=True, timeout=30, check=False)
            attempted, late = True, time.monotonic() > deadline
            succeeded = result.returncode == 0
            if succeeded and not (late and late_success):
                # It took the mount visible at P, and a volume may still be under it (SSHFS mounted over it): on down to
                # it, never "locked" with a gocryptfs volume left at P (#1001). Past the deadline, one more attempt
                # only: a stack that never ends (mounted again as fast as it goes) is "busy" below, not a loop.
                late_success = late
                continue
            if not late:
                time.sleep(0.3)  # engine helper processes still closing files
                continue
            # Past the deadline, after a failed attempt or one more success that left a volume under it. The volume
            # may have gone between this loop's look and that last attempt (unmounted by hand, or another lock won),
            # and fusermount then fails as P is no longer a mount point. No gocryptfs volume at P now, nothing or only
            # another file system, is a locked profile: on to the bare folder's repair below, not "busy", and no detach
            # of a bare folder or of that file system (#1162, #1101). Asked as every look here is (strictly for a
            # lock), before the detach and its `unless`.
            if not volume():
                break
            if lazy_after:
                check()
                if confirm is not None:
                    confirm()
                subprocess.run([tool, "-u", "-z", str(self.mountpoint)], capture_output=True, timeout=30, check=False)
                # Whether the volume is still there, not whether anything is: one detached from over another file
                # system leaves that one mounted at P, and the profile is locked (#1144). A detach that failed, or
                # took another file system over the volume, leaves it: "busy".
                if not volume():
                    break
            said = result.stderr.decode(errors="replace").strip()[:200]
            raise StorageError("busy", said or "a volume is still mounted at the profile's folder")
        self._lock_bare_unless_busy(wait=UNMOUNT_LOCK_WAIT)

    def destroy(self) -> None:
        """Delete the profile and its container (unmounted first). Never through a P.vault that is a link (#841).

        Every look at the mount table is strict (#991): one that cannot be read is "storage-failed", never nothing
        mounted, which skipped the unmount and walked and deleted through the open volume. Once the volume is gone,
        anything still mounted at or below P or P.vault (another file system that was under the volume or was mounted
        there once it went, #1001 review; one at a folder inside either) is the user's, never walked, made writable or
        deleted through: "busy". P is then removed with a call that removes only an empty folder and fails on a mount
        point (EBUSY, "busy"), as the undo removes it (#1190): the bare mount point is all this leaves there, and a file
        system mounted at P after the look is not walked. P.vault is then deleted through handles, never on another
        mount (_remove_tree, #991): one mounted in it after the look is "busy" too, and kept."""
        self.check_root()

        def look(ask):
            try:
                return ask()
            except (OSError, RuntimeError) as exc:  # a table that cannot be read; a link loop at P (UnresolvedFolder)
                raise mount_check_failed(self.mountpoint.name, exc) from None

        if look(lambda: self.mounted(strict=True)):
            self.unmount()
        folders = look(lambda: (resolved_folder(self.mountpoint), self.root.parent.resolve() / self.root.name))
        if any(Path(mount).is_relative_to(folder) for mount in look(lambda: mounted_paths(strict=True)) for folder in folders):
            raise StorageError("busy", "a file system is still mounted at or in the profile's folder or its vault folder")
        try:
            os.rmdir(self.mountpoint)
        except FileNotFoundError:
            pass
        except OSError as exc:
            code = "busy" if exc.errno == errno.EBUSY else "storage-failed"
            raise StorageError(code, f"{printable(self.mountpoint.name)} cannot be removed ({exc.strerror})") from None
        _remove_tree(self.root, code="busy")  # never through a file system mounted in P.vault since the look (#991)


MIGRATION_ATTR = "user.nulavio.migration.v1"  # on the original directory and P.vault, before the rename
MIGRATED = "migrated"  # in P.vault/: the copy into the volume is complete


KEY_FILE_LIMIT = 4 * 1024 * 1024  # far more than any key file Nulavio writes; a larger one is not read for entries


def keyring_attributes_in(path: Path) -> list[dict[str, str]]:
    """The Nulavio computer-login items a key file at `path` names (#974): each os-keyring envelope's attributes, when
    they are exactly keyring_attributes(profile_id, envelope_id) for the profile the file names. A file that is not
    there names none; one that cannot be read (not a regular file of the user's, a link, a FIFO, larger than any key
    file, not JSON, not a key file's shape) raises ValueError, as what it names is not known."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ValueError(f"{path.name}: {type(exc).__name__}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > KEY_FILE_LIMIT:
            raise ValueError(f"{path.name}: not a key file of the user's")
        data = b""
        while len(data) <= KEY_FILE_LIMIT:
            chunk = os.read(fd, KEY_FILE_LIMIT + 1 - len(data))
            if not chunk:
                break
            data += chunk
    except OSError as exc:
        raise ValueError(f"{path.name}: {type(exc).__name__}") from None
    finally:
        os.close(fd)
    if len(data) > KEY_FILE_LIMIT:
        raise ValueError(f"{path.name}: larger than any key file")
    try:
        meta = json.loads(data.decode("utf-8"))
        profile_id = meta["profile_id"]
        envelopes = meta["envelopes"]
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ValueError(f"{path.name}: not a key file") from None
    if not isinstance(profile_id, str) or not isinstance(envelopes, list):
        raise ValueError(f"{path.name}: not a key file")
    found = []
    for envelope in envelopes:
        if not isinstance(envelope, dict) or envelope.get("method") != "os-keyring":
            continue
        fields = envelope.get("data")
        attributes = fields.get("attributes") if isinstance(fields, dict) else None
        envelope_id = envelope.get("id")
        if (
            isinstance(envelope_id, str)
            and envelope_id
            and attributes == {"application": "nulavio", "nulavio-profile": profile_id, "nulavio-envelope": envelope_id}
        ):
            found.append(dict(attributes))
    return found


class _Interrupted(BaseException):
    pass


@contextlib.contextmanager
def _signals_as_exceptions():
    """SIGTERM and SIGHUP (a closed terminal) end the migration through its clean-up path."""

    def interrupted(signum, _frame):
        raise _Interrupted(signal.Signals(signum).name)

    previous = {}
    try:
        for sig in (signal.SIGTERM, signal.SIGHUP):
            previous[sig] = signal.signal(sig, interrupted)
    except ValueError:  # not the main thread: the caller's own handling applies
        pass
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def signals_as_exceptions():
    """_signals_as_exceptions() for a caller outside this module: vault.cli._protect() holds it from before it makes
    the computer-login entry until encrypt_existing() is done, so that a SIGTERM or SIGHUP while the recovery code's
    key is derived or the migration lock is waited for reaches its clean-up, which takes the entry back (#974)."""
    return _signals_as_exceptions()


# How long a call that would open the profile waits for another process's protection lock beside a staged folder before
# it refuses ("migrating", #1191): another call's undo lets it go within moments, a running protection holds it for its
# whole copy. profiles.container() passes it; a lock request and the watcher do not wait.
MIGRATION_WAIT = 5.0


def _migration_lock(path: Path, *, wait: bool) -> int | None:
    """An exclusive lock held for the whole migration; released by the kernel if the process dies.

    The lock is on a file beside the profile, which _release() removes. A run that waited for the lock
    therefore gets it on a file the name no longer points to, while a run that starts just then makes
    the file anew and locks that one: both would hold "the lock" (#434). So the lock counts only when
    the file held is the one the name points to; otherwise this run asks again, for the file that is
    there now.
    """
    name = path.with_name(path.name + ".migrating.lock")
    while True:
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            held = os.fstat(fd)
            try:
                named = os.stat(name, follow_symlinks=False)
            except FileNotFoundError:
                named = None
        except BlockingIOError:
            os.close(fd)
            return None
        except BaseException:
            os.close(fd)
            raise
        if named is not None and (named.st_dev, named.st_ino) == (held.st_dev, held.st_ino):
            return fd
        os.close(fd)  # removed while this run waited: its lock is on a file nobody else will open


def _release(path: Path, fd: int) -> None:
    # Removed while the lock is still held, never after: a run that waited then sees that its file has
    # no name any more (_migration_lock), and no run can lock a file that is about to be removed.
    # Close the descriptor in finally so an unlink failure never leaks the flock into a long-lived process (#1471).
    try:
        path.with_name(path.name + ".migrating.lock").unlink(missing_ok=True)
    finally:
        # A Bridge child running an older engine may still own a duplicate. Wake waiters on the old inode
        # after unlink so they can recheck the name, even if that child keeps its copy for the entire session.
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


class MigrationBusy(StorageError):
    """A confined start (`nulavio run --confined`) that found the protection's lock held by another process for
    longer than MIGRATION_WAIT (#1561): a protection running now, an undo settling one, or another confined start whose
    engine has not taken the profile's lock yet. Nothing was started or changed."""

    def __init__(self):
        super().__init__(
            "migration-busy",
            "another Nulavio process is protecting this profile, settling a protection of it, or starting it: nothing "
            "was started or changed",
        )


class ChangedWhileStarting(StorageError):
    """What `nulavio run` saw of a profile before a confined start took the protection's lock is not there any more
    (#1561): a staged folder at P.plaintext-migrating appeared, or P.vault's key file came or went. Nothing was
    started or changed; the next start reads the profile again."""

    def __init__(self):
        super().__init__(
            "changed-while-starting",
            "this profile was protected, or a protection of it was stopped, while it was being started: nothing was "
            "started or changed",
        )


class LinkTargetUnsettled(StorageError):
    """A confined start of a P that is a link found, under the protection's lock, a staged entry beside the folder the
    link leads to (#1561): a protection of that folder that was stopped and not settled yet. Starting P never settles
    it (that looks beside the link's name), so the folder's own profile name or `nulavio vault --path` with it must.
    Nothing was started or changed."""

    def __init__(self):
        super().__init__(
            "link-target-unsettled",
            "a protection of the folder this profile's link leads to was stopped and is not settled: nothing was "
            "started or changed",
        )


class LinkUnresolved(StorageError):
    """A confined start of a P that is a link that cannot be followed to a folder (#1561): it leads nowhere, nowhere
    this user can reach, or into a loop. Refused before any lock is taken: the folder it leads to may be one a
    protection has renamed away for a moment, and is putting back under its own lock, which a lock beside the link's
    name would not wait for. Nothing was started or changed."""

    def __init__(self):
        super().__init__(
            "link-unresolved",
            "this profile's folder is a link that cannot be followed to a folder: nothing was started or changed",
        )


def _descends_from(pid: int, ancestor: int) -> bool:
    """Whether `pid` is `ancestor` or one of its descendants, by the parents /proc names (at most 64 steps)."""
    for _step in range(64):
        if pid == ancestor:
            return True
        if pid <= 1:
            return False
        try:
            with open(f"/proc/{pid}/stat", "rb") as handle:
                pid = int(handle.read().rsplit(b")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            return False
    return False


class StartHold:
    """The protection's lock beside P, held by a confined start's launcher from before it looks inside P until its
    engine holds P's own lock (#1561). Inside bubblewrap the engine's parent folder is an in-memory one, so the
    engine (with engine patch 0018 or not) cannot see or take the host's lock itself.

    `fd` is None when no lock was taken (P's parent cannot be written, as engine patch 0018 allows, or is not there).
    `child` is bubblewrap's process once confine.start() has started it with a copy of the lock (`--sync-fd`), which
    its own process inside keeps until the sandbox exits; `spawning` is set from just before that start. The lock is
    one open file: letting it go through our copy (flock LOCK_UN) would let it go for that copy too, so it is let go
    only once our engine holds P's lock (`hand_over`) or nothing else can hold it. Otherwise only our copy is closed,
    and the lock (and its name) stays held until the sandbox exits, so a stopped launcher does not free it under an
    engine that is still starting. A process inside the sandbox can, though, with the launcher running too: through
    bubblewrap's process in /proc it can reopen the file and end that process, so `hand_over` returns and `release`
    lets the lock go; set the file's mode to 000 first, so `release` cannot take it again and leaves the name there;
    or wait for the lock first, so it holds the lock itself once our copy is closed; and where ptrace is allowed take
    bubblewrap's copy and let the lock go (confine's module words, R97)."""

    def __init__(self, path: Path, fd: int | None):
        self.path = Path(path)
        self.fd = fd
        self.child = None
        self.spawning = False
        self._handed = False

    @property
    def handed(self) -> bool:
        """Whether the hold was handed over: our engine held P when it was let go."""
        return self._handed

    def hand_over(self, interval: float = 0.05) -> None:
        """Wait until P's lock names a process of our sandbox (real PIDs: confined mode has no PID namespace), or until
        bubblewrap exits, then let the hold go. No timer: an engine that takes long to start is waited for."""
        prof = profile.Profile(name=self.path.name, path=self.path)
        while self.child is not None and self.child.poll() is None:
            try:
                pid = prof.running_pid(strict=True)
            except OSError:
                pid = None  # a lock that cannot be read yet is no hand-over
            if pid and _descends_from(pid, self.child.pid):
                self._handed = True
                break
            time.sleep(interval)
        self.release()

    def release(self) -> None:
        """Let the hold go, once; see the class's words for when our copy is only closed."""
        fd, self.fd = self.fd, None
        if fd is None:
            return
        if self._handed or not self.spawning:
            _release(self.path, fd)  # our engine has P, or no other copy of the lock was ever made
            return
        os.close(fd)
        if self.child is None or self.child.poll() is None:
            return  # bubblewrap may hold the lock (started or not: unknown), and keeps it until the sandbox exits
        # bubblewrap has exited, but the process inside that holds its copy may not have (the monitor killed alone):
        # the name goes only once the lock can be taken again.
        with contextlib.suppress(OSError):
            again = _migration_lock(self.path, wait=False)
            if again is not None:
                _release(self.path, again)


def _start_lock_base(path: Path) -> Path:
    """The folder whose protection lock a confined start of P takes: P itself, or, when P is a link (which `nulavio
    run` follows), the folder it leads to. A protection never runs through a link at P (encrypt_existing refuses it);
    the one that can move that folder is the folder's own, by its profile name or by `nulavio vault --path`, which
    resolves it, and it locks beside the folder itself, as engine patch 0018 does (realpath). A link that leads nowhere,
    nowhere this user can reach, or into a loop is LinkUnresolved ("link-unresolved"), before any lock: the folder it
    leads to may be one its own protection renamed away and is putting back (mounted, then copied into) under that
    folder's lock, and a lock beside the link's name would not wait for it."""
    try:
        if not stat.S_ISLNK(os.lstat(path).st_mode):
            return path
    except FileNotFoundError:
        return path
    except OSError as exc:
        raise StorageError("storage-failed", f"{printable(str(path))} cannot be looked up ({type(exc).__name__})") from None
    try:
        return resolved_folder(path, strict=True)
    except (OSError, UnresolvedFolder):
        raise LinkUnresolved() from None


def hold_for_start(path: Path, *, protected: bool, wait: float | None = None) -> StartHold:
    """The protection's lock beside P for a confined start (#1561), asked for every 50 ms for up to `wait` seconds
    (MIGRATION_WAIT), then refused (MigrationBusy, "migration-busy"). Under it, what `nulavio run` saw is read again:
    a staged folder that appeared since, or P.vault's key file come or gone (`protected`: there when it looked), is
    ChangedWhileStarting ("changed-while-starting"), and the lock is let go. A look that fails is "storage-failed".

    A P that is a link is locked beside the folder it leads to (_start_lock_base), the hold's `path`, and one that
    cannot be followed to a folder is LinkUnresolved ("link-unresolved") before any lock; a staged entry is looked
    for beside both, as patch 0018 does, and the key file beside P as named, where `nulavio run` looked.
    One beside the folder the link leads to is LinkTargetUnsettled ("link-target-unsettled"): an interrupted
    protection of that folder, which only its own name or `nulavio vault --path` settles. That folder's key file and
    staged entry are also looked at once before the wait: either changed under the lock (a protection of that folder
    that ended or was undone while this start waited) is ChangedWhileStarting. A key file there that was there before
    the wait is left as before #1561: `nulavio run` does not look beside the folder a link leads to, and starts it as a
    plain profile. The link is read once: one changed to lead elsewhere during the start is the user's own doing, and
    a process in the sandbox cannot reach the profiles folder.

    As engine patch 0018 does, a parent folder that cannot be written (EACCES, EPERM, EROFS) gives a hold with no
    lock when neither the lock file nor a staged entry is there: no protection can run in it. So does a parent that
    is not there: P is not either, and `nulavio run` says so."""
    named = Path(path)
    path = _start_lock_base(named)
    staging = path.with_name(path.name + ".plaintext-migrating")
    stagings = {staging, named.with_name(named.name + ".plaintext-migrating")}
    linked = path != named

    def keyed(entry: Path) -> bool:
        try:
            os.stat(Container(entry).vault_path)
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError as exc:
            raise StorageError(
                "storage-failed", f"{Container(entry).vault_path} cannot be looked up ({type(exc).__name__})"
            ) from None
        return True

    seen = (keyed(path), _present(staging)) if linked else None  # the folder the link leads to, before the wait
    deadline = time.monotonic() + (MIGRATION_WAIT if wait is None else wait)
    while True:
        try:
            fd = _migration_lock(path, wait=False)
        except OSError as exc:
            if exc.errno == errno.ENOENT and not _present(path.parent):
                return StartHold(path, None)
            if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS) and not os.access(path.parent, os.W_OK):
                name = path.with_name(path.name + ".migrating.lock")
                if not _present(name) and not any(_present(entry) for entry in stagings):
                    return StartHold(path, None)
            raise StorageError(
                "storage-failed",
                f"the protection lock beside {printable(path.name)} could not be taken ({type(exc).__name__}); nothing "
                "was started or changed",
            ) from None
        if fd is not None:
            break
        if time.monotonic() >= deadline:
            raise MigrationBusy()
        time.sleep(0.05)
    if fd < 3:
        # A launcher started with a standard descriptor closed got the lock there; the start then gives the engine
        # /dev/null at that number (stdout=DEVNULL), and bubblewrap's --sync-fd would name that, not the lock. Moved
        # to 3 or above, as patch 0018 asks of a Bridge's descriptor: one open file, so the lock goes with it.
        try:
            moved = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
        except OSError as exc:
            _release(path, fd)
            raise StorageError(
                "storage-failed",
                f"the protection lock beside {printable(path.name)} could not be kept ({type(exc).__name__}); nothing "
                "was started or changed",
            ) from None
        os.close(fd)
        fd = moved
    hold = StartHold(path, fd)
    try:
        if linked and _present(staging):
            raise LinkTargetUnsettled()
        if any(_present(entry) for entry in stagings) or keyed(named) != protected:
            raise ChangedWhileStarting()
        if linked and (keyed(path), False) != seen:
            raise ChangedWhileStarting()
    except BaseException:
        hold.release()
        raise
    return hold


def _start_migration(path: Path, root: Path) -> bytes:
    """Stamp the directories themselves: a rename and partial recursive clean-up retain their identity.
    A stop before the rename leaves the plain profile usable. A retry may reuse the empty root.

    A failure or a stop that raises before the rename (a file system without user attributes, SIGTERM) removes the
    empty root and P's record again: the engine's chooser refuses a plain profile with a P.vault beside it (#1206
    review). What a SIGKILL or a power cut leaves there is removed by the next use (_drop_unused_root).

    P is resolved by resolved_folder(), as every look for P in the mount table is (#1372). encrypt_existing() has just
    refused a link at P (lstat), so a link loop here is one the user's own processes made since (TB6): it is then
    UnresolvedFolder ("storage-failed") before anything is made, on every Python, not a bare RuntimeError (3.11, 3.12)
    nor P as given, which no mount names (3.13 and later). P.vault's own resolve is not P's: check_root() refused a link
    there."""
    folder = resolved_folder(path)
    mounts = mounted_paths(strict=True)
    vault_folder = str(root.resolve())
    if str(folder) in mounts or vault_folder in mounts:
        # The mount point named, P first when both are mounts (#1526).
        at_vault = str(folder) not in mounts
        raise MountedAtProfile(vault_folder if at_vault else str(folder), at_vault=at_vault)
    inside = sorted(mount for mount in mounts if _mounted_in(mount, folder))
    if inside:
        # The rename moves such a mount along, the copy reads its files into the volume, and the staged folder's
        # deletion took them away through it (#991). Refused from the same read, before anything is made, with the
        # first such mount point named (MountedInProfile).
        raise MountedInProfile(inside[0])
    root.mkdir(mode=0o700, exist_ok=True)
    if any(root.iterdir()):
        raise StorageError("exists", printable(str(root)))
    try:
        # The ID and the inode of P, which the rename and a power cut keep: the records are copied with the folders (a
        # backup restored with its attributes), so they alone would also vouch for a copy of the staged folder put back
        # beside a newer volume, which the undo then deleted (#1206 review). Not st_dev: Btrfs may change it after a reboot.
        operation = sodium.random_bytes(16).hex().encode("ascii") + b":" + str(os.lstat(path).st_ino).encode("ascii")
        for folder in (root, path):
            try:
                os.setxattr(folder, MIGRATION_ATTR, operation, follow_symlinks=False)
            except OSError as exc:
                if exc.errno == errno.ENOTSUP:  # said as the file system's limit, not as a failed volume (#1206 review)
                    raise StorageError("attributes-unsupported", f"{folder}: {exc.strerror}") from None
                raise StorageError("storage-failed", f"could not record the protection on {folder}: {exc.strerror}") from None
            _fsync_dir(folder)
        _fsync_dir(path.parent)
    except BaseException:
        _abandon_start(path, root)
        raise
    return operation


def _abandon_start(path: Path, root: Path) -> None:
    """Undo _start_migration before the rename: nothing has moved, so the only things to take back are the empty root
    (rmdir removes nothing else) and P's record. Best effort: what is left is removed by the next use."""
    with contextlib.suppress(OSError):
        root.rmdir()
    with contextlib.suppress(OSError):
        os.removexattr(path, MIGRATION_ATTR, follow_symlinks=False)
    with contextlib.suppress(OSError):
        _fsync_dir(path.parent)


def _drop_unused_root(path: Path, staging: Path) -> None:
    """Remove an empty P.vault left beside a plain profile by a protection that stopped before its rename (a SIGKILL
    or a power cut while recording) or by an undo that stopped after it put the profile back (#1206 review).

    With no staged folder, a real folder of the user's at P and an empty P.vault of the user's, nothing is mounted
    there and no protection holds the lock, the folder holds no key file and no volume: the launcher reads the profile
    as plain, and the engine's chooser refuses to start a plain profile with a P.vault beside it. rmdir removes only an
    empty folder, so nothing of the person's goes. P's record goes too when it is the root's. Anything else (P absent,
    a P.vault that holds anything, a link, another user's, a mount, a mount table that cannot be read) is left as it
    is, as on main."""
    root = Container(path).root
    try:
        st = os.lstat(root)
    except OSError:
        return
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        return
    try:
        source = os.lstat(path)
        with os.scandir(root) as entries:
            if next(entries, None) is not None:
                return
    except OSError:
        return
    if not stat.S_ISDIR(source.st_mode) or source.st_uid != os.getuid():
        return
    try:
        fd = _migration_lock(path, wait=False)
    except OSError:
        return  # the lock cannot be made beside the profile: left as it is
    if fd is None:
        return  # a protection is running and may have made it
    try:
        if _present(staging) or not stat.S_ISDIR(os.lstat(path).st_mode):
            return
        try:
            if str(root.resolve()) in mounted_paths(strict=True):
                return
        except (OSError, RuntimeError):
            return
        operation = _migration_id(root)
        try:
            root.rmdir()
        except OSError:
            return
        _fsync_dir(path.parent)
        if operation is not None and _migration_id(path) == operation:
            os.removexattr(path, MIGRATION_ATTR, follow_symlinks=False)
    except (OSError, StorageError):
        return  # left for a later use; the plain profile is not touched
    finally:
        _release(path, fd)


def _migration_id(folder: Path) -> bytes | None:
    try:
        value = os.getxattr(folder, MIGRATION_ATTR, follow_symlinks=False)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENODATA, errno.ENOTSUP):
            return None
        raise StorageError("storage-failed", f"could not check the protection on {folder}: {exc.strerror}") from None
    return value if re.fullmatch(b"[a-f0-9]{32}:[0-9]{1,20}", value) else None


def _require_migration(staging: Path, root: Path) -> bytes:
    """The two records, equal, and naming the staged folder itself: a copy of it (a restore) has another inode."""
    operation = _migration_id(staging)
    if operation is None or _migration_id(root) != operation:
        raise UnsafeStaging("a folder without matching protection records", staging)
    try:
        inode = os.lstat(staging).st_ino
    except OSError as exc:
        raise StorageError("storage-failed", f"{staging.name} cannot be looked up ({type(exc).__name__})") from None
    if operation.split(b":")[1] != str(inode).encode("ascii"):
        raise UnsafeStaging("a folder whose protection records were made on another folder", staging)
    return operation


def _mark_complete(root: Path, operation: bytes) -> None:
    """Publish the receipt atomically after the copy is durable, before deleting any original."""
    os.sync()
    paths.write_private_file(root / MIGRATED, operation)


def _finish_migration(staging: Path, root: Path) -> None:
    _fsync_dir(root)  # also after a stop between publishing the receipt and syncing its directory
    _remove_tree(staging)  # never through a file system mounted in it since the strict look (#991)
    _fsync_dir(staging.parent)  # the receipt must survive as long as the staged folder can reappear
    os.removexattr(root, MIGRATION_ATTR)
    (root / MIGRATED).unlink()
    _fsync_dir(root)


def _protection_volume(container: Container, *, strict: bool = False) -> bool:
    """Whether the protection's own volume alone is mounted at P, which the undo takes for the one the protection
    mounted there (#1003); False with nothing there. Alone goes by the rule the watcher's dead-daemon shortcut goes by
    (Container._alone_refusal, volume_alone(), #1494, #1512): every row at P is the whole volume served from this
    profile's own P.vault/cipher (#801), and the mount a handle on P reaches is one of them, with no other row of it
    under it. So a peer of the volume at P (a folder above P bind-mounted over itself on a shared mount tree, #992:
    two rows at P with different parents) is the volume, and the undo unmounts it at P, which takes both. Anything
    else refuses ("storage-failed"), with words that say what is at P: another file system over, under or instead of
    the volume, a volume of another encrypted folder alone or over or under it, a folder of the volume, the volume
    mounted more than once, the volume hidden by a mount over a folder above P, and a handle on P whose mount could
    not be read (see _undo). Until #1512 the check needed one gocryptfs row at P, and refused a peer as "another file
    system", which is not what is there. `strict` (_staged): a mount table that cannot be read raises its OSError
    instead of reading as nothing at P.

    A link at P is never what a protection leaves (encrypt_existing() refuses one, #1068 review), and the mount table
    names the folder it leads to, as _look_at_mountpoint() resolves P: a volume mounted there was taken for the
    protection's own when its source was P.vault/cipher, and the undo tried to unmount it at P (#1189). fusermount
    looks up P itself in the mount table, not where the link leads, so that failed ("busy", after the wait and the
    detach) with nothing unmounted. So P is read with lstat before the table is: with a link there, nothing mounted
    where it leads is the protection's. With anything mounted there, this refuses at once ("storage-failed"), as
    for another file system at P, which a lock request and the watcher do not go on past: past
    "profile-folder-refused" they would try to unmount it through the link, for that wait too. With
    nothing mounted there, False: the caller refuses the link itself ("profile-folder-refused", #1192) once the
    engine's lock is read, as before. Only a link: a real mount at P (a folder, or a file bind-mounted there) is read
    from the table as before. A P that cannot be looked up is read from the table as before too (ENOTCONN at the
    protection's own volume whose daemon is gone, which the undo detaches: the handle on P is an O_PATH one, which
    opens nothing in the volume, so it is still taken and its mount read); a link's own entry is in P's parent."""
    try:
        link = stat.S_ISLNK(os.lstat(container.mountpoint).st_mode)
    except OSError:
        link = False
    look = container._look_at_mountpoint(strict_table=strict)
    if link:
        if look.rows:
            raise StorageError(
                "storage-failed",
                "the profile's folder is a link to a folder where a file system is mounted: the interrupted protection is "
                "not undone",
            )
        return False
    if not look.rows:
        return False
    refusal = container._alone_refusal(look.rows, look.reached)
    if refusal is not None:
        raise StorageError("storage-failed", f"{refusal}: the interrupted protection is not undone")
    return True


def _undo(path: Path, staging: Path) -> None:
    """Put the profile back from staging: the new volume unmounted, P.vault and P removed, staging renamed to P.

    Only a gocryptfs volume alone at P is unmounted (#1003), and only when its source is this profile's own
    P.vault/cipher (#801): it is taken for the one the protection mounted there. Alone goes by the rule of
    _protection_volume() (#1512): the volume with a peer at P (#992) is alone, and the unmount at P takes both rows;
    the volume mounted more than once, hidden by a mount over a folder above P, or reached by a handle whose mount
    could not be read is refused as below, with its own words. A lone gocryptfs volume of another
    encrypted folder mounted at P after the stop (unmounted too on main, and by the type field alone after #1003) is
    refused ("storage-failed") and left mounted, as another file system is. Another file system at P (the user's
    SSHFS mounted at a new folder P after the stop, alone or over a volume), or a second gocryptfs volume over the
    first (round 2), is not the protection's to unmount: the profile cannot be put back while P is taken, so this
    refuses ("storage-failed") and leaves those mounts, P, P.vault and the staged files as they are. Unmounting the top
    one of two would leave P's clean-up deleting files through the one under it.

    P itself is removed before anything in P.vault is (#1190, _remove_profile_folder): an empty folder only. Anything
    mounted at or in P.vault is refused ("storage-failed") before anything is unmounted or removed, and what is in
    P.vault is deleted through handles, never on another mount (_remove_tree, #991).

    The mount table is read strictly, here and in the unmount (#991): one that cannot be read is "storage-failed",
    never nothing at P. At the first look that is before anything is unmounted or removed; in the unmount's own looks
    the volume may be unmounted by then, and nothing is removed. Read leniently, with a copy killed midway and its
    volume still at P, the undo skipped the unmount and refused the volume's files as a foreign folder at P
    ("staging-refused", which a lock request goes on past)."""
    container = Container(path)
    try:
        volume = _protection_volume(container, strict=True)  # one read of the table for the check and the unmount
    except UnresolvedFolder as exc:  # P a link loop (#1109): a failed look, as recover_interrupted() says it
        raise mount_check_failed(path.name, exc) from None
    except StorageError:  # another file system at P: its own words (a StorageError is a RuntimeError)
        raise
    except (OSError, RuntimeError) as exc:
        raise mount_check_failed(path.name, exc) from None
    # Anything mounted at or in P.vault (#991) is not the protection's to delete through: refused before anything is
    # unmounted or removed, read strictly as the look above. One mounted there after this look is refused by the
    # deletion itself (_remove_tree), with what is left of P.vault and the staged files kept.
    try:
        vault_folder = container.root.parent.resolve() / container.root.name
        inside = any(Path(mount).is_relative_to(vault_folder) for mount in mounted_paths(strict=True))
    except (OSError, RuntimeError) as exc:
        raise mount_check_failed(path.name, exc) from None
    if inside:
        raise StorageError(
            "storage-failed", "a file system is mounted in the profile's vault folder: the interrupted protection is not undone"
        )
    if volume:
        container.unmount(lazy_after=True, strict=True)
        _left_by_protection(path, staging)  # check the directory the mount concealed
    _remove_profile_folder(path, staging)
    # Keep the root's stamp until the rename is durable. A second stop while removing a
    # partial volume can then be undone again, including when only an empty root remains.
    _remove_tree(container.root, keep_top=True)  # never through a file system mounted in P.vault since its look (#991)
    _fsync_dir(container.root)
    os.rename(staging, path)  # replaces only an empty directory (or an absent P)
    _fsync_dir(path.parent)
    container.root.rmdir()
    os.removexattr(path, MIGRATION_ATTR)


def _remove_profile_folder(path: Path, staging: Path) -> None:
    """Remove P before the undo deletes anything in P.vault (#1190), with a call that removes only an empty folder.
    _left_by_protection() looked at P once (absent, or empty: the protection's mount point, the volume unmounted from
    it or never made), and a process of the user's (a backup restore, a sync tool) may write into it after that look:
    the undo then deleted P.vault, the protection's key file and records included, and its rename failed on that P
    (ENOTEMPTY, said as that error by `nulavio run`). Removed here, a P that gained entries is refused as the look refuses it
    ("staging-refused"), and so is a file or a link put there ("profile-folder-refused"), with P, what was written
    there, P.vault and the staged files left as they are; a P that is gone is nothing to remove. A P made again after
    this, before the rename, is not seen (TB6): the rename still replaces only an absent P or an empty folder, and fails
    on one that holds files, P.vault already emptied, with the staged files kept."""
    try:
        os.rmdir(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        _left_by_protection(path, staging)  # what P is now, said as the look says it
        raise StorageError("storage-failed", f"{path.name} cannot be removed ({type(exc).__name__})") from None


def _left_by_protection(path: Path, staging: Path) -> None:
    """Refuse a P that no interrupted protection can have left beside its staged files (#1131). After its rename,
    encrypt_existing() leaves P absent, as the volume's mount point (an empty folder once the volume is gone: a
    reboot, an unmount by hand), or as its gocryptfs volume, which the caller has read from the mount table before
    this is asked (`volume`). So a P that is no mount and holds files, or a file or a link at P, is not undone over:
    the folder at the staging path is not a protection's (left under a file system once it was unmounted, made by a
    restore, a sync tool or a script), or it is an older one beside a plain profile restored from a newer backup, and
    the undo would delete P and put that folder in its place. Nor is an empty P of another user's (round 2): the mount
    point is the launcher user's, and the undo deleted P.vault before it failed on that P. UnsafeStaging, and P and the
    entry are left as they are: "staging-refused" for a P that holds files, for the person to move the entry away and
    keep it; "profile-folder-refused" (#1192), with what P is ("a file", "a link", "a folder of another user's"), for a
    P that is itself what is wrong, where moving the entry away fixes nothing: through a link at P, `nulavio run` would
    then open the folder it leads to. Also a session that an engine wrote into a P the stop left absent or empty
    (#1033): no longer deleted once that engine is gone, refused as the rest.

    A P that cannot be looked up or listed is "storage-failed", never taken for an empty one. Read with lstat, so a
    link is seen as one (the undo's walk made the folder it leads to 0700 throughout, before its rename failed).

    A compatible shape still needs matching operation records (#1181)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise StorageError("storage-failed", f"{path.name} cannot be looked up ({type(exc).__name__})") from None
    if not stat.S_ISDIR(st.st_mode):  # a link too: lstat
        raise UnsafeStaging("a link" if stat.S_ISLNK(st.st_mode) else "a file", staging, profile_folder=True)
    if st.st_uid != os.getuid():  # the mount point is the launcher user's: Container.init() makes it (round 2)
        raise UnsafeStaging("a folder of another user's", staging, profile_folder=True)
    try:
        with os.scandir(path) as entries:
            empty = next(entries, None) is None
    except OSError as exc:
        raise StorageError("storage-failed", f"{path.name} cannot be listed ({type(exc).__name__})") from None
    if not empty:
        raise UnsafeStaging("a folder, while the profile's own folder holds files", staging)


def recover_interrupted(path: Path, *, removed: list | None = None, wait: float = 0.0) -> str | None:
    """Finish or undo a migration that a crash, SIGKILL or power loss interrupted (audit V5).

    `removed`, when given, gets the attributes of the computer-login entries that the key file an undo removed
    named (Container.keyring_entries(), read under the migration lock before the undo), for the caller to take back
    once no other saved key file names them (profiles.container, #974). Nothing is added unless it returns "undone".

    Without this the plaintext copy stayed next to the profile, unnoticed, while the
    profile was reported as protected. A complete copy is finished (the plaintext is
    deleted); an incomplete copy is undone (the profile is back as it was, unprotected).
    Either action requires matching v1 protection records. Ambiguous legacy copies stay in place.
    Returns "finished", "undone", or None (nothing to do).

    With a staged folder there and the protection's lock held by another process (a protection running now, or another
    call settling it), it waits up to `wait` seconds for that lock, then refuses (MigrationRunning, "migrating", #1191)
    while the folder is still there. It returned None then, and its callers went on as if nothing were staged.

    Never undone while an engine has the profile open (#1033): one started on P (the profile's menus in the Shell,
    say) is using what the undo deletes, P itself or the volume mounted there. This refuses then (EngineOnProfile,
    "in-use"), under the migration lock, and leaves the staged files, P, P.vault and any volume as they are; the next
    use once the engine is gone undoes it. What that engine wrote to P or the volume is still not kept by that undo.
    The engine is read from its lock (Profile.running_pid: a PID another process got is no engine), after the mount
    table (another file system at P refuses first, "storage-failed"); a lock that is there and cannot be read refuses
    too, as one that may name an engine (#1043 review), except through the protection's own volume left with no daemon
    (ENOTCONN), which nothing can use: undone, as on main. One that starts after this look is not seen (#1037), unless
    it carries engine patch 0018, or `nulavio run --confined` starts it (any engine): a 0018 engine cannot lock P while
    this lock is held, and a confined start's launcher holds it on the host from before it looks inside P until its
    engine holds P's lock (#1561), since inside bubblewrap the engine sees only an in-memory folder beside P. A restart
    that the browser makes inside the sandbox is not coordinated so: the new engine takes at most that in-memory lock
    (R97). A missing P is refused at once; an existing P is tried again for up to 5 seconds, then the settled P is
    opened or refused.
    Finishing deletes only the staged copy, which no engine uses.

    Only a real folder of the user's at P.plaintext-migrating is settled, finished or undone (#1032): the undo took a
    file or a link there for the profile's files, deleted P and put that entry in its place. Anything else is refused
    (UnsafeStaging, "staging-refused", #1069; "storage-failed" when it could not be read), before the migration lock
    is asked for and again under it, and P and the entry are left as they are; with another file system at P, that
    refusal is the undo's ("storage-failed", _staged). Read
    with lstat: a link that leads nowhere is an entry there too, and the Shell's readers refuse it the same way. A
    look-up that fails for another reason than "not there" (EIO) is refused too, never taken for nothing there.

    Nor is it undone over a P that no interrupted protection can have left (#1131, _left_by_protection): with no volume
    of the protection's at P, a P that holds files is refused ("staging-refused"), and a file, a link or an empty folder
    of another user's there is refused with words that name P ("profile-folder-refused", #1192), once the mount table
    and the engine's lock are read, and P and the entry are left as they are. That look at the mount table
    is strict: one that cannot be read is "storage-failed", never taken for no volume at P (#1131 review), once the
    engine's lock is read: an engine on P is "in-use" first, as on main (round 3). The undo then removes P with a call
    that removes only an empty folder, before anything in P.vault is deleted (#1190, _remove_profile_folder): a P that
    gained entries after that look is refused the same way, and nothing written there is deleted.

    A link at P is never read as the protection's volume (#1189, _protection_volume): with anything mounted where it
    leads, "storage-failed" where another file system at P is refused, so that no lock request goes on to unmount it
    through the link; with nothing, the link is refused as above once the engine's lock is read.
    """
    path = Path(path)
    staging = path.with_name(path.name + ".plaintext-migrating")
    if not _staged(path, staging):
        _drop_unused_root(path, staging)
        return None
    deadline = time.monotonic() + wait
    while (fd := _migration_lock(path, wait=False)) is None:
        # Another process holds the protection's lock (#1191): one protecting the profile now, or settling the folder
        # it set aside (checked above: a folder of the user's). Waited for up to `wait` seconds, then refused
        # ("migrating"), never taken for nothing staged; nothing to do once that process has settled it meanwhile.
        if not _staged(path, staging):
            return None
        if time.monotonic() >= deadline:
            raise MigrationRunning()
        time.sleep(0.05)
    try:
        if not _staged(path, staging):
            return None
        # P.vault before its marker is believed (#952 review): through a link to another profile's folder, that
        # profile's marker would delete this profile's only copy of its files. Refused, the copy stays as it is.
        container = Container(path)
        container.check_root()
        root = container.root
        marker = root / MIGRATED
        if _present(marker):
            _check_staging_mount(path)
            operation = _require_migration(staging, root)
            # A legacy, foreign or damaged completion marker is never proof of a complete copy.
            st = marker.lstat()
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_uid != os.getuid()
                or st.st_nlink != 1
                or st.st_size != len(operation)
                or paths.read_private_file(marker) != operation
            ):
                raise UnsafeStaging("a folder without a matching completion record", staging, recognized=True)
            if not container.exists():
                raise UnsafeStaging("a folder beside an incomplete protected profile", staging, recognized=True)
            _finish_migration(staging, root)
            return "finished"
        # The mount table before P/lock is read (#1043 review): with another file system at P, its lock is not this
        # profile's engine, and the refusal stays "storage-failed", which a lock request does not go on past.
        # Read strictly (#1131 review): with no volume read at P, a P that holds files is refused as no protection's
        # (_left_by_protection), so a table that cannot be read, taken for nothing at P, would read a copy killed midway,
        # its volume still at P, as a foreign folder beside a profile. "storage-failed" instead, as in _staged; so is a P
        # that is a link loop, on every Python (UnresolvedFolder, #1109), never a traceback. A table that cannot be read
        # (OSError) is said only once the engine's lock is read (round 3): an engine on P is still "in-use", as on main,
        # which a lock request and the watcher go on past to close the profile; with none, "storage-failed", no undo.
        unread = None
        try:
            volume = _protection_volume(container, strict=True)
        except UnresolvedFolder as exc:  # P a link loop (#1109): a failed look, as below
            raise mount_check_failed(path.name, exc) from None
        except StorageError:  # another file system at P: its own words, not a failed look (a VaultError is a RuntimeError)
            raise
        except OSError as exc:
            volume, unread = False, mount_check_failed(path.name, exc)
        except RuntimeError as exc:
            raise mount_check_failed(path.name, exc) from None
        try:
            pid = profile.Profile(name=path.name, path=path).running_pid(strict=True)
        except OSError as exc:
            # The protection's volume is there and its daemon is gone (ENOTCONN: a FUSE mount nothing serves any more):
            # nothing in it can be used by an engine, and the undo detaches it, as on main (#1043 review, round 3).
            if not (volume and exc.errno == errno.ENOTCONN):
                raise EngineOnProfile(None) from None  # a lock that cannot be read is not taken for none (#1043 review)
            pid = None
        if pid:
            raise EngineOnProfile(pid)
        if unread:
            raise unread
        if not volume:  # with the protection's volume at P, P is that volume, whatever it holds
            _left_by_protection(path, staging)
        _require_migration(staging, root)
        # The computer-login entries its key file names, read before the undo removes it (#974): the undo runs here,
        # which knows nothing of the keyring, and those entries would be left with nothing they open.
        entries = container.keyring_entries()
        _undo(path, staging)
        if removed is not None:
            removed += entries
        return "undone"
    finally:
        _release(path, fd)


def encrypt_existing(path: Path, vault: Vault) -> Container:
    """Move an existing profile directory into a new container (engine must not be using it).

    The plaintext originals are deleted afterwards; on SSDs and in backups, fragments may remain.
    An interruption the clean-up below cannot catch (SIGKILL, power loss) is finished or
    undone by recover_interrupted() the next time the profile is used.

    `vault` is new and not saved yet: its key file is written here, once the profile's files are in
    staging (#411). Saved by the caller beforehand, a stop between the two left a key file with no
    volume: the profile then said it was protected and could not be opened, with its files in the
    clear. From the rename on, every stop is one recover_interrupted() undoes or finishes; before
    it, the profile is plain and its files are in place.
    """
    path = Path(path)
    staging = path.with_name(path.name + ".plaintext-migrating")
    fd = _migration_lock(path, wait=True)
    try:
        # Under the lock: a second run that waited for it must see what the first one made. Checked
        # before, both passed; the second then wrote its key file over the first's and, when making
        # the volume failed, removed the folder that held the only copy of the profile's files.
        # A link that leads nowhere too (#1032): the rename below would fail on it. A look-up that fails (EIO) is not
        # taken for nothing there: the rename would replace an empty folder there (#1068 review, round 1).
        if _present(staging):
            raise StorageError("exists", printable(str(staging)))
        # Before the key file is looked for or written there (#841): one put back 0644 is made 0700 first, or the
        # look for the key file fails (#952 review, round 2).
        Container(path).check_root()
        if Container(path).vault_path.exists():
            # A key file here is not this vault's to replace.
            raise StorageError("exists", printable(str(Container(path).vault_path)))
        # The profile's folder itself, read with lstat (#1068 review, round 1): the rename moves a link, not the folder
        # it leads to, and keeps another user's folder that user's, and recover_interrupted() refuses either at the
        # staging path (#1032), where an interruption would leave it. Refused here, before anything is moved.
        try:
            source = os.lstat(path)
        except FileNotFoundError:
            raise StorageError("missing", printable(str(path))) from None  # the caller checks that no engine is using it
        except OSError as exc:
            raise StorageError("storage-failed", f"{path} cannot be looked up ({type(exc).__name__})") from None
        if stat.S_ISLNK(source.st_mode) or (stat.S_ISDIR(source.st_mode) and source.st_uid != os.getuid()):
            raise StorageError(
                "storage-failed",
                "the profile's folder is a link or another user's: it is not protected in place, and nothing was changed",
            )
        if not stat.S_ISDIR(source.st_mode):
            raise StorageError("missing", printable(str(path)))
        # Re-check under the migration lock before recording or renaming anything (#1037, #1471): an engine
        # (including an AI Bridge ProfileTarget, or a confined start, #1561) that started while this protection derived
        # its key or waited for _migration_lock must never have its live profile moved underneath it.
        try:
            pid = profile.Profile(name=path.name, path=path).running_pid(strict=True)
        except OSError:
            raise StorageError(
                "storage-failed",
                f"the engine lock of {printable(path.name)} could not be read; nothing was changed",
            ) from None
        if pid:
            raise profile.ProfileInUse(f"profile '{printable(path.name)}' is open (pid {pid}); close it first")
        with _signals_as_exceptions():
            container = Container(path)
            operation = _start_migration(path, container.root)
            try:
                os.rename(path, staging)
            except BaseException:
                if not os.path.lexists(staging):  # nothing moved: take back the records (#1206 review)
                    _abandon_start(path, container.root)
                raise
            try:
                try:
                    # On disk before the key file is: a power cut must not keep the key file and lose the
                    # rename, which would be the very state this order exists to rule out.
                    _fsync_dir(path.parent)
                    vault.save()
                    container.init(vault)
                    container.mount(vault)
                    _copy_staged(staging, path)  # never through a file system mounted in it since the look (#991)
                    container.unmount()
                except BaseException as exc:
                    _undo(path, staging)
                    if isinstance(exc, VaultError):
                        exc.left_open = False  # a volume its check's clean-up left mounted is gone, undone (#1570)
                    raise
                try:
                    _mark_complete(container.root, operation)
                except BaseException:
                    # Until the receipt is in place (the sync, its temporary file), a stop or a failure is undone at
                    # once, as before (#1206 review), which also clears a new computer-login entry
                    # (vault.profiles.entry_unused). Once it can be visible, only recovery may decide the outcome; one
                    # that cannot be looked up is not taken for none.
                    try:
                        published = _present(container.root / MIGRATED)
                    except StorageError:
                        published = True
                    if not published:
                        _undo(path, staging)
                    raise
                _finish_migration(staging, container.root)
            except BaseException:
                # Whether this request's key file is gone, looked at here, under the migration lock (#974): once it is
                # released, another protection of the profile that waited for it may save its own key file there,
                # which the caller would take for this one and keep a computer-login entry that opens nothing. Any key
                # file there now is this request's: none was there when the lock was taken (above).
                if "generation" in vault.meta:  # set by save() before its first write
                    vault.key_file_gone = container.key_file_gone()
                raise
    finally:
        _release(path, fd)
    return container


# -- a new key for the volume (ADR 0015) ---------------------------------------------------------
#
# P.vault/rekey/ while it runs:
#
#     vault.json(.bak)   the new key file: a new DEK, the methods that could be carried over
#     cipher/            the new volume, made for that DEK (its own gocryptfs master key)
#     old/, new/         where the two volumes are mounted for the copy (old/ read-only)
#     complete           written once the copy is whole, checked and on disk
#
# Before `complete` exists nothing outside rekey/ has changed: an interruption is undone by removing
# rekey/. Once it exists the new volume and key file take the old ones' place, step by step, and an
# interruption is finished from where it stopped. recover_rekey() does either the next time the
# profile is used. The old volume is only ever read, and never deleted before the new one is in place.

REKEY = "rekey"
REKEY_COMPLETE = "complete"
REKEY_MARGIN = 64 * 1024 * 1024  # free space asked for beyond the volume's own size


def _tree_size(root: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(dirpath, name)).st_size
    return total


def rekey_space(box: Container) -> dict:
    """What a new key needs: the volume's size (a second copy exists while it runs) and the free space."""
    box.check_root()  # never another profile's through a link (#952 review, round 2)
    if not box.cipher.is_dir():
        # A new key that was interrupted while its volume took the old one's place, and not settled yet (its state
        # lock refused, say): the volume's size cannot be measured, and a new key could not start (#952, round 3).
        raise StorageError("rekey-unfinished", "the profile's volume is not in place")
    size = _tree_size(box.cipher)
    free = shutil.disk_usage(box.root).free
    return {"size": size, "free": free, "enough": free >= size + REKEY_MARGIN}


def _file_digest(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _listing(root: Path) -> dict[str, tuple]:
    """Every entry under `root` by its relative path: kind, and what must be equal in a copy."""
    out: dict[str, tuple] = {}
    for dirpath, dirs, files in os.walk(root):
        for name in dirs + files:
            full = os.path.join(dirpath, name)
            info = os.lstat(full)
            rel = os.path.relpath(full, root)
            if os.path.islink(full):
                out[rel] = ("link", os.readlink(full))
            elif os.path.isdir(full):
                out[rel] = ("dir",)
            else:
                out[rel] = ("file", info.st_size, _file_digest(full))
    return out


def _copy_checked(source: Path, target: Path) -> None:
    """Copy a volume's files into another and read both back: same names, kinds, sizes and contents.
    `source` and `target` are reached through open handles on the two volumes (/proc/self/fd/N), not
    through their mount points: a volume detached under this process is still the one read and written,
    never the empty directory it was mounted on."""
    if not (source / STATE_DIR / "state.json").is_file():
        # Every volume has its record from its first mount: without it this is not the profile's volume.
        raise StorageError("storage-failed", "the profile's volume is not there to copy")
    for item in source.iterdir():
        dest = target / item.name
        if item.is_dir() and not item.is_symlink():
            shutil.copytree(item, dest, symlinks=True)
        else:
            shutil.copy2(item, dest, follow_symlinks=False)
    original = _listing(source)
    if os.path.join(STATE_DIR, "state.json") not in original or original != _listing(target):
        raise StorageError("copy-mismatch", "the copy into the new volume is not the same as the original")


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _rekey_remove_staging(box: Container) -> None:
    """Take rekey/ away. The marker goes first, durably: what is left half removed is never taken for a
    complete copy. The two mount directories are unmounted first and only ever removed empty: nothing
    here can reach the profile's files through a volume that is still mounted."""
    staging = box.root / REKEY
    if not staging.is_dir():
        return
    if (staging / REKEY_COMPLETE).exists():
        (staging / REKEY_COMPLETE).unlink()
        _fsync_dir(staging)
    for name in ("old", "new"):
        where = staging / name
        if where.is_dir():
            box._unmount_path(where, wait=5.0)
            if Container._is_mounted(where):
                raise StorageError("busy", "a volume is still mounted for a new key")
            os.rmdir(where)  # empty, or this stops here
    # Through handles, never on another mount (_remove_tree, #991): a file system mounted in the new volume's
    # encrypted folder is "busy", kept as it is, and the rest is removed the next time (recover_rekey).
    _remove_tree(staging / "cipher", code="busy")
    for leftover in staging.iterdir():
        leftover.unlink()  # the new key file, its copy, a temporary one
    with contextlib.suppress(FileNotFoundError):
        staging.rmdir()


_cmdline_look_lock = threading.Lock()
_pending_cmdline_read: threading.Thread | None = None


def _read_proc_cmdline_bounded(cmdline: Path, timeout: float | None = None) -> bytes | None:
    """Read /proc/<pid>/cmdline on a daemon thread bounded by `timeout` (#1476).

    At most one blocked read may be pending at a time (as `profile._bounded_look` does): while an earlier read is
    still stuck, retries return None at once without accumulating daemon threads. Returns bytes on success, b"" when
    the process is gone or unreadable (OSError), or None on timeout/pending/thread error so `_volume_in_use()` fails
    safe (treats the volume as in use)."""
    global _pending_cmdline_read
    if timeout is None:
        timeout = profile.LOOK_SECONDS
    with _cmdline_look_lock:
        if _pending_cmdline_read is not None and _pending_cmdline_read.is_alive():
            return None
        _pending_cmdline_read = None
        result: list[bytes] = []

        def read() -> None:
            try:
                result.append(cmdline.read_bytes())
            except OSError:
                result.append(b"")

        try:
            worker = threading.Thread(target=read, daemon=True)
            worker.start()
        except RuntimeError:
            return None
        _pending_cmdline_read = worker
    worker.join(timeout)
    if worker.is_alive():
        return None
    with _cmdline_look_lock:
        if _pending_cmdline_read is worker:
            _pending_cmdline_read = None
    return result[0] if result else None


def _serves_source_via_fuse(entry: Path, sources: set[str]) -> bool:
    """Whether `/proc/<pid>/fd` holds both `/dev/fuse` and an open descriptor on one of `sources` (read via `readlink`
    without taking `mmap_lock`, #1476).

    A real `gocryptfs` daemon serving a mounted or lazily detached volume holds both `/dev/fuse` and a directory fd on
    its cipher directory (updated across rename to `cipher.old`), so this catches a wrapper executing a differently
    named binary without admitting unrelated FUSE daemons like `sshfs`."""
    try:
        fds = os.listdir(entry / "fd")
    except OSError:
        return False
    fd_dir = entry / "fd"
    has_fuse = False
    has_source = False
    for name in fds:
        try:
            target = os.readlink(fd_dir / name)
        except OSError:
            continue
        if target == "/dev/fuse":
            has_fuse = True
        elif target.removesuffix(" (deleted)") in sources:
            has_source = True
        if has_fuse and has_source:
            return True
    return False


def _volume_in_use(box: Container, wait: float = 0.0) -> bool:
    """Whether the profile's volume is mounted anywhere, or still served: at the profile's own directory,
    from its encrypted directory (also under the name it gets while the new one takes its place), or by a
    gocryptfs process that still has that directory (a volume detached with files open is gone from the
    mount table and still written to). `wait`: how long to give a volume that was just unmounted to let go.
    A profile's folder that is a link loop raises UnresolvedFolder at the first look, before any wait (#1071)."""
    paths = (box.cipher, box.root / "cipher.old")
    sources = {str(path) for path in paths} | {str(path.resolve()) for path in paths}  # gocryptfs keeps the path as given
    expected_exes: set[str] = set()
    binary = shutil.which("gocryptfs")
    if binary:
        expected_exes.add(binary)
        with contextlib.suppress(OSError):
            expected_exes.add(os.path.realpath(binary))

    def _is_gocryptfs_candidate(entry: Path) -> bool:
        """Fast path on /proc/<pid>/comm and /proc/<pid>/exe (neither takes mmap_lock, #1476).

        Matches exact comm == 'gocryptfs', an exe link matching the resolved gocryptfs binary (including '(deleted)'
        after upgrade), or falls back to True on an unexpected comm OSError."""
        try:
            if (entry / "comm").read_bytes().rstrip(b"\n") == b"gocryptfs":
                return True
        except OSError as exc:
            # Vanished or another user's process -> skip; unexpected error on a live PID -> bounded cmdline fallback.
            return exc.errno not in (errno.ENOENT, errno.ESRCH, errno.EACCES, errno.EPERM)
        try:
            target = os.readlink(entry / "exe").removesuffix(" (deleted)")
            return target in expected_exes or Path(target).name == "gocryptfs"
        except OSError:
            return False

    def now() -> bool:
        if box.mounted():
            return True
        for line in mountinfo_lines():
            _, _, after = line.partition(b" - ")
            fields = after.split(b" ")
            if len(fields) > 1 and fields[0].startswith(b"fuse") and unescape_mount_field(fields[1]) in sources:
                return True
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            if _serves_source_via_fuse(entry, sources):
                return True
            if not _is_gocryptfs_candidate(entry):
                continue
            raw = _read_proc_cmdline_bounded(entry / "cmdline")
            if raw is None:
                return True  # safe side: a hung candidate may still serve this volume
            if not raw:
                continue  # gone meanwhile, or another user's
            # Read as paths are, as the mount table is: a profile under a name that is not UTF-8 keeps its
            # bytes in `sources`, so a replaced byte here would miss its volume (#926 review, round 3).
            args = os.fsdecode(raw).split("\0")
            if args and Path(args[0]).name == "gocryptfs" and sources.intersection(args[1:]):
                return True
        return False

    deadline = time.monotonic() + wait
    while now():
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.1)
    return False


def _rekey_finish(box: Container) -> None:
    """The new volume and key file take the old ones' place. Every step can be repeated: started again
    after an interruption, it goes on from what it finds. Never while the profile's volume is mounted:
    its encrypted directory is renamed and deleted here."""
    if _volume_in_use(box, wait=5.0):
        raise StorageError("busy", "the profile's volume is mounted; the new key is put in place once it is not")
    staging, old_cipher = box.root / REKEY, box.root / "cipher.old"
    if (staging / "cipher").exists():
        if box.cipher.exists():
            os.rename(box.cipher, old_cipher)
        os.rename(staging / "cipher", box.cipher)
        _fsync_dir(box.root)
    # The copy first, as Vault.save() does: at no point does a key file from before lie next to the new volume
    # as the only one that loads.
    for name in ("vault.json.bak", "vault.json"):
        if (staging / name).exists():
            os.replace(staging / name, box.root / name)
    _fsync_dir(box.root)
    _remove_tree(old_cipher, code="busy")  # never through a file system mounted in it (#991): kept, and "busy"
    _rekey_remove_staging(box)  # the marker first
    _fsync_dir(box.root)


def _rekey_settle(box: Container) -> str | None:
    """Under the profile's state lock: finish ("finished") or undo ("undone") what an interrupted new key
    left; None when there is nothing. Once the marker exists it is only ever finished."""
    staging = box.root / REKEY
    if not staging.exists():
        return None
    if (staging / REKEY_COMPLETE).exists():
        _rekey_finish(box)
        return "finished"
    _rekey_remove_staging(box)
    return "undone"


def recover_rekey(path: Path) -> str | None:
    """Finish or undo a new key that was interrupted (a crash, SIGKILL, power loss). "finished": the copy
    was whole, and the new volume and key file are now in place. "undone": it was not, and the profile is as
    it was before, its unlock methods included. None: nothing to do, one is running now, the profile's volume
    is still mounted, what an undone one left could not be removed yet, or the state lock cannot be had (a lock
    file or a P.vault refused, a file system that does not lock): left for the next time, since every call that
    needs the volume and the key file to match (mount, a change to the unlock methods, a new key) settles it first
    under that lock or fails. A lock or the watcher then still closes an open profile (#952 review, round 2). So is
    a profile's folder that is a link loop when the new key is to be put in place (UnresolvedFolder from
    _volume_in_use): asked at once, not after its 5 s wait, and on every Python, where Python 3.11 and 3.12 raised a
    RuntimeError through every caller and 3.13 put the new key in place through the loop (#1071). The caller's own
    look at P then refuses it ("storage-failed", or `nulavio run`'s "could not check the folder")."""
    box = Container(Path(path))
    if not (box.root / REKEY).exists():
        return None
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(box._state_lock(wait=0))
        except StorageError as exc:
            if exc.code != "busy":  # busy: a new key is being made now
                log.event("vault.rekey-not-settled", code=exc.code)
            return None
        try:
            return box._settle_new_key()
        except UnresolvedFolder as exc:
            log.event("vault.rekey-not-settled", code=exc.code)
            return None  # the profile's folder cannot be resolved: left for the next time
        except StorageError as exc:
            if exc.code == "busy":
                return None  # the profile's volume is still mounted: left for the next time
            raise


def rekey(box: Container, old: Vault, carry) -> Vault:
    """Give a locked profile a new key: a new DEK and a new volume, the files copied and checked, the old
    volume and key file gone. `old`: the profile's vault, unlocked. `carry(new)`: adds to the new vault
    (unlocked, empty) every unlock method that can be made again, and returns what to call if this is
    undone. Returns the new vault, unlocked and saved; the caller locks it.

    Nothing of the profile changes before the copy is whole and checked; from then on the switch is
    finished even if this process dies (recover_rekey), and is never undone: an error after that point is
    "rekey-unfinished". While it runs, the files are readable at P.vault/rekey/old and rekey/new by the
    user's own processes, as during any change to a locked profile.
    """
    with box._state_lock():
        box._settle_new_key()  # what an earlier one left; if it was finished, the key file is no longer `old`
        if not box._same_as_on_disk(old):
            raise StorageError("changed", "the profile's key file changed since it was read; try again")
        if not box.exists():
            raise StorageError("not-encrypted")
        if _volume_in_use(box, wait=5.0):  # a change made a moment ago may still be letting go of the volume
            raise StorageError("unlocked", "lock the profile first")
        staging = box.root / REKEY
        if not rekey_space(box)["enough"]:
            raise StorageError("no-space", "not enough free space for a second copy of the profile")
        undo = lambda: None  # noqa: E731
        fds: list[int] = []
        new = None
        with _signals_as_exceptions():
            try:
                staging.mkdir(mode=0o700)
                new = Vault.create(staging / "vault.json", old.profile_id)
                for field in ("created", "policy"):
                    if field in old.meta:
                        new.meta[field] = json.loads(json.dumps(old.meta[field]))
                new.meta["generation"] = int(old.meta.get("generation", 0))  # save() makes it the next one
                undo = carry(new) or undo
                new.save()
                for name in ("cipher", "old", "new"):
                    (staging / name).mkdir(mode=0o700)
                box._gocryptfs(["-init", "-q", "-xchacha", "-scryptn", "10", str(staging / "cipher")], storage_password(new))
                # -idle: should this process die here, gocryptfs unmounts by itself a minute later.
                box._gocryptfs(
                    ["-q", "-nosyslog", "-ro", "-idle", "1m", str(box.cipher), str(staging / "old")], storage_password(old)
                )
                box._gocryptfs(
                    ["-q", "-nosyslog", "-idle", "1m", str(staging / "cipher"), str(staging / "new")], storage_password(new)
                )
                for name in ("old", "new"):
                    fds.append(os.open(staging / name, os.O_RDONLY | os.O_DIRECTORY))
                    if os.fstat(fds[-1]).st_dev == os.stat(staging).st_dev:
                        raise StorageError("storage-failed", "the volume is not mounted")
                # A rolled-back key file is refused here as it is at unlock.
                state_dir = os.open(STATE_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fds[0])
                try:
                    Container._refuse_older(old, state_dir)
                finally:
                    os.close(state_dir)
                # Through the handles, not the mount points: what is copied and compared is the two volumes.
                _copy_checked(Path(f"/proc/self/fd/{fds[0]}"), Path(f"/proc/self/fd/{fds[1]}"))
                box._check_state(new, fds[1])  # the new key file's generation, recorded in the new volume
                for fd in fds:
                    os.close(fd)
                fds.clear()
                for name in ("old", "new"):
                    box._unmount_path(staging / name)
                    os.rmdir(staging / name)
                _mark_complete_at(staging / REKEY_COMPLETE)
            except BaseException as exc:
                if new is not None:
                    new.lock()  # the new key leaves this process's memory on every way out but the last line
                for fd in fds:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                if (staging / REKEY_COMPLETE).exists():
                    # The copy is whole and marked: from here it is only finished, by the next use of the
                    # profile if not by this process. The new keyring key and the new volume stay.
                    if isinstance(exc, (OSError, StorageError)):
                        raise StorageError("rekey-unfinished", type(exc).__name__) from None
                    raise
                with contextlib.suppress(Exception):
                    undo()
                with contextlib.suppress(StorageError, subprocess.SubprocessError, OSError):
                    _rekey_remove_staging(box)  # what cannot be removed now is removed the next time (recover_rekey)
                if isinstance(exc, (*RECORD_ERRORS, shutil.Error)):
                    raise StorageError("storage-failed", type(exc).__name__) from None
                raise
            try:
                _rekey_finish(box)
            except BaseException as exc:
                new.lock()
                if isinstance(exc, (OSError, StorageError, subprocess.SubprocessError)):
                    raise StorageError("rekey-unfinished", getattr(exc, "code", type(exc).__name__)) from None
                raise
        new.path = box.vault_path
        return new


def _mark_complete_at(marker: Path) -> None:
    """The copy is whole: on disk first, then the marker, durably. After this the new key is finished, never undone."""
    os.sync()
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_dir(marker.parent)
