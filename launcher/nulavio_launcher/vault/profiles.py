"""Encrypted launcher profiles: a Nulavio profile whose directory is a Vault container.

Unlocking needs a method that releases the DEK (password, recovery code, OS
keyring); it mounts the volume. Locking ends the engine instance first and
unmounts. `nulavio run` on a locked profile unlocks, runs the engine, and
locks again when the engine exits.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import os
import signal
import stat
import struct
import sys
import time
from pathlib import Path

from .. import log, profile
from . import storage
from .core import RECOVERY_KDF, Vault, VaultError, printable
from .providers import Keyring, add_os_keyring, take_back, unlock_os_keyring
from .storage import Container, recover_interrupted, recover_rekey


# How long the watcher waits for an engine to take the profile, and how long it and "lock on exit" wait for a lock they
# cannot read before they go on as for no engine (#1054).
AUTOLOCK_GRACE = 120.0

# What a person reads when protecting a profile was cut short (a kill, a power cut) and the next use
# of the profile settled it (storage.recover_interrupted).
RECOVERED = {
    "finished": (
        "protecting profile '{name}' was interrupted after its files were encrypted: "
        "it is finished now, and the profile is protected"
    ),
    "undone": (
        "protecting profile '{name}' was interrupted before its files were encrypted: "
        "it is back as it was, not protected; protect it again"
    ),
}


def _refuse_profile_link(prof: profile.Profile) -> None:
    """Refuse a symbolic link at the profile's own folder P before any mount-table lookup, unmount, or engine signal
    (#1459): otherwise resolved_folder() follows the link and takes whatever is mounted where it leads for this
    profile's volume. A missing P is left to the caller (plain/already-locked); any other lstat error fails closed."""
    try:
        st = os.lstat(prof.path)
    except FileNotFoundError:
        return
    except OSError as exc:
        if exc.errno == errno.ENOTCONN:
            return  # dead FUSE mount at P (not a link): lock still unmounts it
        raise storage.StorageError(
            "storage-failed",
            f"profile folder '{printable(prof.name)}' cannot be looked up ({type(exc).__name__})",
        ) from None
    if stat.S_ISLNK(st.st_mode):
        raise storage.StorageError(
            "storage-failed",
            f"profile folder '{printable(prof.name)}' is a link; nothing was unmounted or changed",
        )


def _container(prof: profile.Profile, *, closing: bool = False) -> tuple[Container, bool]:
    """Return `(box, vault_folder_refused)` from a single check of P.vault (#1465).

    Every launcher path that touches a protected profile comes here first, and P.vault is checked before anything
    in it is looked for. Put back with a broader mode (0644: nothing in it can be looked up by name), it is made
    0700. A link (one that leads nowhere too), not a folder or another user's is refused ("storage-failed"): a
    broken restore, never a profile that is not protected, whose files `nulavio run` would write (#954). A missing
    one is a plain profile. Only `closing` (a lock request, the watcher) goes on past a refusal, so that an open
    profile is still closed (#952 review, round 3), and nothing in the refused P.vault is looked at then, also when
    it is refused only at recover_interrupted()'s own look, after this one passed (#973). Returning `refused=True`
    carries that one look into lock() and autolock() so a P.vault link that goes away mid-lock still keeps #1111's
    other-file-system guard (#1465).

    `closing` looks at the stack at P first, as the lock's own look before it reads the engine's lock does (#1496,
    the maintainer's decision, item 1; _covered()): when that look refuses P (reached through a file system mounted
    over a folder above it), nothing is settled or repaired (an interrupted protection, a new key, the bare folder's
    mode, a maintenance mount), as with P.vault refused, since each would read the engine's lock P/lock through that
    file system or make its P read-only. The lock and the watcher then go on to their own looks, in the order they
    had: "not-encrypted" for a plain profile first, then the lock's refusal; the watcher stops there too, or, with
    nothing mounted at P, as already locked."""
    try:
        Container(prof.path).check_root()
    except storage.UnsafeVaultPath as exc:
        if not closing:
            raise
        log.event("vault.folder-refused", profile=prof.name, code=exc.code)
        # Nothing is settled or repaired through it (an interrupted protection or new key, the bare folder's mode,
        # a maintenance mount): each would look through the link, and a failure there would stop the lock before
        # the unmount. The unmount makes the bare folder read-only itself (#964 review).
        return Container(prof.path), True
    if closing and _covered(Container(prof.path)):
        log.event("vault.closing-not-settled", profile=prof.name)
        return Container(prof.path), False
    removed: list[dict[str, str]] = []
    try:
        # A staged folder while another process holds the protection's lock (#1191): every call but `closing` waits a
        # moment for it, then refuses ("migrating") below, so `nulavio run`, the helper's `status` and `unlock` start or
        # open nothing on a P that a protection is still copying into or another call is about to undo. A lock request
        # and the watcher do not wait, and go on as they did.
        outcome = recover_interrupted(prof.path, removed=removed, wait=0.0 if closing else storage.MIGRATION_WAIT)
    except (storage.UnsafeVaultPath, storage.UnsafeStaging, storage.EngineOnProfile, storage.MigrationRunning) as exc:
        # P.vault refused while a protection's copy is left: the copy stays as it is until P.vault is put right.
        # Or what is at P.plaintext-migrating is not a protection's copy (a file, a link, another user's folder; #1032),
        # and the undo would put it where P is: P and the entry stay as they are. With another file system at P, that
        # refusal is the undo's "storage-failed" instead, which nothing goes on past (#1068 review, round 1).
        # Or an engine has the profile open, or its lock cannot be read (#1033, #1043 review), and the undo would
        # delete what it uses: the copy stays until it is gone. Only `closing` (a lock request, the watcher) goes on,
        # so that an open profile is still closed (#952 review, round 3). Every other call refuses: is_encrypted()
        # going on would read the profile as plain and empty, with the person's files left in staging (#952 review,
        # round 4).
        if not closing:
            raise
        log.event("vault.migration-not-settled", profile=prof.name, code=exc.code)
        if isinstance(exc, storage.UnsafeVaultPath):
            # P.vault refused at this second look (replaced after the first one passed; its check_root() is the only
            # UnsafeVaultPath that reaches here): from here on as at the first refusal. No new key is settled and no
            # bare folder repaired through it; on Python 3.11 to 13 that look raised and stopped the lock before
            # the unmount (#973). A copy or an engine refused (UnsafeStaging, EngineOnProfile) leaves P.vault as
            # checked, and the new key is still settled.
            return Container(prof.path), True
        outcome = None
    if outcome:
        log.event("vault.migration-recovered", profile=prof.name, outcome=outcome)
        # Never stdout: a helper's protocol. The name in one line (#1070).
        print("nulavio: " + RECOVERED[outcome].format(name=printable(prof.name)), file=sys.stderr)
        _take_back_removed(prof, removed)
    outcome = recover_rekey(prof.path)
    if outcome:
        log.event("vault.rekey-recovered", profile=prof.name, outcome=outcome)
    box = Container(prof.path)
    box.secure_if_locked()
    return box, False


def container(prof: profile.Profile, *, closing: bool = False) -> Container:
    return _container(prof, closing=closing)[0]


def is_encrypted(prof: profile.Profile) -> bool:
    return container(prof).vault_path.exists()


def create(name: str, *, password: str | None, keyring: Keyring | None = None, provider: str = "builtin",
           kdf: dict | None = None, recovery_kdf: dict | None = None) -> tuple[profile.Profile, str]:  # fmt: skip
    """A new encrypted profile. Returns (profile, recovery code); the code is shown once."""
    if not password and keyring is None:
        raise VaultError("no-method", "choose a password, the OS keyring, or both")
    prof = profile.get(name)
    box = container(prof)
    if prof.path.exists() or box.root.exists():
        raise profile.ProfileError(f"profile '{name}' already exists")
    from .. import paths

    paths.ensure_private_dir(paths.profiles_root())
    box.root.mkdir(mode=0o700)
    vault = Vault.create(box.vault_path)
    made = None
    try:
        if password:
            vault.add_password(password, kdf)
        if keyring is not None:
            made = add_os_keyring(vault, keyring, label="computer login")
        code = vault.add_recovery_code(recovery_kdf or RECOVERY_KDF)
        vault.save()
        box.init(vault)
        box.mount(vault)
        profile.create(name, provider=provider, inside_container=True)
        box.unmount()
    except BaseException as exc:
        try:
            box.destroy()
        finally:
            # The computer login's key, stored before the failure, opens nothing once no key file holds its envelope:
            # taken back then, or logged as vault.keyring-left (#1323). A clean-up that left the key file keeps it.
            if made is not None and entry_unused(box, vault):
                take_back(keyring, made.data["attributes"])
        if isinstance(exc, VaultError):
            exc.left_open = False  # a volume its check's clean-up left mounted is gone with the profile (#1570)
        raise
    finally:
        vault.lock()
    log.event("vault.create", profile=name, methods=[e.method for e in vault.envelopes()])
    return prof, code


def entry_unused(box: Container, vault: Vault) -> bool:
    """Whether a new protected profile or a protection that failed left nothing its computer-login entry opens (#964
    review, rounds 1 and 2; #1323). Its key file never saved (refused, another request's key file there, no method):
    nothing, and nothing on disk is looked at. Saved: create()'s clean-up and encrypt_existing()'s undo remove it, so
    the entry goes only when neither vault.json nor its .bak is there (Container.key_file_gone(): a refused P.vault, a
    key file there in any form, or a look-up that fails for any other reason than "not there" keeps the entry).

    A protection's own look, made by encrypt_existing() under the migration lock (Vault.key_file_gone), decides when
    there is one (#974): once the lock is released, another protection of the profile that waited for it may have
    saved its own key file, which a look from here would take for this one's, keeping an entry that opens nothing."""
    if "generation" not in vault.meta:  # set by save() before its first write
        return True
    if vault.key_file_gone is not None:
        return vault.key_file_gone
    return box.key_file_gone()


def _used_elsewhere(prof: profile.Profile) -> list[dict[str, str]] | None:
    """The computer-login entries that the saved key files of the profiles beside `prof` name (each `.vault` folder in
    its parent and in the profiles folder: vault.json, its .bak, and a new key's staged ones under rekey/), or None
    when one of them, or a folder, cannot be read: what it names is not known (#974)."""
    from .. import paths

    used: list[dict[str, str]] = []
    folders = {prof.path.parent}
    with contextlib.suppress(OSError):
        folders.add(paths.profiles_root())
    for folder in folders:
        try:
            with os.scandir(folder) as entries:
                roots = [Path(entry.path) for entry in entries if entry.name.endswith(".vault")]
        except FileNotFoundError:
            continue
        except OSError:
            return None
        for root in roots:
            if root == Container(prof.path).root:
                continue
            for saved in ("vault.json", "vault.json.bak", f"{storage.REKEY}/vault.json", f"{storage.REKEY}/vault.json.bak"):
                try:
                    used += storage.keyring_attributes_in(root / saved)
                except ValueError:
                    return None
    return used


def _take_back_removed(prof: profile.Profile, removed: list[dict[str, str]]) -> None:
    """After an interrupted protection was undone (recover_interrupted() returned "undone"): the computer-login
    entries its removed key file named open nothing, and go (#974). An entry that a saved key file of another profile
    names (its key file copied there, say) stays: it may open that profile. When one of those key files cannot be
    read, every entry stays, logged as vault.keyring-left with code "in-use-unknown" and its nulavio-envelope (a
    random id, no secret). One the keyring keeps is logged by take_back(). Once the migration lock is released, so
    that the keyring, which may prompt, never holds it."""
    if not removed:
        return
    used = _used_elsewhere(prof)
    if used is None:
        for attributes in removed:
            log.event("vault.keyring-left", code="in-use-unknown", envelope=attributes.get("nulavio-envelope"))
        return
    from .cli import keyring  # the same Secret Service access as every other computer-login change

    store = keyring()
    for attributes in removed:
        if attributes not in used:
            take_back(store, attributes)


def unlock(prof: profile.Profile, *, password: str | None = None, recovery_code: str | None = None,
           keyring: Keyring | None = None, idle_minutes: int | None = None) -> Vault:  # fmt: skip
    """Release the DEK with one method and mount the profile. The caller locks the returned vault."""
    box = container(prof)
    vault = box.load_vault()
    if password is not None:
        vault.unlock_password(password)
    elif recovery_code is not None:
        vault.unlock_recovery_code(recovery_code)
    elif keyring is not None:
        unlock_os_keyring(vault, keyring)
    else:
        raise VaultError("no-method")
    if vault.tampered:
        vault.lock()
        raise VaultError("metadata-tampered", "the profile's key file was changed outside Nulavio")
    try:
        vault.found_open = box.mount(vault, idle_minutes) is False  # only an explicit "found it open" (#793)
    except BaseException:  # whatever stopped it: the key does not stay in memory
        vault.lock()
        raise
    log.event("vault.unlock", profile=prof.name, method="password" if password is not None else
              "recovery-code" if recovery_code is not None else "os-keyring")  # fmt: skip
    return vault


def lock(prof: profile.Profile, *, force: bool = False, wait: float = 30.0, after_exit: bool = False) -> None:
    """End the profile's engine instance (only with force) and unmount. A plain profile (no P.vault) has nothing
    to lock: this raises "not-encrypted" and unmounts nothing, whatever is mounted at its folder (#970).

    `after_exit`: the engine has just exited (supervised run); give its helper
    processes time to close files, then detach the volume regardless. An engine's lock in the profile that cannot be
    read holds that back for one more grace period at most (_Engine, #1054).
    """
    _refuse_profile_link(prof)
    box, refused = _container(prof, closing=True)
    # Carry _container()'s refusal (#1465) AND still refuse if P.vault became unsafe right after _container():
    # either observation keeps #1111's other-file-system guard active.
    refused = refused or _refused(box)
    try:
        # Strict reads of the mount table, here and in the unmount below: one that cannot be read (ENOMEM) is not
        # taken for nothing mounted, which did nothing and told the caller the profile was locked while its volume
        # stayed open (#1050), nor for no volume at a P.vault that is gone, which said the profile was not protected
        # (#1050 review). When _container() already refused P.vault, that one look keeps it refused even if the link
        # goes away before the next check (#1465).
        plain = False if refused else _plain(box, strict=True)
        mounted = not plain and not refused and box.mounted(strict=True)
    except (OSError, RuntimeError) as exc:  # RuntimeError: P a link loop (storage.UnresolvedFolder, #1109)
        raise storage.mount_check_failed(printable(prof.name), exc) from None
    if plain:
        raise VaultError("not-encrypted", f"profile '{printable(prof.name)}' is not protected: there is nothing to lock")
    # One handle on P for the look at the stack there and every read of the engine's lock after it (#1496, the
    # maintainer's decision, item 2): the lock, the marks that decide a signal and the bare folder's repair go
    # through the handle whose mount was checked, never by P's path again, so a folder put at P or a file system
    # mounted over a folder above P after the look is never what is read or signalled, nor, on the bare route, made
    # read-only (the state lock's own repair by path is left out there, #1496 review). Nothing at P (gone, or a link
    # put there since) is no engine's lock to read (item 3). The unmount that follows on the mounted route goes by
    # P's path, as fusermount does, and so does the repair at its end (residual-risks.md, R95).
    held = _hold_folder_or_refuse(box, prof)
    try:
        if refused:
            # P.vault refused (a link, one that leads nowhere too): by the mount table's type field alone, as #1017
            # decides everywhere else (#1111, option 2). The mount visible at P, the one an unmount there takes, is
            # unmounted when it is a gocryptfs volume, alone or over another file system, which then stays mounted;
            # with anything else visible there (SSHFS alone or over the volume) the lock refuses and unmounts nothing.
            # Asked again before every unmount attempt and the detach below: the stack may change while the lock waits
            # for the engine to end (#1127 review). Outside the `try` above: OtherFileSystem is a RuntimeError too.
            mounted = _volume_visible_or_refuse(box, prof, handle=held)
        if not mounted:
            # Nothing mounted at P, so an engine with its lock there runs on the bare folder, writing its profile in
            # the clear: one started on P while a protection stopped between making it writable for fusermount and the
            # mount had left it so (#1033, #1054). Its lock is read as for an open profile (Profile.running_pid), and
            # the profile is not said to be locked then: refused with a code of its own, or, with `force`, that engine
            # is stopped as an open profile's is and the folder made read-only (#1073). No engine there: locked, as
            # before. Never read through a file system mounted over a folder above P (#1496), which may have a P of
            # its own with a lock in it: refused first, then read through the held handle.
            if held is None:
                return
            _bare_folder_or_refuse(box, prof, held)
            pid = prof.running_pid(folder=held)
            if not pid:
                return
            if not force:
                log.event("vault.lock-bare-folder-in-use", profile=prof.name)
                raise EngineOnBareFolder(prof.name, pid)
            pid = _stop_engine(prof, pid, wait=wait, folder=held)
            # A repair, as the end of an unmount makes it (#1054): through the held handle on P, and only with
            # nothing mounted there and no engine on it any more.
            with contextlib.suppress(OSError, RuntimeError, ValueError, storage.StorageError):
                box._lock_bare_unless_busy(wait=storage.UNMOUNT_LOCK_WAIT, handle=held)
            log.event("vault.lock", profile=prof.name, forced=bool(pid), bare=True)
            return
        if not refused:
            # The engine's lock is read through P, and with `force` its engine signalled: never through a file system
            # mounted over a folder above P, which hides the volume whose row is at P (#992). With P.vault refused,
            # _volume_visible_or_refuse() above has looked already, with the same handle. `mounted` was read by P's
            # path before the handle was taken: a volume gone since leaves no row at P for the look to compare with
            # what the handle reaches, so the bare folder's rule applies then too (#1496 review), and a cover mounted
            # meanwhile is refused as on the bare route.
            # A held open of P that found nothing gives no handle to look by: the parent half of the bare folder's
            # rule applies then, as _covered() applies it, since the unmount below and the repair at its end go by
            # P's path (#1496, fix check).
            if held is not None:
                _bare_folder_or_refuse(box, prof, held)
            else:
                _look_or_refuse(box, prof)
                _parent_cover_or_refuse(box, prof)
        pid = prof.running_pid(folder=held) if held is not None else None
        if pid:
            if not force:
                raise profile.ProfileInUse(f"profile '{printable(prof.name)}' is open (pid {pid}); close it or use --force")
            pid = _stop_engine(prof, pid, wait=wait, folder=held)
    finally:
        if held is not None:
            os.close(held)  # before the unmount, which a handle on the volume's root would keep busy

    guard = _other_file_system_guard(box, prof) if refused else None
    if after_exit:
        engine = _Engine(prof, box, grace=AUTOLOCK_GRACE)
        budget = 60.0
        outcome, spent = _unmount_unless_taken(box, prof, engine, wait=budget, strict=True, guard=guard)
        while outcome == "unreadable":  # an engine's lock that cannot be read: one more grace period (#1054)
            # Then the unmount goes on with what was left of its time for files still held open, not a new 60 s
            # (#1076 review): the volume stays decrypted for the grace period at most beyond that time.
            budget = max(0.0, budget - spent)
            time.sleep(0.5)
            try:
                mounted = _volume_left(box)  # strict, as every look of a lock (#1050); the volume, not anything (#1101)
            except (OSError, RuntimeError) as exc:
                # The volume may be gone by then (unmounted by hand) and the state lock is not held here, so nothing
                # else repairs its bare folder: the same guarded repair as below first, which checks through its
                # handle that nothing is mounted there, and then the error (#1076 review, round 3).
                with contextlib.suppress(OSError, RuntimeError, ValueError, storage.StorageError):
                    box._lock_bare_unless_busy(wait=storage.UNMOUNT_LOCK_WAIT)
                raise storage.mount_check_failed(printable(prof.name), exc) from None
            if not mounted:
                # Unmounted meanwhile (`nulavio vault lock`, or by hand): the bare folder is still made read-only, as
                # the end of an unmount makes it (#1076 review, round 2). Another file system alone at P by then is not
                # this profile's and stays mounted: the profile is locked (#1101); the repair changes nothing under it.
                box._lock_bare_unless_busy(wait=storage.UNMOUNT_LOCK_WAIT)
                outcome = "locked"
                break
            outcome, spent = _unmount_unless_taken(box, prof, engine, wait=budget, strict=True, guard=guard)
        if outcome == "taken":
            raise profile.ProfileInUse(
                f"profile '{printable(prof.name)}' was opened again while it was being locked; it stays unlocked"
            )
        if outcome == "busy":
            raise storage.StorageError("busy", "another change to this profile is in progress")
    else:
        box.unmount(strict=True, unless=guard)
    log.event("vault.lock", profile=prof.name, forced=bool(pid))


def _stop_engine(prof: profile.Profile, pid: int, *, wait: float, folder: int | None = None) -> int | None:
    """`force`: end the engine `pid` (from running_pid()) that has the profile, and wait `wait` seconds at most for it to
    be gone. Returns the PID signalled, or None when no engine had the profile any more at a second look.

    Signalled only when the engine's two marks name it, the `.parentlock` holder and the `+` link the engine writes
    with its own PID, and /proc does not show a later process that got a crashed engine's PID (Profile.may_signal).
    Anything else (another tool that took a lock of the engine's shape over a crash's link, with that PID or another,
    or an engine starting, before it replaces that link) is left alone (#1142 review, rounds 2 and 3). The engine
    removes its link before it lets its lock go, so a look in between sees a holder and no link: the profile is looked
    at once more, and one no engine has any more is locked (round 3).

    `folder`: the handle on P that the lock's look checked and running_pid() read through: every read here goes
    through it too, never by P's path (#1496)."""
    if not prof.may_signal(pid, folder=folder):
        pid = prof.running_pid(folder=folder)
        if pid and not prof.may_signal(pid, folder=folder):
            raise profile.ProfileInUse(
                f"profile '{printable(prof.name)}' is held by pid {pid}, which is not the engine its lock link names; it was "
                "not signalled: close it, or try again in a moment"
            )
    if pid:
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + wait
        while prof.running_pid(folder=folder) and time.monotonic() < deadline:
            time.sleep(0.3)
        if prof.running_pid(folder=folder):
            raise profile.ProfileInUse(f"profile '{printable(prof.name)}' did not close in {wait:.0f} s")
    return pid


class EngineOnBareFolder(storage.StorageError):
    """A lock request on a protected profile with nothing mounted at its folder P while an engine runs on that bare
    folder (#1073): its files are not decrypted, but that engine writes its profile in P in the clear, so the profile is
    not said to be locked. "bare-folder-in-use", a code of its own: "in-use" says the profile is open, and the
    profile reads as locked everywhere else (`status`). `--force` stops that engine instead (lock())."""

    def __init__(self, name: str, pid: int):
        super().__init__(
            "bare-folder-in-use",
            f"profile '{printable(name)}' is not unlocked, but an engine (pid {pid}) has its folder open without its "
            "protection and writes there in the clear; it was not locked",
        )
        self.pid = pid


class OtherFileSystem(storage.StorageError):
    """A lock request on a profile whose P.vault is refused, with a file system other than a gocryptfs volume visible
    at its folder, its top mount (#1111): "storage-failed", and the message names that file system, the one an unmount
    at the folder takes, so that the user can unmount it themselves. `nulavio vault lock` prints this message, not the
    code's usual line."""

    def __init__(self, name: str, root: str, types: list[str], *, over: bool = False):
        # `over`: that file system covers another mount at the folder (the volume, say); alone, it is just mounted there
        where = "mounted on top at its folder" if over else "mounted at its folder"
        super().__init__(
            "storage-failed",
            f"profile '{printable(name)}': its encrypted folder {printable(root)} is refused, and another file system "
            f"({', '.join(types)}) is {where}; nothing was unmounted. Unmount it yourself, then lock again",
        )
        self.types = types


class HiddenVolume(OtherFileSystem):
    """A lock request or the watcher, on a profile whose folder P a path lookup reaches through another file system,
    one mounted over a folder above P (#992, #1496): "storage-failed", as OtherFileSystem, naming the file system the
    lookup reaches. The engine's lock is read through P and an unmount runs at P, so the lock would have read, and with
    --force signalled, the engine of whatever profile that file system has there, or run fusermount on it; from the
    refusal on it reads nothing at P, signals nothing and unmounts nothing. Raised before the engine's lock is read by
    the lock or the watcher, with P.vault refused or not (#1496): the volume's row at P while the lookup reaches none
    of the rows there (_refuse_hidden), a mount at P inside such a file system over the volume (MountLook.hidden()),
    and, with nothing mounted at P, a folder P that may not be the profile's own (_bare_folder_or_refuse, `bare`: its
    words give no step to take by hand, as that state can be a protection that stopped before its mount, and do not
    say that nothing was read at P: _container() settles and repairs nothing when its own look, made first, refuses P
    (#1496, item 1), but a file system mounted between that look and the settling is read through, R95). The lock
    and the watcher read the engine's lock, after their look, through the handle that look went by (#1496, item 2)."""

    def __init__(self, name: str, types: list[str], *, bare: bool = False):
        if bare:
            said = (
                f"profile '{printable(name)}': nothing is mounted at its folder, and its folder is reached through another "
                f"file system ({', '.join(types)}) mounted above it, so it may not be the profile's own folder; no engine "
                "was signalled, and the profile was not said to be locked"
            )
        else:
            said = (
                f"profile '{printable(name)}': its folder is hidden by another file system ({', '.join(types)}) mounted "
                "over a folder above it; nothing was unmounted and no engine was signalled. Unmount it yourself, then "
                "lock again"
            )
        storage.StorageError.__init__(self, "storage-failed", said)
        self.types = types


def _refuse_hidden(prof: profile.Profile, look: storage.MountLook) -> None:
    """Raise HiddenVolume when something is mounted at P and a handle on P reaches a mount that is none of the rows
    there (MountLook.hidden(), #992), or one mounted at P inside a file system mounted over a folder above P, which
    hides another row there (#1496): a peer of the volume at P, as a shared mount tree makes under a folder above P
    bind-mounted over itself, is one of them, and not refused. A handle that could not be taken, or whose mount could
    not be read (P gone, or a link put at P since it was resolved: the handle follows none), is not refused here by the
    first rule: what a lock does at P then is what it did before. A volume whose daemon is gone is not hidden either:
    the handle on P opens (O_PATH reads nothing through it, so no ENOTCONN) and its mount is the volume's row."""
    if look.hidden():
        types = [_mount_type(look.reached_kind)] if look.reached_kind else ["?"]
        log.event("vault.lock-other-mount", profile=prof.name, types=types)
        raise HiddenVolume(prof.name, types)


def _hold_folder(box: Container) -> int | None:
    """An O_PATH handle on P (it opens nothing in the file system it reaches, so a volume whose daemon is gone gives
    one too), for a look at the stack at P and the reads of the engine's lock after it (#1496); None when nothing is
    there (ENOENT, or ENOTDIR: a link put at P since, which O_NOFOLLOW does not follow). Any other error raises."""
    try:
        return os.open(box.mountpoint, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _hold_folder_or_refuse(box: Container, prof: profile.Profile) -> int | None:
    """_hold_folder() for a lock: a handle that cannot be taken for another reason (no permission) is a failed look,
    "storage-failed", never a read of the engine's lock by P's path instead (#1496)."""
    try:
        return _hold_folder(box)
    except OSError as exc:
        raise storage.mount_check_failed(printable(prof.name), exc) from None


def _covered(box: Container) -> bool:
    """closing (_container): whether the look a lock makes before it reads the engine's lock would refuse P, made
    before anything is settled or repaired (#1496, item 1): with something mounted at P, a handle on P that reaches a
    mount hidden by a file system mounted over a folder above P (MountLook.hidden()); with nothing, the bare folder's
    rule (_bare_cover). Only a look that refuses counts: one that cannot be made (a table that cannot be read, a link
    loop) goes on as before, to the settling's own strict looks, which refuse what they
    cannot read ("storage-failed"); taking it for refused would skip the refusal of what an interrupted protection left
    beside P, and the lock's next looks, if the table reads again by then, would unmount the user's file system at P
    (#1068 review, round 2).

    A held open of P that finds nothing (ENOENT, ENOTDIR) or fails (EACCES, EIO) is not taken for "not covered" (#1496
    review): a FUSE program of the user's can give that answer to that one lookup and show a P afterwards, since FUSE
    keeps no error answer, and the settling would then read its P/lock and make its P read-only. The parent half of the
    bare folder's rule (_user_fuse_above) still applies then: a FUSE file system of the user's that a handle on P's
    parent reaches, or one mounted at P's parent, is a cover, and so is a handle on P's parent that cannot be taken or
    whose mount cannot be read, as the bare folder's rule refuses it. What it costs: a lock request or the watcher
    then settles nothing for a profile inside such a file system (an interrupted protection, a new key); other
    launcher calls still do (residual-risks.md, R95)."""
    try:
        held = _hold_folder(box)
    except OSError:
        held = None
    if held is None:
        try:
            above = _parent_look(box)
            return above.reached is None or _user_fuse_above(above) is not None
        except (OSError, RuntimeError):  # a table that cannot be read: not a refusal, as above (#1068 review, round 2)
            return False
    try:
        look = box._look_at_mountpoint(strict_table=True, handle=held)
        return look.hidden() if look.rows else _bare_cover(box, look) is not None
    except (OSError, RuntimeError):  # RuntimeError: a link loop (storage.UnresolvedFolder, #1109)
        return False
    finally:
        os.close(held)


def _look_or_refuse(box: Container, prof: profile.Profile, *, handle: int | None = None) -> storage.MountLook:
    """A strict look at P for a lock (#1050), refused when P's volume is hidden by a mount above it (#992). `handle`:
    the caller's handle on P, which the engine's lock is then read through (#1496)."""
    try:
        look = box._look_at_mountpoint(strict_table=True, handle=handle)
    except (OSError, RuntimeError) as exc:  # RuntimeError: P a link loop (storage.UnresolvedFolder, #1109)
        raise storage.mount_check_failed(printable(prof.name), exc) from None
    _refuse_hidden(prof, look)
    return look


def _bare_folder_or_refuse(box: Container, prof: profile.Profile, held: int) -> None:
    """With nothing mounted at P, before a lock reads the engine's lock on the bare folder (#1073): raise HiddenVolume
    (`bare`) when P may be reached through a file system mounted over a folder above it (#1496). With no row at P there
    is nothing to compare with the mount a handle on P reaches (#992), and a cover may be at any height above P, chosen
    by whoever mounts it (#1496 review). So it goes by what that mount is, read from the table and a handle's mount id
    and nothing through it (Container._look_at_mountpoint, at P and at P's parent): a FUSE file system mounted by this
    user (storage.user_fuse()), in the launcher's mount namespace the usual cover the user's own processes can make
    (TB6), is refused when a handle on P reaches it or it is mounted at P's parent folder (visible there or under
    another file system); so are a handle on P on another mount than a handle on P's parent and a mount id that cannot
    be read for either. Any other file system P is on (one mounted at the profiles folder itself, a FUSE one of root's)
    is P's own, as before. What it costs and what it does not see: a protected profile whose folder is inside a FUSE
    file system of the user's is refused on this route too, and a cover that is not FUSE (tmpfs, a bind mount: made by
    root, through an fstab `user` entry or a setuid mount helper, or inside a user namespace the launcher runs in) is
    not told from the file system P is on (residual-risks.md, R95). `held` is the lock's handle on P (lock(),
    _hold_folder): the look goes by it, and the engine's lock is then read through it, never by P's path (#1496,
    item 2), so what is read is the folder this look checked; nothing at P is no engine's lock, and the lock does
    not come here then. The table read strictly, as every look of a lock (#1050). Something mounted at P since the
    lock's own look is refused as _look_or_refuse() would refuse it. The mounted route's look comes here too (#1496
    review): it took that route from a read by P's path before its handle, and a volume gone since leaves no row at P,
    as on this route."""
    try:
        look = box._look_at_mountpoint(strict_table=True, handle=held)
        kind = None if look.rows else _bare_cover(box, look)
    except (OSError, RuntimeError) as exc:  # RuntimeError: a link loop (storage.UnresolvedFolder, #1109)
        raise storage.mount_check_failed(printable(prof.name), exc) from None
    if look.rows:
        _refuse_hidden(prof, look)
        return
    if kind is not None:
        types = [_mount_type(kind)] if kind != b"?" else ["?"]
        log.event("vault.lock-other-mount", profile=prof.name, types=types, bare=True)
        raise HiddenVolume(prof.name, types, bare=True)


def _parent_cover_or_refuse(box: Container, prof: profile.Profile) -> None:
    """With no handle on P (a held open of P that found nothing), the parent half of the bare folder's rule for a lock:
    raise HiddenVolume (`bare`) when a handle on P's parent reaches a FUSE file system of the user's, one is mounted at
    P's parent, or that handle cannot be taken or its mount read (_user_fuse_above, as _covered() decides). The table
    read strictly, as every look of a lock (#1050)."""
    try:
        above = _parent_look(box)
        kind = b"?" if above.reached is None else _user_fuse_above(above)
    except (OSError, RuntimeError) as exc:  # RuntimeError: a link loop (storage.UnresolvedFolder, #1109)
        raise storage.mount_check_failed(printable(prof.name), exc) from None
    if kind is not None:
        types = [_mount_type(kind)] if kind != b"?" else ["?"]
        log.event("vault.lock-other-mount", profile=prof.name, types=types, bare=True)
        raise HiddenVolume(prof.name, types, bare=True)


def _bare_cover(box: Container, look: storage.MountLook) -> bytes | None:
    """With no row at P (`look`, taken with a handle on P), the type of the mount for which the bare folder's rule
    refuses P (_bare_folder_or_refuse), b"?" when it is not known, or None: P passes. Reads the table at P's parent
    strictly; its errors raise."""
    above = _parent_look(box)
    if look.reached is None or above.reached is None or look.reached != above.reached:
        return look.reached_kind or above.reached_kind or b"?"
    if look.reached_user_fuse():
        return look.reached_kind
    return _user_fuse_above(above)


def _parent_look(box: Container) -> storage.MountLook:
    """A look at P's parent folder, with a handle on it taken for that look, the table read strictly; its errors
    raise."""
    return Container(box.mountpoint.parent)._look_at_mountpoint(strict_table=True)


def _user_fuse_above(above: storage.MountLook) -> bytes | None:
    """The parent half of the bare folder's rule (_bare_cover), on a look at P's parent (_parent_look): the type of a
    FUSE file system mounted by this user (storage.user_fuse()) that a handle on P's parent reaches, or of one mounted
    at P's parent (visible there or under another file system); None when there is none."""
    if above.reached_user_fuse():
        return above.reached_kind
    return next((row.kind for row in above.rows if storage.user_fuse(row.kind, row.options)), None)


def _volume_visible_or_refuse(box: Container, prof: profile.Profile, *, handle: int | None = None) -> bool:
    """With P.vault refused, by the mount table's type field alone (#1111, option 2): whether anything is mounted at
    P, when the mount visible there (the top one, which an unmount at P takes) is a gocryptfs volume, alone or over
    another file system, or nothing is. Anything else visible there (SSHFS alone or over the volume) raises
    OtherFileSystem, which names it. Visible as MountLook.visible() reads it: the row at P of
    the mount a handle on P reaches, or without one the last row there that no other row there has as its parent
    (#992). Strict, as every look of a lock (#1050): a table that cannot be read, or P a link loop,
    raises mount_check_failed. A volume whose row is visible at P while a path lookup of P reaches a file system
    mounted over a folder above it raises HiddenVolume, an OtherFileSystem: fusermount at P would take nothing of the
    profile's (#992). `handle`: as _look_or_refuse() takes it (#1496)."""
    look = _look_or_refuse(box, prof, handle=handle)
    rows = look.rows
    if not rows:
        return False
    top = look.visible()
    if top is not None and top.kind == b"fuse.gocryptfs":
        return True
    # Nothing visible (rows that cover each other, which the kernel does not write): every type there but gocryptfs.
    shown = [top.kind] if top is not None else [row.kind for row in rows if row.kind != b"fuse.gocryptfs"]
    others = list(dict.fromkeys(_mount_type(kind) for kind in shown)) or ["?"]
    log.event("vault.lock-other-mount", profile=prof.name, types=others)
    raise OtherFileSystem(prof.name, box.root.name, others, over=len(rows) > 1)


def _other_file_system_guard(box: Container, prof: profile.Profile):
    """storage.unmount's `unless` for a lock with P.vault refused (#1111), a lock request's and the watcher's (#1129):
    _volume_visible_or_refuse() asked again before every unmount attempt and the detach. It raises OtherFileSystem
    when the mount visible at P is not a gocryptfs volume by then, and never answers true."""

    def other_file_system() -> bool:
        try:
            _volume_visible_or_refuse(box, prof)
        except OtherFileSystem:
            raise
        except storage.StorageError:
            # A table that cannot be read (mount_check_failed): the folder 0500 first, as storage.unmount's own strict
            # looks do, so a volume gone meanwhile leaves no bare folder made writable before writable (I8, #1050
            # review, round 3); through a handle, nothing changes with a volume still there (#1127 review, round 2).
            with contextlib.suppress(OSError, RuntimeError, ValueError, storage.StorageError):
                box._lock_bare_unless_busy(wait=storage.UNMOUNT_LOCK_WAIT)
            raise
        return False

    return other_file_system


def _volume_left(box: Container) -> bool:
    """Whether a gocryptfs volume is still mounted at P, visible or covered, by the mount table's type field: the looks
    of a lock and the watcher between two tries at the unmount (#1101). They asked whether anything was mounted there,
    and another file system mounted at P after the volume went (unmounted by hand, P.vault moved aside) was then
    unmounted in its place, or detached: with only such a file system left, the profile is locked and it stays mounted.
    Strict, as every look of a lock (#1050): a table that cannot be read raises its OSError, a link loop at P
    UnresolvedFolder (#1109). Anything mounted is asked first, then the type."""
    return box.mounted(strict=True) and box.gocryptfs_mounted(strict=True)


def _mount_type(kind: bytes) -> str:
    """A mount table's type field, said in printable ASCII only and at most 64 characters: a FUSE file system's
    subtype is the mounting program's to choose, and the line goes to a terminal."""
    return "".join(c if " " < c <= "~" else "?" for c in kind[:64].decode("ascii", "replace"))


def _refused(box: Container) -> bool:
    """Whether P.vault is there and refused by Container.check_root (a link, not a folder, another user's)."""
    try:
        box.check_root()
    except storage.UnsafeVaultPath:
        return True
    return False


def _plain(box: Container, *, strict: bool = False) -> bool:
    """Whether the profile has no P.vault at all: a plain profile, which has nothing to lock. Whatever is mounted at
    its folder then is the user's own file system (SSHFS, say), and a lock request or the watcher leaves it mounted
    and the folder's mode as it is (#970). Only a P.vault that is not there makes a profile plain: one that is there
    in any form (a link, one that leads nowhere too, a file, another user's) or cannot be looked up keeps the lock:
    the mount visible at P is unmounted and then any gocryptfs volume left under it (#1001), or, with P.vault refused,
    only a gocryptfs volume visible there (lock(), #1111; autolock(), #1129).
    Nor does a gocryptfs volume mounted at P, visible or covered: a P.vault
    renamed or deleted while the profile is open leaves its decrypted volume there, and the lock runs as before (#970
    review; covered, the cover and then the volume go, #1001). Only the mount table's type field says so; nothing
    in P.vault is looked at. P.vault is looked up again after the mount table shows no volume: one put back while a
    watcher unmounted the volume meanwhile is a protected profile, now locked, not a plain one (#996 review).
    `strict`, for a lock and the watcher: a mount table that cannot be read raises its OSError instead of reading as
    no volume, which called a profile whose P.vault is gone, its volume still open, not protected (#1050 review); the
    watcher then looks again after its poll (#1059)."""
    try:
        os.lstat(box.root)
    except FileNotFoundError:
        if box.gocryptfs_mounted(strict=strict):
            return False
        try:
            os.lstat(box.root)
        except FileNotFoundError:
            return True
        except OSError:
            pass
    except OSError:
        pass
    return False


class _Engine:
    """Whether an engine has the profile open, as the watcher and "lock on exit" ask it before they unmount (#1054).

    They read the engine's lock strictly (Profile.running_pid(strict=True)). A lock that is there and cannot be read
    (an I/O error in a damaged volume, say) was taken for no lock, so for no engine, and a running engine's volume was
    detached under it. Now such a lock counts as an engine for one more grace period, from the first look that could
    not read it, and then as none: the volume is detached as before, and `vault.autolock-unreadable-lock` is logged
    once. A look that reads no engine meanwhile does not start that period again, so a lock that is readable only now
    and then does not keep the volume open past it; only a look that reads a live engine ends it. The maintainer's
    choice, option 3 on #1054: autolock still locks, and a session on a passing read error has a chance to go on.

    The profile's own volume alone at P with its gocryptfs daemon gone reads ENOTCONN: nothing in it can be used any
    more, so that is no engine, at once (#1043 review, round 3; recover_interrupted() detaches it too, by the same
    rule, _protection_volume, #1512). Alone: by the rule an unlock goes by, with every row at P the whole volume too
    (Container.volume_alone), so not a second volume over or under the first either (#1076 review), while a peer of
    the volume at P is the volume (#1494). What that rule refuses, a handle on P whose mount could not be read
    included, waits the grace period as any lock that cannot be read; a volume hidden by a mount above P is refused
    before that, below (#1496).

    Before every read of the engine's lock, which goes through P, the stack at P is looked at, as a lock request looks
    since #992, with P.vault refused or not (#1496): a volume hidden by a file system mounted over a folder above P, or
    a mount at P inside one, raises HiddenVolume: the engine's lock is not read and nothing is unmounted (_container(),
    which runs first, settles nothing when its own look refuses P, #1496 item 1). Each look takes a handle on P of its
    own and the engine's lock is read through it, never by P's path (#1496, item 2): a folder put at P or a file system
    mounted over a folder above P after the look is not what is read; nothing at P is no engine. A handle that cannot
    be taken (no permission) is waited as a lock that cannot be read. A mount table that cannot be read
    then is waited as a lock that cannot be read (the grace period, and the watcher's own looks after it, #1059), with
    the lock not read, and logged as what it is, `vault.autolock-mount-unreadable`, once with the watcher's own looks
    at the table (`table`, _MountTable, #1496 review); a link loop at P raises storage.UnresolvedFolder (#1109). With
    nothing mounted at P the lock is read as before, through that handle: there is no volume to follow or unmount, and
    the watcher signals nothing."""

    def __init__(self, prof: profile.Profile, box: Container, *, grace: float, table: _MountTable | None = None):
        self.prof, self.box, self.grace = prof, box, grace
        self.table = table if table is not None else _MountTable(prof, box)  # logs a table that cannot be read, once
        self.since: float | None = None  # the first look that could not read the lock, since the last live engine
        self.deferring = False  # the last answer was an engine only because the lock could not be read
        self.logged = False

    def __call__(self) -> bool:
        self.deferring = False
        # A handle of this look's own, never one kept from an earlier look: one taken on the bare folder before the
        # volume was mounted would read under the volume (#1496).
        try:
            held = _hold_folder(self.box)
        except OSError as exc:  # no permission, say: a lock that cannot be read, never one read by P's path
            return self._unread(exc)
        try:
            try:
                look = self.box._look_at_mountpoint(strict_table=True, handle=held)
            except OSError as exc:
                # The table, not the lock, could not be read (#1496 review): waited as a lock that cannot be read, and
                # logged as what it is, once, as the watcher's own looks log it (_MountTable).
                self.table.unreadable(exc.errno)
                return self._unread(None)
            _refuse_hidden(self.prof, look)
            if held is None:
                return False  # nothing at P: no engine's lock there
            try:
                pid = self.prof.running_pid(strict=True, folder=held)  # through the handle the look went by (#1496)
            except OSError as exc:
                if exc.errno == errno.ENOTCONN and self.box.volume_alone():
                    return False
                return self._unread(exc)
        finally:
            if held is not None:
                os.close(held)  # before an unmount attempt, which a handle on the volume's root would keep busy
        if pid:
            self.since, self.logged = None, False
            return True
        return False

    def _unread(self, exc: OSError | None) -> bool:
        """An engine for one grace period from the first look that could not read the lock (or the table before it),
        then none; `vault.autolock-unreadable-lock` logged once per period, for the lock only (`exc`)."""
        now = time.monotonic()
        if self.since is None:
            self.since = now
        if now - self.since < self.grace:
            self.deferring = True
            return True
        if exc is not None and not self.logged:
            self.logged = True
            log.event("vault.autolock-unreadable-lock", profile=self.prof.name,
                      code=errno.errorcode.get(exc.errno or 0, type(exc).__name__))  # fmt: skip
        return False


def _unmount_unless_taken(
    box: Container, prof: profile.Profile, engine: _Engine, *, wait: float, strict: bool = False, guard=None
) -> tuple[str, float]:
    """Lock a profile whose engine has gone, unless one takes it meanwhile: "locked", "taken" (an engine took the
    profile before the volume could go: it stays mounted, and the caller follows that engine or says so),
    "unreadable" (the same, for an engine's lock that cannot be read, within its grace period: the caller looks
    again, #1054) or "busy" (the state lock could not be had: a change, or an agent's engine starting, holds it).
    With it, how long the unmount itself ran (0 when it did not start): what an "unreadable" outcome took from the
    time for files still held open. A wait for the state lock takes nothing from it (#1076 review, round 2).

    Under the profile's state lock, which an agent's engine start holds too (ai/workspace.py, ProfileTarget):
    such a start either comes before this, and its engine is then seen here, or after it, and finds the profile
    locked. Whether an engine runs is asked again before every unmount attempt and before the volume is
    detached, so one that arrived while the last engine's helpers were closing files keeps the volume mounted
    and the profile reads as unlocked while it runs. `guard` (a lock or the watcher with P.vault refused) is asked
    each time after the engine's lock, which is read through P: it raises OtherFileSystem when the mount visible at P
    by then is not a gocryptfs volume (#1111, #1129)."""
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(box._state_lock())
        except storage.StorageError as exc:
            if exc.code == "busy":
                return "busy", 0.0
            # No lock can be had on this file system: locked without it, as before the lock was asked for.
            log.event("vault.autolock-unlocked-state", code=exc.code)
        if engine():
            return ("unreadable" if engine.deferring else "taken"), 0.0
        started = time.monotonic()
        try:
            # The engine's lock first, then the stack: that lock is read through P, and the stack read after it is the
            # one fusermount meets next (#1127 review, round 2).
            box.unmount(
                wait=wait, lazy_after=True, unless=engine if guard is None else lambda: engine() or guard(), strict=strict
            )
        except storage.StorageError as exc:
            if exc.code == "in-use":
                return ("unreadable" if engine.deferring else "taken"), time.monotonic() - started
            if isinstance(exc, storage.MountCheckFailed):
                exc.spent = time.monotonic() - started  # for the watcher, which looks again (#1059)
            raise
    return "locked", time.monotonic() - started


# A Shell launch of an unlocked profile (#1108): how long the hold waits for the profile's state lock (a change, or the
# watcher's own unmount, holds it meanwhile), and how long it then keeps the watcher off the profile while the engine
# starts, at most: the Shell holds a start in flight that long (NulavioProfiles' START_WAIT_MS) before it looks again.
LAUNCH_HOLD_WAIT = 10.0
LAUNCH_HOLD = 15.0


def hold_for_engine(prof: profile.Profile, *, ready, wait: float = LAUNCH_HOLD_WAIT, hold: float = LAUNCH_HOLD,
                    poll: float = 0.1) -> str:  # fmt: skip
    """The profile's state lock, from a look that finds its volume open until an engine holds the profile (#1108).

    The Shell starts an engine on an unlocked profile (the chooser, the profile menus, routing) with nothing of the
    launcher's in between: an auto-lock watcher whose grace period ended in that moment (or one closing the profile
    whose engine had just exited) saw no engine and unmounted, and the engine then started on the bare, read-only
    folder, where it cannot open the profile. The watcher unmounts under this lock and looks for an engine first
    (_unmount_unless_taken), as for an agent's engine start (ai/workspace.py, ProfileTarget): an engine started while
    this holds it is seen there and followed, and a watcher that came first has locked the profile, which this then
    reads as such.

    `ready()` is called under the lock once the volume is seen open, before the engine is started; this returns once a
    live engine's lock is read ("taken") or after `hold` seconds ("unused": its start failed, or it was not started).
    Refused before `ready()`: "locked" with no volume at the folder, "storage-failed" for another file system there
    (alone, over or under the volume) or a mount table or folder that cannot be read, as `nulavio run`'s and the
    agent's looks refuse them (#984, #1050), and "busy" when the lock cannot be had within `wait`."""
    box = container(prof)
    with box._state_lock(wait=wait):
        try:
            gocryptfs, other = box.mount_kinds(strict=True)
        except (OSError, RuntimeError):  # a link loop at P is storage.UnresolvedFolder, a RuntimeError
            raise storage.StorageError("storage-failed", "the profile's folder could not be checked") from None
        if other:
            raise storage.StorageError("storage-failed", "another file system is mounted at the profile's folder")
        if not gocryptfs:
            raise storage.StorageError("locked", "the profile is locked")
        ready()
        deadline = time.monotonic() + hold
        while True:
            if prof.running_pid():
                return "taken"
            if time.monotonic() >= deadline:
                log.event("vault.launch-hold-unused", profile=prof.name)
                return "unused"
            time.sleep(poll)


def status(prof: profile.Profile) -> dict:
    box = container(prof)
    if not box.vault_path.exists():
        return {"profile": prof.name, "encrypted": False}
    vault = box.load_vault()
    # Never a copy nothing checked as this profile's methods (#1048). While the profile is open, the volume's record
    # checks it, as an unlock of the open profile does: its own copy is then shown (#1061 review). Asked before the
    # mount table's read below, which must still find the volume alone at P: a lock in between reads as locked, and
    # a locked profile never shows such a copy (round 2).
    vouched = vault.unchecked_copy and box.records(vault)
    # Unlocked only when a gocryptfs volume is mounted at P, by the mount table's type field (#984): another file
    # system there alone (SSHFS, say) is not the profile's volume, and the profile reads as locked, with
    # `other_mount` saying what is there. A volume covered by another file system is still decrypted, so unlocked,
    # with `other_mount`: so is the profile's own volume with a bind mount of it (or of one of its folders) stacked
    # over it, or hidden by a file system mounted over a folder above P (#992). A lone gocryptfs volume not served
    # from this profile's own P.vault/cipher (another encrypted folder's, alone or visible over the profile's own)
    # reads as locked with `other_mount`, by the rule an unlock goes by (#801, #1438).
    mounted, other = box.mount_kinds()  # one read of the mount table: never two flags from two moments (#1011 review)
    if vault.unchecked_copy and not (vouched and mounted and not other):
        vault.check_shown()
    running = bool(mounted and prof.running_pid())
    pending = vault.pending_recovery_code()
    unconfirmed = pending["new"] if pending else None  # a new recovery code not typed back yet (#187)
    return {
        "profile": prof.name, "encrypted": True, "locked": not mounted, "running": running,
        # Unlocked with no engine: left open by `nulavio vault unlock` or by a crash.
        "open_without_engine": mounted and not running,
        **({"other_mount": True} if other else {}),
        "methods": [{"id": e.id, "method": e.method, "label": e.label, "created": e.created,
                     **({"unconfirmed": True} if e.id == unconfirmed else {})} for e in vault.envelopes()],
        "protection": vault.protection_states(),
        # When the profile's key was made, and when a method was last removed or replaced since (ADR 0015).
        "key": vault.key_info(),
    }  # fmt: skip


def reauthenticate(vault: Vault, current: str) -> str:
    """Unlock `vault` with a password or a recovery code; returns which. Before any change to the methods."""
    try:
        vault.unlock_password(current)
        method = "password"
    except VaultError:
        try:
            vault.unlock_recovery_code(current)
            method = "recovery-code"
        except VaultError:
            raise VaultError("wrong-secret") from None
    if vault.tampered:
        # Before any change, and before anything outside the file (the system keyring, a phone):
        # save() refuses a tampered vault too, but a removed keyring secret cannot be put back.
        vault.lock()
        raise VaultError("metadata-tampered", "the profile's key file was changed outside Nulavio")
    return method


def _carry(old: Vault, new: Vault, method: str, current: str, keyring: Keyring | None) -> tuple[list, list, list, list]:
    """Make again, in `new`, every unlock method of `old` whose key this program has now: the secret that was
    typed, this computer's login (a new keyring key), connected phones (from their public keys). The others
    cannot be wrapped again without their secret. Returns (carried, dropped, undo, after): what each list of
    envelopes became, what to call if the new key is undone, and what to call once it is in place."""
    from . import phone as phones  # here: phone.py is not needed by profiles that have none

    carried, dropped, undo, after = [], [], [], []
    for env in old.envelopes():
        made = None
        try:
            if env.id == old.opened_with:
                # The secret that was typed must open the profile afterwards: if it cannot be wrapped again,
                # nothing is changed (never a profile left to the methods the person did not use just now).
                params = {"ops": env.data["ops"], "mem": env.data["mem"]}
                if method == "password":
                    made = new.add_password(current, params, env.label)
                else:
                    made = new.add_known_recovery_code(current, params)
            elif env.method == "os-keyring" and keyring is not None:
                made = add_os_keyring(new, keyring, label=env.label)
                was = env.data.get("attributes")
                undo.append(lambda attributes=made.data["attributes"]: _rekey_take_back(keyring, attributes))
                after.append(lambda attributes=was: _rekey_take_back(keyring, attributes) if attributes else None)
            elif env.method == "phone":
                made = phones.add_phone(new, phones.PairedPhone.from_fields(env.data), env.label)
        except (VaultError, KeyError, TypeError, ValueError) as exc:
            if env.id == old.opened_with:
                _each(undo)
                raise VaultError("failed", "the method that was typed could not be carried over") from None
            log.event("vault.rekey-not-carried", method=env.method, code=getattr(exc, "code", type(exc).__name__))
        (carried if made else dropped).append({"method": env.method, "label": env.label})
    if not any(env.id == old.opened_with for env in old.envelopes()):
        _each(undo)
        raise VaultError("failed", "the method that was typed is not one of the profile's")
    return carried, dropped, undo, after


def _rekey_take_back(keyring: Keyring, attributes: dict[str, str]) -> None:
    """A new key's keyring item taken back: the old key's once the new one is in place, or the new key's when it is
    undone. One the keyring keeps is logged as vault.rekey-keyring-left with its code and the item's nulavio-envelope
    (a random id, no secret), which is what tells it from other "Nulavio profile key" items, as vault.keyring-left
    does (#1339); never raised. The attributes are a dict (from keyring_attributes(), or from the key file under its
    MAC); an envelope in them that is not text is logged as None, as take_back() does."""
    try:
        keyring.clear(attributes)
    except (VaultError, OSError) as exc:
        envelope = attributes.get("nulavio-envelope")
        code = getattr(exc, "code", type(exc).__name__)
        log.event("vault.rekey-keyring-left", code=code, envelope=envelope if isinstance(envelope, str) else None)


def _each(steps: list) -> None:
    """Run every step (keyring entries to take back): one that fails does not stop the others, as each logs what it
    leaves and raises nothing (_rekey_take_back())."""
    for step in steps:
        step()


def rekey(prof: profile.Profile, *, current: str, keyring: Keyring | None = None) -> dict:
    """A new key for the profile's volume (ADR 0015): after it, no key file from before opens anything, with
    any secret. The profile must be closed. Returns what became of each unlock method."""
    box = container(prof)
    if not box.vault_path.exists():
        raise VaultError("not-encrypted")
    if box.mounted() or prof.running_pid():
        raise VaultError("unlocked", "lock the profile first")
    old = box.load_vault()
    method = reauthenticate(old, current)
    result: dict = {}
    new = None
    try:

        def carry(vault: Vault):
            carried, dropped, undo, after = _carry(old, vault, method, current, keyring)
            result.update(carried=carried, dropped=dropped, after=after)
            return lambda: _each(undo)

        new = storage.rekey(box, old, carry)
    finally:
        old.lock()
        if new is not None:
            new.lock()
    _each(result.pop("after"))  # the old keyring keys: they wrap nothing that exists now
    log.event("vault.rekey", profile=prof.name, carried=[m["method"] for m in result["carried"]],
              dropped=[m["method"] for m in result["dropped"]])  # fmt: skip
    return result


_IN_CREATE, _IN_MOVED_TO, _IN_NONBLOCK, _IN_CLOEXEC = 0x100, 0x80, 0o4000, 0o2000000
_EVENT = struct.Struct("iIII")  # struct inotify_event: wd, mask, cookie, len (then the name)


class _LockSeen:
    """Whether an engine took the profile's lock since this was made, even if it is gone again (#277).

    The watcher looks twice a second; an engine that takes the lock and dies, or is stopped, in between
    is never seen running. inotify (through libc, standard library only) keeps the creation of `lock`
    in the profile folder until it is read. Where inotify is not available, a lock left behind that was
    not there when this started and was made after it (a crash or a kill leaves it) says the same; a
    clean exit that fast then goes unseen, and the grace ends the wait as before.
    """

    def __init__(self, folder):
        self.folder = folder
        self.started = time.time()
        self.before = self._lock()  # a lock already there (an earlier session's) is not one that came now
        self.fd = -1
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            fd = libc.inotify_init1(_IN_NONBLOCK | _IN_CLOEXEC)
            if fd >= 0 and libc.inotify_add_watch(fd, os.fsencode(folder), _IN_CREATE | _IN_MOVED_TO) < 0:
                os.close(fd)
                fd = -1
            self.fd = fd
        except (OSError, AttributeError):
            self.fd = -1

    def __call__(self) -> bool:
        if self.fd >= 0:
            try:
                data = os.read(self.fd, 64 * 1024)
            except BlockingIOError:
                data = b""
            at = 0
            while at + _EVENT.size <= len(data):
                _wd, _mask, _cookie, size = _EVENT.unpack_from(data, at)
                name = data[at + _EVENT.size : at + _EVENT.size + size].split(b"\0", 1)[0]
                at += _EVENT.size + size
                if name == b"lock":
                    return True
        now = self._lock()
        # A second of slack: the kernel stamps files with a coarse clock that can read a little behind time.time()
        # (CI saw a lock made after the start stamped before it). A lock that was already there is ruled out by
        # `before`, not by the time.
        return now is not None and now != self.before and now[1] >= self.started - 1.0

    def _lock(self) -> tuple[int, float] | None:
        """The engine's lock symlink as (inode, mtime), or None."""
        try:
            made = os.lstat(self.folder / "lock")
        except OSError:
            return None
        return (made.st_ino, made.st_mtime) if stat.S_ISLNK(made.st_mode) else None

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


class _MountTable:
    """The watcher's looks at the mount table (#1059). It read the table leniently, and one that could not be read at
    that moment (ENOMEM) read as nothing mounted: the watcher stopped as already locked, took a profile whose P.vault
    is gone for a plain one, or skipped the unmount and logged the profile as locked, while its decrypted volume stayed
    mounted with no watcher left. Each look reads it strictly now, and one that cannot be read (an OSError) answers
    None, not known: neither nothing mounted nor a volume to unmount, and the watcher looks again after its poll.
    `vault.autolock-mount-unreadable` is logged at the first such look only, with the error's name: a table that stays
    unreadable writes one line, not one per poll. A link loop at P is no table that cannot be read: it raises
    storage.UnresolvedFolder ("storage-failed"), not caught here, which ends the watcher (#1109)."""

    def __init__(self, prof: profile.Profile, box: Container):
        self.prof, self.box, self.logged = prof, box, False

    def unreadable(self, number: int | None) -> None:
        """A look that could not read the table, with the OSError's errno: logged the first time only."""
        if not self.logged:
            self.logged = True
            log.event("vault.autolock-mount-unreadable", profile=self.prof.name,
                      code=errno.errorcode.get(number or 0, "OSError"))  # fmt: skip

    def mounted(self) -> bool | None:
        """Whether this profile's volume is still at P (_volume_left): another file system alone there is no volume
        to wait for or unmount, and the watcher stops as already locked, leaving it mounted (#1101)."""
        try:
            return _volume_left(self.box)
        except OSError as exc:
            self.unreadable(exc.errno)
            return None

    def plain(self) -> bool | None:
        try:
            return _plain(self.box, strict=True)
        except OSError as exc:
            self.unreadable(exc.errno)
            return None


def autolock(prof: profile.Profile, *, grace: float = AUTOLOCK_GRACE, poll: float = 0.5) -> str:
    """Lock the profile once its engine instance has come and gone (browser-group profiles, S6).

    Waits up to `grace` seconds for an engine to take the profile, then until
    it exits, then unmounts. An engine that took the lock and was gone again
    between two looks ends the wait too (#277). An engine's lock that cannot be
    read counts as an engine for one more `grace` at most, and never more than
    AUTOLOCK_GRACE (_Engine, #1054): a `--grace inf` waits for ever for an engine
    to start, as on main, not for a lock that cannot be read (#1076 review, round 2).
    That bound is for an engine followed, or a lock seen made: before an engine
    has taken the profile, only a lock read live ends the wait for one, so a lock
    that cannot be read and was already there when the watcher started waits as
    no lock does, until `grace` (for ever with `inf`, as on main, where such a
    lock read as none; #1076 review, round 3).
    The mount table is read strictly at each look, the unmount's own too (_MountTable, #1059): one that cannot be read
    is not taken for nothing mounted, nor for a volume still there; the watcher looks again after `poll`, for as long
    as that lasts, and goes on from what the table says once it reads. With P.vault refused, the looks at the stack
    at P before an unmount attempt still stop it with storage-failed, as the lock's (#1129). Whether P.vault is refused
    is read again before each unmount attempt and the detach, so a refusal that starts while the watcher follows the
    engine gets that guard too (#1185). With P.vault refused or not, each read of the engine's lock first looks at
    the stack at P (_Engine, #1496): P reached through a file system mounted over a folder above it stops the watcher
    ("other-file-system"), with the engine's lock not read and nothing unmounted.
    Returns what happened, for the log.
    """
    _refuse_profile_link(prof)
    box, refused_at_start = _container(prof, closing=True)
    refused_at_start = refused_at_start or _refused(box)
    table = _MountTable(prof, box)
    if not refused_at_start:
        while (plain := table.plain()) is None:
            time.sleep(poll)
        if plain:
            return "not-encrypted"  # nothing of this profile's to lock: another file system mounted at P stays (#970)
    if refused_at_start:
        # P.vault refused: the lock request's rule (#1111, option 2), the same look and the same guard (#1129). The
        # watcher goes on only while the mount visible at P is a gocryptfs volume (or nothing is mounted there); with
        # anything else visible there, at its start or before any unmount attempt or detach (the volume replaced while
        # it waits), it stops and unmounts nothing. `vault.lock-other-mount` is logged with the type. These looks read
        # the table strictly, as the lock's: one that cannot be read stops it with storage-failed.
        try:
            _volume_visible_or_refuse(box, prof)
        except OtherFileSystem:
            return "other-file-system"
    other_file_system = _other_file_system_guard(box, prof)

    def guard() -> bool:
        # Whether P.vault is refused is carried from _container() (#1465) and read again before every unmount attempt
        # and the detach (#1185): one refused at start keeps the guard even if the link goes away, and one refused
        # while the watcher follows the engine gets the same guard.
        return (refused_at_start or _refused(box)) and other_file_system()

    deadline = time.monotonic() + grace
    seen = _LockSeen(prof.path)
    engine = _Engine(prof, box, grace=min(AUTOLOCK_GRACE, grace), table=table)  # NaN: AUTOLOCK_GRACE
    reason = "closed"
    try:
        # Only a lock read as a live engine ends this wait: one that cannot be read (a passing error, the engine not
        # there yet) keeps it, its deadline and the watch on the folder (#1076 review).
        while not (engine() and not engine.deferring):
            if table.mounted() is False:  # None: not known, and the wait goes on as for a volume there (#1059)
                return "already-locked"
            if seen():
                break  # an engine came and went between two looks: it is gone, so lock now
            if time.monotonic() > deadline:
                reason = "unused"  # nobody opened it: do not leave it unlocked, even with a file open
                break
            time.sleep(poll)
    except OtherFileSystem:
        # P reached through a file system mounted over a folder above it, at a look before the engine's lock (_Engine,
        # #1496): the engine's lock not read, nothing unmounted, and `vault.lock-other-mount` logged with the type.
        return "other-file-system"
    finally:
        seen.close()
    budget = None  # the time for files still held open, kept across a lock that cannot be read (#1076 review)
    while True:
        try:
            while engine():
                if not engine.deferring:
                    reason, budget = "closed", None  # an engine: the profile is closed when it is gone
                if table.mounted() is False:
                    return "already-locked"
                time.sleep(poll)
        except OtherFileSystem:
            return "other-file-system"  # covered while it followed the engine (_Engine, #1496)
        mounted = table.mounted()
        if mounted is None:
            time.sleep(poll)  # not known: look again, with the engine first (#1059)
            continue
        if not mounted:
            return "already-locked"
        # The engine is gone; its helpers may still be closing files. An engine that takes the profile while it is
        # being locked is followed like the first one, and the profile is locked once that one is gone too.
        if budget is None:
            budget = 60.0 if reason == "closed" else 15.0
        try:
            outcome, spent = _unmount_unless_taken(box, prof, engine, wait=budget, strict=True, guard=guard)
        except OtherFileSystem:
            return "other-file-system"  # nothing unmounted: the user's file system and what is under it stay
        except storage.MountCheckFailed as exc:
            # The unmount's own look could not read the table: read leniently, that skipped the unmount and logged the
            # profile as locked (#1059). Looked at again after `poll`, with what is left of the time for files still
            # held open. With P.vault refused, a table that cannot be read here still stops the watcher with
            # storage-failed, as the stack's looks do (#1129); refused then, read again here and not only at the start
            # (#1185). So does a link loop met at P by this look (UnresolvedFolder, on every Python: no os_error,
            # #1109); met at the watcher's own looks, a loop raises UnresolvedFolder, storage-failed too, which
            # _MountTable does not catch.
            if not exc.os_error or refused_at_start or _refused(box):
                raise
            table.unreadable(exc.errno)
            budget = max(0.0, budget - exc.spent)
            time.sleep(poll)
            continue
        if outcome == "locked":
            log.event("vault.autolock", profile=prof.name, reason=reason)
            return reason
        if outcome == "busy":
            time.sleep(poll)  # a change or an agent's engine start holds the profile: look again
        elif outcome == "unreadable":
            budget = max(0.0, budget - spent)  # after the grace period, what was left of it
        else:
            reason, budget = "closed", None  # "taken": the profile is closed when that engine is gone
