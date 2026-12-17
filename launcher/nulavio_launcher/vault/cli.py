"""`nulavio vault …`: encrypted profiles from the command line (the Shell UI comes in S6)."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import getpass
import json
import os
import re
import resource
import shutil
import subprocess
import sys

from pathlib import Path

from .. import log, profile
from ..log import event as log_event
from . import profiles, sodium
from .core import Vault, VaultError, normalize_recovery_code, printable, read_key_file
from .providers import Keyring, add_os_keyring, keyring_attributes, remove_os_keyring, take_back
from .storage import (
    MOUNTED_INSIDE,
    REKEY,
    Container,
    MountedAtProfile,
    MountedInProfile,
    StorageError,
    UnsafeStaging,
    _remove_tree,
    encrypt_existing,
    mounted_paths,
    rekey_space,
    resolved_folder,
    signals_as_exceptions,
    tools_available,
)

PR_SET_DUMPABLE = 4

MESSAGES = {
    "wrong-secret": "that did not unlock the profile",
    "wrong-key": "the profile's storage did not accept the key",
    "no-such-method": "this profile has no such unlock method",
    "keyring-unavailable": "the system keyring is not available",
    "keyring-missing": "the system keyring has no key for this profile",
    "metadata-tampered": "the profile's key file was changed outside Nulavio; nothing was opened",
    "rollback": "the profile's key file is older than the profile (restored from a backup?); nothing was opened",
    "record-missing": "the record inside the profile that its key file belongs with is missing; nothing was opened. "
    "Restore the profile's encrypted files (its .vault folder: cipher/ with vault.json) together from a backup",
    "busy": "files in the profile are still in use",
    # The one "in-use" StorageError that reaches a command (storage.EngineOnProfile, #1033); the helper's answer keeps
    # the code, which the Shell words as "that profile is open".
    "in-use": "protecting this profile was interrupted, and Nulavio has it open now: that is not undone while it is "
    "open, and nothing was changed. Close the profile's windows, then use it again",
    # A folder set aside by a protection while another process holds its lock (storage.MigrationRunning, #1191): the
    # chooser's words for "migrating", which the Shell's pages say too (err_migrating).
    "migrating": "protecting this profile is not finished: its files are still set aside, and another Nulavio process "
    "is protecting it or settling a protection that was stopped. Nothing was started or changed; try again once that is done",
    # A confined start whose launcher could not take the protection's lock, or found the profile changed once it held
    # it (storage.MigrationBusy and storage.ChangedWhileStarting, #1561): `nulavio run --confined` only.
    "migration-busy": "another Nulavio process is protecting this profile, settling a protection of it, or starting it: "
    "nothing was started or changed. Try again in a moment",
    "changed-while-starting": "this profile was protected, or a protection of it was stopped, while it was being "
    "started: nothing was started or changed. Start it again",
    # A confined start of a profile whose folder is a link, with an interrupted protection of the folder it leads to
    # that is not settled (storage.LinkTargetUnsettled, #1561): starting the link never settles it.
    "link-target-unsettled": "this profile's folder is a link, and a protection of the folder it leads to was stopped "
    "and is not settled: nothing was started or changed. With Nulavio closed, run `nulavio vault status --path` with "
    "that folder, or use it by its own profile name, which settles it; then start this profile again",
    # A confined start of a profile whose folder is a link that cannot be followed to a folder (storage.LinkUnresolved,
    # #1561): refused before any lock, since the folder may be one its own protection is putting back.
    "link-unresolved": "this profile's folder is a link that leads nowhere, to a folder this user cannot reach, or into "
    "a loop: nothing was started or changed. If that folder is being protected, start this profile again once that "
    "is done",
    # A lock request while an engine runs on the bare folder of a protected profile, nothing mounted there
    # (profiles.EngineOnBareFolder, #1073): never "locked", nor "open", which `status` does not say of it.
    "bare-folder-in-use": "this profile's encrypted files are not open, but Nulavio has its folder open without its "
    "protection, and what it writes there now is not encrypted; it was not locked. Close the profile's windows, then "
    "lock it again (`nulavio vault lock --force` closes them)",
    "changed": "the profile's key file changed while this was being done (another change?); nothing was done, try again",
    "storage-failed": "the profile's encrypted storage could not be opened or checked; nothing was changed",
    # A file system without user extended attributes, where a protection cannot record its progress (storage, #1181):
    # said as that, never as a failed volume (#1206 review).
    "attributes-unsupported": "the profile's folder is on a file system that cannot store extended attributes, which "
    "protecting a profile in place needs to record its progress; nothing was changed",
    # What is at P.plaintext-migrating is not taken for a protection's set-aside files (storage.UnsafeStaging, #1032): said with
    # that entry and what it is (#1069), never as it stands here: refusal() fills it in.
    # Minimal and safe (#1131 review, round 2): every recipe for the interrupted case (try again after unmounting it,
    # compare the two folders, put one in place of the other) opened a new way to lose the profile's files or P.vault
    # (a stale undo over an older copy, a key file with no volume, #1181). So the words say that nothing was deleted and
    # both were left, give the steps only for an entry no protection made (unmounted first, then moved away and kept,
    # never unmounting alone: #1121 review), and for an interrupted protection, or when the person does not know (round
    # 3), say to move nothing and point to the docs, which say to leave everything in place and ask for help. "Not
    # recognized as", never "is not": a folder refused beside a P that holds files may hold this profile's files.
    # #1163: {steps} (STAGING_STEPS) puts unmounting before the move for an entry the launcher read as mounted (a mount
    # point cannot be renamed while mounted, EBUSY), and says nothing of mounts for one it read as not mounted; "try
    # again" promises no profile that opens, and "everything", never "both", presumes no profile's folder beside it (a
    # link that leads nowhere there, with no P).
    "staging-refused": "nothing was deleted: {entry} is {what}, so it was not recognized as this profile's files set "
    "aside by a protection, and Nulavio left everything as it is. If no protection of this profile was interrupted, "
    '{steps}. If one was, or you do not know, move nothing and see "An interrupted protection" in Nulavio\'s Vault documentation (https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection)',
    # A folder there refused because the profile's own folder is a file, a link or another user's empty folder, which no
    # protection leaves (storage.UnsafeStaging `profile_folder`, #1192): moving the entry away fixes nothing there (P
    # still cannot be opened; through a link `nulavio run` then opened the folder it leads to), so these words name P
    # and what it is, and give no step but to move nothing and see the docs, which say to ask for help.
    "profile-folder-refused": "nothing was deleted: the profile's own folder {folder} is {what}, which no protection "
    "leaves there, so {entry} beside it was not taken for this profile's files set aside by a protection, and Nulavio "
    "left everything as it is. Moving {entry} away does not fix {folder}: move nothing, and "
    'see "An interrupted protection" in Nulavio\'s Vault documentation (https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection)',
    # A folder there whose records match this profile's protection, beside a protected copy that cannot be shown to be
    # complete (storage.UnsafeStaging `recognized`, #1181): it may hold the only copy that opens, so these words never
    # say it was not recognized, nor to move it away.
    "staging-unproven": "nothing was deleted: the records on {entry} match this profile's interrupted protection, but "
    "the protected copy beside it (the folder whose name ends in .vault) could not be shown to be complete, so Nulavio "
    "left both as they are. Keep both folders and move neither: {entry} may hold the only copy of the profile's files "
    'that opens. See "An interrupted protection" in Nulavio\'s Vault documentation (https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection)',
    "not-recorded": "the change was saved, but could not be recorded inside the profile; "
    "lock the profile if it is open, then unlock it once to record it",
    # The computer login removed and saved, its item still in the system keyring (#968): it opens nothing with the key
    # file as it is now, so the removal stands; said with what finds the item, for whoever wants it gone.
    "keyring-left": "the computer login was removed, but its key could not be removed from the system keyring "
    "({code}); it opens nothing with the profile's key file as it is now. To delete it, look in the keyring for "
    '"Nulavio profile key" with nulavio-envelope {envelope}',
    "mountpoint-not-empty": "unexpected files appeared in the locked profile directory; nothing was opened",
    "recovery-code-malformed": "a recovery code has 28 letters and digits (7 groups of 4)",
    "password-too-short": "use at least 8 characters",
    "last-method": "a profile needs at least one way to unlock it",
    "replacement-pending": "a new recovery code is waiting to be typed back; replace the recovery code again "
    "(and type the new one back) before removing this one",
    "not-confirmed": "the new recovery code was not confirmed by this command. A replacement that is still waiting is "
    "finished by unlocking the profile with the new code, and undone by unlocking it any other way; "
    "`nulavio vault status` shows whether one is waiting",
    "first-not-confirmed": "that is not the recovery code shown above; it was not confirmed",
    "unlocked": "the profile is open; close it and lock it first",
    "no-space": "not enough free space: a new key needs room for a second copy of the profile while it is made",
    "copy-mismatch": "the copy into the new volume did not match the original; nothing was changed",
    "rekey-unfinished": "a new key was made for this profile, but putting it in place did not finish; it is finished "
    "the next time the profile is used, so try again. Unlock methods that were not carried into the new key no "
    "longer open it (`nulavio vault status` shows what it has)",
}

# An unlock whose generation check failed and whose clean-up refused to unmount the volume (#991), which it left mounted
# and decrypted (VaultError.left_open, #1570): the check's reason, then that the profile was left unlocked, never that
# nothing was opened, and what to do. Keyed by the check's codes; any other is said as "storage-failed" (answer_code).
# The Shell's words for the helper's `<code>-left-open` are err_<code>_left_open; the chooser has one notice for all.
_LEFT_UNLOCKED = "so it was left unlocked: lock it (`nulavio vault lock`), or check what is mounted at its folder"
_LEFT_OPEN = f"Nulavio could not lock the profile again after the check, {_LEFT_UNLOCKED}"
LEFT_OPEN = {
    "rollback": f"the profile's key file is older than the profile (restored from a backup?); {_LEFT_OPEN}",
    "record-missing": f"the record inside the profile that its key file belongs with is missing; {_LEFT_OPEN}. Then "
    "restore the profile's encrypted files (its .vault folder: cipher/ with vault.json) together from a backup",
    "wrong-container": f"this key file belongs to another profile; {_LEFT_OPEN}",
    # No check may have run (a P that could not be opened, #1571 review): no "after the check" here.
    "storage-failed": f"the profile's encrypted storage could not be checked; Nulavio could not lock the profile again, "
    f"{_LEFT_UNLOCKED}",
}

# What a removal leaves behind, said where one is made (ADR 0015).
REMOVAL_NOTE = (
    "A copy of the profile's key file made before now still opens the profile's files with what was removed, "
    "outside Nulavio. `nulavio vault rekey` gives the profile a new key, which ends that."
)

# What an unlock did with a recovery code replacement that was never confirmed (#187).
SETTLED = {
    "finished": "the recovery code replacement left unfinished earlier is now finished: the new code opens "
    "this profile, the previous one no longer does",
    "undone": "the recovery code replacement left unfinished earlier was undone: the previous code still opens "
    "this profile, the new one does not",
    "unsettled": "a recovery code replacement left unfinished earlier could not be settled now: both codes still "
    "open this profile; it is tried again the next time the profile is unlocked from locked",
    "unknown": "a recovery code replacement left unfinished earlier may or may not have been settled (the key file "
    "could not be written or read back); `nulavio vault status` shows which recovery codes the profile has",
}


def no_core_dumps() -> tuple[int, int] | None:
    """Keep key material out of core dumps (threat model U-T13, audit V8).

    A crash would otherwise write the password, the DEK or gocryptfs's key (gocryptfs
    inherits the limit) to systemd-coredump. Not dumpable also stops other processes
    of the same user from attaching a debugger. Returns the previous core limit.
    """
    previous = None
    try:
        previous = resource.getrlimit(resource.RLIMIT_CORE)
        resource.setrlimit(resource.RLIMIT_CORE, (0, previous[1]))
    except (OSError, ValueError):
        pass
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)
    except (OSError, AttributeError):
        pass
    return previous


def restore_core_limit(previous: tuple[int, int] | None) -> None:
    if previous is not None:
        try:
            resource.setrlimit(resource.RLIMIT_CORE, previous)
        except (OSError, ValueError):
            pass


def _err(message: str) -> None:
    print(f"nulavio: {message}", file=sys.stderr)


# The codes of an entry refused at P.plaintext-migrating, said with that entry (storage.UnsafeStaging).
STAGING_CODES = frozenset({"staging-refused", "staging-unproven", "profile-folder-refused"})

# The steps of "staging-refused" for an entry no interrupted protection left (#1163): unmounting first for an entry the
# launcher read as mounted, never after the move nor alone (#1121 review); nothing about mounts for any other.
STAGING_STEPS = {
    "a mounted file system": "first unmount {entry}; then move it away, keep it, and try again",
    None: "move {entry} away, keep it, and try again",
}


# A folder at P.plaintext-migrating with a file system mounted at a folder inside it (storage.MOUNTED_INSIDE, #991):
# "storage-failed", since it may be the protection's own folder, whose rename moved a mount below it along. The code's
# own words named neither the entry nor the mount, and the profile stayed refused at every use (#991 review). These
# name the entry and give no step but to move nothing, the mount included, and see the docs, which say to leave
# everything in place and ask for help: the folder may be an interrupted protection's (known=False), and unmounting
# then trying again would let the "finished" branch delete files the mount had hidden, whose only copy was there (#991
# review, round 2, read from the code; the #1131 policy above). "Nothing was deleted", never "nothing was changed":
# Container.check_root() may have made P.vault 0700 first.
MOUNTED_INSIDE_WORDS = (
    "nothing was deleted: {entry} has a file system mounted at a folder inside it, so it was not settled as this "
    "profile's files set aside by a protection, and Nulavio left everything as it is. Move nothing, the mount included, "
    'and see "An interrupted protection" in Nulavio\'s Vault documentation (https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection)'
)


# A plain profile not protected because a file system is mounted at a folder inside it (storage.MountedInProfile, #991):
# "storage-failed", whose own words ("encrypted storage could not be opened or checked") are about storage a plain profile
# does not have yet and named neither the cause nor the folder (#991 review). These name the mount point. The step is
# safe here, unlike for a staged folder (MOUNTED_INSIDE_WORDS): the refusal comes before anything is moved, so the
# profile is plain and in place, and once that file system is unmounted a protection copies only the profile's own
# files. "Nothing in it was moved or deleted", never "nothing was changed": check_root() may have made a P.vault 0700.
MOUNTED_IN_PROFILE_WORDS = (
    "the profile was not protected: a file system is mounted at {mount}, a folder inside the profile's folder, and a "
    "protection neither copies that file system's files nor deletes them through it. Nothing in the profile's folder "
    "was moved or deleted. To protect it, unmount {mount} first, then try again"
)


# A plain profile not protected because a file system is mounted at its folder P or at P.vault itself
# (storage.MountedAtProfile, #1526): "storage-failed", whose own words ("encrypted storage could not be opened or
# checked") are about storage a plain profile does not have yet and named neither the cause nor the folder. These name
# the mount point. The refusal comes before anything is made or moved, so the profile is plain and in place.
# At P.vault they give the step, as MOUNTED_IN_PROFILE_WORDS do, since it is safe there: Nulavio never mounts anything at
# P.vault itself (its volume at P, a maintenance or new-key mount at a folder inside P.vault), so what is there is a
# file system the person or an administrator put there, and unmounting it is all the step asks; what that does to its
# files is that file system's (a tmpfs keeps nothing), never Nulavio's. A retry then uses the folder under it only when
# it is empty, and one that holds anything is refused ("exists") and kept.
# At P they give no step, and say why: Nulavio cannot tell what is mounted there, and unmounting it may close the only
# copy that opens of the files it shows: the profile's own encrypted volume, still open after its key file P.vault/
# vault.json was lost (the volume needs that key file to open again, Container.mount()), or a tmpfs. Before #1526 that
# refusal gave no step either. Nor do they say to try again, which would protect only the folder under P. "Nothing was
# moved or deleted", never "nothing was changed": check_root() may have made a P.vault 0700; not "nothing in the
# profile's folder", which at P is the mount's.
MOUNTED_AT_PROFILE_WORDS = {
    False: "the profile was not protected: a file system is mounted at {mount}, the profile's folder itself, and a "
    "protection neither copies nor protects the files on it. Nothing was moved or deleted. Unmount nothing until you know "
    "what that file system is: unmounting it may close the only copy that opens of the files it shows",
    True: "the profile was not protected: a file system is mounted at {mount}, the folder its encrypted files would be "
    "kept in. Nothing was moved or deleted. To protect it, unmount {mount} first, then try again",
}


def names_entry(exc: Exception) -> bool:
    """Whether a refusal is said with the entry at P.plaintext-migrating (staging_refused()): the staging codes, and a
    file system mounted inside that folder (storage-failed, #991)."""
    return isinstance(exc, UnsafeStaging) and (exc.code in STAGING_CODES or exc.what == MOUNTED_INSIDE)


def staging_refused(entry: str | Path, what: str, code: str = "staging-refused") -> str:
    """MESSAGES[code] for that entry, as bash reads it back, in one line (#1069, #1140). The profile's own folder is
    named beside it as the entry's name without .plaintext-migrating, as storage makes the entry's name (#1192). A
    file system mounted inside it has words of its own (MOUNTED_INSIDE_WORDS, #991)."""
    entry = Path(entry)
    pasted = _pasted(entry)
    if what == MOUNTED_INSIDE:
        return MOUNTED_INSIDE_WORDS.format(entry=pasted)
    folder = _pasted(entry.with_name(entry.name.removesuffix(".plaintext-migrating")))
    steps = STAGING_STEPS.get(what, STAGING_STEPS[None]).format(entry=pasted)
    return MESSAGES[code].format(entry=pasted, what=what, folder=folder, steps=steps)


def _as_text(path: str) -> str:
    """The path as text that UTF-8 output and a strict JSON parser take: each byte of it that is not UTF-8 (a lone
    surrogate, PEP 383) is written as \\xNN, as doctor._printable writes it (#963)."""
    return re.sub("[\\udc80-\\udcff]", lambda m: f"\\x{ord(m.group()) - 0xDC00:02x}", path)


def refusal(exc: VaultError | StorageError, fallback: str) -> str:
    """The words for a refused command: its MESSAGES entry, or `fallback` for a code with none; an entry refused at
    P.plaintext-migrating names that entry and what it is, so that the person knows what to move away (#1069), and a
    protection refused for a file system mounted inside the profile (#991 review), or at the profile's folder or at
    P.vault (#1526), names that mount point. An unlock whose clean-up left the volume mounted says so (LEFT_OPEN, #1570)."""
    if exc.left_open:
        return LEFT_OPEN.get(exc.code, LEFT_OPEN["storage-failed"])
    if names_entry(exc):
        return staging_refused(exc.entry, exc.what, exc.code)
    if isinstance(exc, MountedInProfile):  # names the mount point (#991 review)
        return MOUNTED_IN_PROFILE_WORDS.format(mount=_pasted(exc.mount))
    if isinstance(exc, MountedAtProfile):
        return MOUNTED_AT_PROFILE_WORDS[exc.at_vault].format(mount=_pasted(exc.mount))
    return MESSAGES.get(exc.code, fallback)


def keyring() -> Keyring:
    # NULAVIO_SECRET_TOOL lets tests use a stand-in; it never weakens anything (same user either way).
    return Keyring(os.environ.get("NULAVIO_SECRET_TOOL") or None)


def read_secret(prompt: str, *, from_stdin: bool, confirm: bool = False) -> str | None:
    """A secret from stdin (scripts), the terminal, or a KDE dialog; None when there is no way to ask."""
    if from_stdin:
        return sys.stdin.readline().rstrip("\n")
    if sys.stdin.isatty():
        first = getpass.getpass(f"{prompt}: ")
        if confirm and getpass.getpass("Again: ") != first:
            raise VaultError("mismatch", "the two entries differ")
        return first
    kdialog = shutil.which("kdialog")
    if kdialog and (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
        result = subprocess.run(
            [kdialog, "--title", "Nulavio", "--password", prompt], capture_output=True, text=True, timeout=300, check=False
        )
        return result.stdout.rstrip("\n") if result.returncode == 0 else None
    return None


def _pasted(path: str | Path) -> str:
    """A path as bash reads it back (profile.shell_quoted), with what that still leaves unprintable (a C1 control other
    than U+0085, a space other than U+0020, a format character such as U+200B or U+FEFF, a private-use or unassigned
    code point) written as its UTF-8 bytes, \\xNN, which `$'...'` reads back the same: one line, no control or escape
    character (#1140). A line separator or a bidi control shell_quoted writes as \\xNN itself (#1078, #1164), and this
    leaves that as it is: nothing is escaped twice."""
    return "".join(c if c.isprintable() else "".join(f"\\x{b:02x}" for b in c.encode()) for c in profile.shell_quoted(Path(path)))


def _again(args, prof: profile.Profile) -> str:
    """The profile as a `nulavio vault` command to paste takes it: --path and its folder when it was chosen so, as
    target() chooses it (a name given beside --path is not looked at), else its name (#1140)."""
    return f"--path {_pasted(prof.path)}" if getattr(args, "path", None) else args.name


def target(args) -> profile.Profile:
    """A launcher profile by name, or any engine profile directory by --path (e.g. one the browser created)."""
    if getattr(args, "path", None):
        # A link loop there is "storage-failed" on every Python, not a traceback (3.11, 3.12) (#1071, #1109).
        path = resolved_folder(Path(args.path).expanduser())
        return profile.Profile(name=path.name, path=path)
    if not args.name:
        raise profile.ProfileError("give a profile name or --path")
    return profile.get(args.name)


def unlock_for_run(prof: profile.Profile, *, password_stdin: bool = False):
    """Unlock with the profile's own methods: the OS keyring if the user chose it, else ask for the password."""
    box = profiles.container(prof)
    methods = {e.method for e in box.load_vault().envelopes()}
    if "os-keyring" in methods and not password_stdin:
        try:
            return profiles.unlock(prof, keyring=keyring())
        except VaultError as exc:
            # An entry refused beside the profile refuses the password the same way: said once (#1121 review). So is an
            # unlock left unlocked after its failed check (#1570): a password cannot pass that check, and its own try
            # would end with other words.
            if "password" not in methods or exc.code in STAGING_CODES or names_entry(exc) or exc.left_open:
                raise
            _err(f"{refusal(exc, exc.code)}; asking for the password instead")
    if "password" not in methods:
        raise VaultError("no-such-method", "unlock with `nulavio vault unlock --recovery`")
    name = printable(prof.name)
    secret = read_secret(f"Password for profile '{name}'", from_stdin=password_stdin)
    if secret is None:
        raise VaultError("cannot-ask", f"profile '{name}' is locked; run `nulavio vault unlock {name}` in a terminal")
    return profiles.unlock(prof, password=secret)


def cmd(args: argparse.Namespace) -> int:
    if args.vault_cmd == "api" and not (tools_available() and sodium.available()):
        try:
            request = json.loads(sys.stdin.read(API_LIMIT) or "{}")
        except ValueError:
            request = {}
        if request.get("op") == "capabilities":
            print(json.dumps({"storage": tools_available(), "sodium": sodium.available(), "keyring": keyring().available()}))
        else:
            print(json.dumps({"error": "storage-unavailable"}))
        return 0
    if not tools_available() and args.vault_cmd not in ("status",):
        _err(
            "encrypted profiles need gocryptfs and FUSE "
            "(run `sudo dnf install gocryptfs fuse3` on Fedora or `sudo apt install gocryptfs fuse3` on Ubuntu)"
        )
        return 1
    if not sodium.available():
        _err(
            "encrypted profiles need libsodium "
            "(run `sudo dnf install libsodium` on Fedora or `sudo apt install libsodium23` on Ubuntu)"
        )
        return 1
    no_core_dumps()
    try:
        return HANDLERS[args.vault_cmd](args)
    except (VaultError, StorageError) as exc:
        _err(refusal(exc, f"{exc.code}: {exc}"))
        return 1
    except profile.ProfileError as exc:
        _err(str(exc))
        return 1


def _create(args) -> int:
    password = None
    if not args.no_password:
        password = read_secret("New profile password", from_stdin=args.password_stdin, confirm=True)
        if password is None:
            _err("no terminal to ask for a password; use --password-stdin")
            return 1
    prof, code = profiles.create(
        args.name, password=password, keyring=keyring() if args.keyring else None, provider=args.provider
    )
    print(f"Encrypted profile '{printable(prof.name)}' created: {printable(str(prof.path))}")
    print("\nRecovery code (shown once; write it down and keep it away from this computer):\n")
    print(f"    {code}\n")
    print("Without your password, keyring or this code the profile cannot be opened. Nulavio has no master key.")
    return 0


def _encrypt(args) -> int:
    """Encrypt an existing profile in place (it must be closed)."""
    prof = target(args)
    if profiles.is_encrypted(prof):
        _err(f"profile '{printable(prof.name)}' is already encrypted")
        return 1
    if not prof.path.is_dir():
        _err(f"no profile directory at {printable(str(prof.path))}")
        return 1
    if prof.running_pid():
        raise profile.ProfileInUse(f"profile '{printable(prof.name)}' is open; close it first")
    password = None if args.no_password else read_secret("New profile password", from_stdin=args.password_stdin, confirm=True)
    if not args.no_password and password is None:
        _err("no terminal to ask for a password; use --password-stdin")
        return 1
    code = _protect(prof, password, with_keyring=args.keyring)
    print(f"Profile '{printable(prof.name)}' is now encrypted and locked.")
    print("The old unencrypted files were deleted; on SSDs and in backups, fragments may remain.")
    print(f"\nRecovery code (shown once):\n\n    {code}\n")
    return 0


def _protect(prof: profile.Profile, password: str | None, *, with_keyring: bool) -> str:
    """Protect an existing profile (`nulavio vault encrypt`, the helper's `encrypt`); returns the recovery code.
    The caller has asked is_encrypted() first, which refuses a P.vault that is a link or not a folder before any
    keyring entry is made (#954). A computer-login entry made here is taken back when the profile did not end up
    protected (profiles.entry_unused()).

    SIGTERM and SIGHUP raise from the start (storage.signals_as_exceptions(), #974): encrypt_existing() turns them into
    exceptions only once it holds the migration lock, so one while the recovery code's key was derived or the lock
    waited for ended the process with the entry made and no key file. A second one during the clean-up still ends it
    there. A stop the process cannot catch (SIGKILL) leaves the entry to the next use of the profile, whose undo of the
    protection takes it back (profiles.container), or to no one when it came before the key file was saved."""
    box = Container(prof.path)
    with signals_as_exceptions():
        vault = Vault.create(box.vault_path)
        made = None
        try:
            if password:
                vault.add_password(password)
            if with_keyring:
                store = keyring()
                made = add_os_keyring(vault, store, label="computer login")
            if not vault.envelopes():
                raise VaultError("no-method", "choose a password, the OS keyring, or both")
            code = vault.add_recovery_code()
            encrypt_existing(prof.path, vault)  # saves the key file itself, once a stop can be undone (#411)
        except BaseException:
            if made is not None and profiles.entry_unused(box, vault):
                take_back(store, made.data["attributes"])  # logged with its envelope when the keyring keeps it (#1323)
            raise
        finally:
            vault.lock()
    return code


def _unlock(args) -> int:
    prof = target(args)
    if not profiles.is_encrypted(prof):
        _err(f"profile '{printable(prof.name)}' is not encrypted")
        return 1
    if args.recovery:
        code = read_secret("Recovery code", from_stdin=args.password_stdin)
        vault = profiles.unlock(prof, recovery_code=code or "")
    elif args.keyring:
        vault = profiles.unlock(prof, keyring=keyring())
    else:
        password = read_secret(f"Password for profile '{printable(prof.name)}'", from_stdin=args.password_stdin)
        vault = profiles.unlock(prof, password=password or "")
    vault.lock()  # the volume stays mounted; the DEK is not kept by the CLI
    print(f"Profile '{printable(prof.name)}' is unlocked until `nulavio vault lock {_again(args, prof)}`.")
    if vault.settled:
        print(f"Note: {SETTLED[vault.settled]}.")
    if vault.settle_warning:
        _err(MESSAGES["not-recorded"])
    return 0


def _lock(args) -> int:
    prof = target(args)
    try:
        profiles.lock(prof, force=args.force)
    except profiles.OtherFileSystem as exc:
        _err(str(exc))  # it names what is mounted at the folder, which the code's usual line does not (#1111)
        return 1
    print(f"Profile '{printable(prof.name)}' is locked.")
    return 0


def _status(args) -> int:
    unreadable: dict[str, str] = {}  # the line said of each entry that cannot be looked at, by name (#1077)
    if args.name or args.path:
        items = [profiles.status(target(args))]
    else:
        items = []
        for prof in profile.list_profiles():
            try:
                items.append(profiles.status(prof))
            except VaultError as exc:
                # One whose P.vault is refused or whose key file cannot be read is said, and the others are still
                # listed (#954, #964 review). An entry refused beside it is named, with what it is (#1069).
                items.append({"profile": prof.name, "error": exc.code})
                if names_entry(exc):
                    items[-1].update(entry=str(exc.entry), what=exc.what)
            except OSError:  # settling an interrupted protection or new key met the file system (#964 review, round 2)
                items.append({"profile": prof.name, "error": "storage-failed"})
        # An entry under a profile's name that cannot be looked at (a link into a folder this user cannot enter, a
        # volume whose daemon is gone): an item of its own, in the JSON too, and the others are still listed (#1077).
        for entry, error in profile.unreadable_profiles():
            items.append({"profile": entry.name, "error": "entry-unreadable", "errno": errno.errorcode.get(error.errno or 0, "")})
            unreadable[entry.name] = profile.unreadable_profile_message(entry, error)
        items.sort(key=lambda item: item["profile"])  # in the order of the folders, as before
    # Folders an older launcher made under a name ending in a line feed: said on stderr, as one line each, so that the
    # listing (and its JSON) keeps its form (#1056 review).
    hidden = [] if args.name or args.path else profile.refused_folders()
    for folder in hidden:
        _err(profile.refused_folder_message(folder))
    refused = bool(hidden) or any("error" in item for item in items)
    if args.json:
        # The refused entry's path as text: a byte of it that is not UTF-8 comes as a lone surrogate (PEP 383), which
        # JSON carries ("\udcff") but a parser that wants text refuses, the whole listing with it. Written as \xNN,
        # as `doctor` does (#963), here only: the text listing below quotes the real path (#1121 review, round 3).
        shown = [{**item, "entry": _as_text(item["entry"])} if "entry" in item else item for item in items]
        print(json.dumps(shown, indent=2))
        return 1 if refused else 0
    for item in items:
        if "error" in item:
            if item["error"] == "entry-unreadable":
                print(f"{printable(item['profile']):16} {unreadable[item['profile']]}")
            elif "entry" in item:
                print(f"{printable(item['profile']):16} {staging_refused(item['entry'], item['what'], item['error'])}")
            else:
                print(f"{printable(item['profile']):16} {MESSAGES.get(item['error'], item['error'])}")
            continue
        if not item["encrypted"]:
            print(f"{printable(item['profile']):16} not encrypted")
            continue
        state = "locked" if item["locked"] else "OPEN (no engine running)" if item["open_without_engine"] else "unlocked"
        if item.get("other_mount"):  # #984: another file system at the profile's folder, never read as its volume
            state += ", other mount"
        methods = ", ".join(m["method"] + (" (new, not confirmed)" if m.get("unconfirmed") else "") for m in item["methods"])
        print(f"{printable(item['profile']):16} {state:26} methods: {methods}   protection: {', '.join(item['protection'])}")
        key = item.get("key") or {}
        if key.get("last_removal"):  # what a removal left behind, and what ends it (ADR 0015)
            print(f"{'':16} a method was removed or replaced on {key['last_removal'][:10]}; a copy of the key file from before")
            print(f"{'':16} still opens the files with it until the profile gets a new key: nulavio vault rekey")
    return 1 if refused else 0


def _change(args) -> int:
    """Add or remove a method: re-authenticate with an existing one first (ADR 0006)."""
    prof = target(args)
    box = profiles.container(prof)
    vault = box.load_vault()
    current = read_secret(f"Current password or recovery code for '{printable(prof.name)}'", from_stdin=args.password_stdin)
    if current is None:
        _err("no way to ask for the current password; use --password-stdin")
        return 1
    _reauth(vault, current)
    code = left = removed = made = None
    try:
        # Every question first: nothing waits for an answer while the volume is mounted.
        new = (
            read_secret("New password", from_stdin=args.password_stdin, confirm=True)
            if args.vault_cmd == "add-password"
            else None
        )
        # Before anything changes: the volume must be there to record the change in (a locked
        # profile is mounted for that alone), or the old key file would open it again.
        with box.recording(vault) as record:
            # Before the change: a computer login removed here has left the vault in memory, and is no key of the copy
            # alone (vault.json holds it too); its key goes once, below (#1339 review).
            only_in_backup = vault.keyring_only_in_backup()
            if args.vault_cmd == "add-password":
                vault.add_password(new or "")
            elif args.vault_cmd == "new-recovery-code":
                code = vault.replace_recovery_code()
            elif args.vault_cmd == "add-keyring":
                made = add_os_keyring(vault, keyring(), label="computer login")
            elif args.vault_cmd == "remove-method":
                env = next((e for e in vault.envelopes() if e.id == args.envelope), None)
                if env is None:
                    _err("no such method; see `nulavio vault status`")
                    return 1
                if env.method == "os-keyring":
                    removed = remove_os_keyring(vault, env.id)
                else:
                    vault.remove(env.id)
            try:
                vault.save()
            except BaseException:
                if removed is not None and (left := _taken_back(vault, removed, args.envelope)):
                    _err(MESSAGES["keyring-left"].format(code=printable(left), envelope=printable(args.envelope)))
                if made is not None:
                    _taken_back(vault, made.data["attributes"], made.id)  # logged when left; the error is the answer
                raise
            unrecorded = _record(record)
            if removed is not None:
                # Once the key file no longer holds it: an item the keyring keeps opens nothing, and is said (#968).
                left = take_back(keyring(), removed)
            _backup_keys_taken_back(vault, only_in_backup)
    finally:
        vault.lock()
    replaced = bool(code and vault.pending_recovery_code())
    if code:  # shown once the change is saved (it is the only copy), whether or not it was recorded
        print("New recovery code (shown once; write it down and keep it away from this computer):")
        print(f"\n    {code}\n")
        if replaced:
            print("Until you type it back, the previous code still opens this profile.")
    if unrecorded:
        _err(MESSAGES["not-recorded"])
    if left:
        _err(MESSAGES["keyring-left"].format(code=printable(left), envelope=printable(args.envelope)))
    if code:
        sys.stdout.flush()  # the code reaches the person before anything waits for an answer
        typed = read_secret("Type the new recovery code to confirm it", from_stdin=args.password_stdin)
        recorded = _confirm_recovery_code(box, typed, code) if typed else None
        if recorded is None:
            _err(MESSAGES["not-confirmed"] if replaced else MESSAGES["first-not-confirmed"])
            return 1
        if not recorded:
            _err(MESSAGES["not-recorded"])
        if replaced:
            print("The previous recovery code no longer opens this profile through Nulavio; a copy of the")
            print("profile's files made before now can still be opened with it.")
    print(f"Profile '{printable(prof.name)}': {args.vault_cmd.replace('-', ' ')} done.")
    if args.vault_cmd == "remove-method" or replaced:
        print(REMOVAL_NOTE)
    return 0


METHOD_NAMES = {"password": "password", "recovery-code": "recovery code", "os-keyring": "computer login", "phone": "phone",
                "combined": "password + phone"}  # fmt: skip


def _named(items: list[dict]) -> str:
    return ", ".join(METHOD_NAMES.get(m["method"], m["method"]) + (f" ({m['label']})" if m.get("label") else "") for m in items)


def _rekey(args) -> int:
    """A new key for the profile's volume (ADR 0015)."""
    prof = target(args)
    box = profiles.container(prof)
    if not box.vault_path.exists():
        _err(f"profile '{printable(prof.name)}' is not encrypted")
        return 1
    space = rekey_space(box)
    print(f"A new key for '{printable(prof.name)}': the profile's files ({space['size'] / 2**20:.0f} MiB) are copied into a new")
    print("encrypted volume, and the old one is deleted. After it, no copy of the key file made before opens")
    print("anything. What stays: the password or recovery code you type now, your computer login and connected")
    print("phones. What goes: every other password, and the recovery code unless it is what you type (make a")
    print("new one right after: `nulavio vault new-recovery-code`).")
    current = read_secret(f"Current password or recovery code for '{printable(prof.name)}'", from_stdin=args.password_stdin)
    if current is None:
        _err("no way to ask for the current password; use --password-stdin")
        return 1
    result = profiles.rekey(prof, current=current, keyring=keyring())
    print(f"Profile '{printable(prof.name)}' has a new key. Still opens it: {_named(result['carried'])}.")
    if result["dropped"]:
        print(f"No longer opens it: {_named(result['dropped'])}.")
    if not any(m["method"] == "recovery-code" for m in result["carried"]):
        print(f"It has no recovery code now. Make one: `nulavio vault new-recovery-code {_again(args, prof)}`.")
    print("Copies of the profile's encrypted files made before now are still opened by the secrets of then.")
    return 0


def _confirm_recovery_code(box, typed: str, shown: str) -> bool | None:
    """The second phase of a replacement: the new code typed back opens it, and the old code goes.
    Returns whether that was recorded, or None when what was typed is not the code this command showed
    (another code that opens the profile is not a confirmation of this one), or that code no longer opens it
    (its replacement was withdrawn meanwhile)."""
    try:
        if normalize_recovery_code(typed) != normalize_recovery_code(shown):
            raise VaultError("wrong-secret", "not the code that was shown")
    except VaultError as exc:
        log_event("vault.recovery-code-not-confirmed", code=exc.code)
        return None
    vault = box.load_vault()
    try:
        vault.unlock_recovery_code(typed)
        if vault.tampered:
            raise VaultError("metadata-tampered")
        with box.recording(vault) as record:
            only_in_backup = vault.keyring_only_in_backup()  # as in _change: before the change
            vault.confirm_recovery_code()
            vault.save()
            recorded = not _record(record)
            _backup_keys_taken_back(vault, only_in_backup)
            return recorded
    except VaultError as exc:
        log_event("vault.recovery-code-not-confirmed", code=exc.code)
        return None
    finally:
        vault.lock()


def _taken_back(vault: Vault, attributes: dict[str, str], envelope_id: str) -> str | None:
    """After a Vault.save() that raised, or one that wrote the copy again without a key only it held (#1339), under
    the same state lock: the computer login's key taken back as after a save, when no key file holds its envelope
    (#968 review, #1323), and take_back()'s code returned.

    save() replaces vault.json.bak, then vault.json, then syncs their folder. Removing the method: a failure at that
    last step leaves both without the envelope, and its key opens nothing there; one earlier leaves it in vault.json,
    and its key is kept (the keyring is not asked). Adding it: a failure before vault.json.bak is replaced leaves both
    without the envelope, and the key just stored goes; one after leaves it in vault.json.bak or in both, and the key
    stays, as the method may open the profile. A file that does not read as a key file may hold it.

    A key kept for vault.json.bak alone (vault.json read, without the envelope) opens the profile only through that
    copy, which stands in for a damaged vault.json, and nothing else names it: vault.keyring-kept logs its envelope (a
    random id, no secret). The next change saved here takes it back (_backup_keys_taken_back(), #1339)."""
    for path in (vault.path, vault.path.with_suffix(vault.path.suffix + ".bak")):
        try:
            held = envelope_id in [e["id"] for e in json.loads(read_key_file(path))["envelopes"]]
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            held = True
        if held:
            if path != vault.path:
                log.event("vault.keyring-kept", envelope=envelope_id)
            return None
    return take_back(keyring(), attributes)


def _backup_keys_taken_back(vault: Vault, envelope_ids: list[str]) -> None:
    """After a change to the unlock methods was saved and recorded, under the same state lock (Container.recording):
    the computer-login keys that only vault.json.bak held before that save (Vault.keyring_only_in_backup(), asked
    before the change, so a method it removes, which vault.json held too, is not one of them and its key goes once:
    add-keyring's save failed between its two writes, logged then as vault.keyring-kept) open nothing once
    the save has written the copy again without them. Each is taken back through _taken_back(), which reads both files
    again first, or logged as vault.keyring-left with its envelope when the keyring keeps it (#1339). After the record,
    as a removed method's key is, so the keyring (which may prompt) never delays it; a save that raised never gets
    here, and takes nothing back."""
    for envelope_id in envelope_ids:
        _taken_back(vault, keyring_attributes(vault.profile_id, envelope_id), envelope_id)


def _record(record) -> bool:
    """Record a saved change inside the volume. The change is already made: a failure here is
    reported next to its result (a new recovery code must still reach the person), not instead."""
    try:
        record()
    except VaultError as exc:
        log_event("vault.change-not-recorded", code=exc.code)
        return True
    return False


# -- helper API for the browser (Shell) ------------------------------------------------------

API_LIMIT = 64 * 1024


def spawn_autolock(prof: profile.Profile) -> None:
    """A detached watcher that locks the profile when its browser instance closes."""
    launcher_dir = Path(__file__).resolve().parents[2]
    bootstrap = "import sys; sys.path.insert(0, sys.argv[1]); from nulavio_launcher.cli import main; sys.exit(main(sys.argv[2:]))"
    subprocess.Popen(
        [sys.executable, "-I", "-c", bootstrap, str(launcher_dir), "vault", "autolock", "--path", str(prof.path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def spawn_phone_session(request: dict, timeout: float = 20.0) -> dict:
    """Start a pairing or phone-unlock helper; return its first answer (the QR payload, or an error)."""
    launcher_dir = Path(__file__).resolve().parents[2]
    bootstrap = "import sys; sys.path.insert(0, sys.argv[1]); from nulavio_launcher.cli import main; sys.exit(main(sys.argv[2:]))"
    helper = subprocess.Popen(
        [sys.executable, "-I", "-c", bootstrap, str(launcher_dir), "vault", "phone-session"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,  # it outlives this API call; it ends by itself
        close_fds=True,
    )
    helper.stdin.write(json.dumps(request).encode())  # secrets travel on a pipe, never in argv
    helper.stdin.close()
    import selectors

    with selectors.DefaultSelector() as selector:
        selector.register(helper.stdout, selectors.EVENT_READ)
        ready = selector.select(timeout)
    line = helper.stdout.readline() if ready else b""
    helper.stdout.close()
    try:
        answer = json.loads(line)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        helper.kill()
        raise VaultError("failed", "the phone session did not start")
    return answer


# What the hold answers before an engine starts (#1108): its refusals by code, anything else as "failed". With
# "storage-failed" for a folder at P.plaintext-migrating with a file system mounted inside it, the entry and what it is
# beside the code too (mounted_inside(), #1532), as the helper's other answers say it since #1493.
HOLD_REFUSALS = frozenset({"locked", "busy", "storage-failed"})


def answer_code(exc: VaultError) -> str:
    """The code the helper answers for a refusal (`_api`, a phone unlock's session): the error's own, or for an unlock
    whose clean-up left the volume mounted, `<code>-left-open` with the check's code when LEFT_OPEN has words for it,
    else "storage-failed-left-open" (#1570). The Shell says each with err_<code>_left_open, the chooser with one notice."""
    if exc.left_open:
        return f"{exc.code if exc.code in LEFT_OPEN else 'storage-failed'}-left-open"
    return exc.code


def mounted_inside(exc: Exception) -> dict:
    """What an answer of the helper's (`_api`) or of `vault hold` says beside "storage-failed" for a folder at
    P.plaintext-migrating with a file system mounted at a folder inside it (storage.MOUNTED_INSIDE, #991): the entry, as
    text, and what it is, as the listing's JSON says them, so that the Shell can say it in words of its own (#1493,
    #1532). Nothing for any other refusal, whose answer stays the code alone."""
    if isinstance(exc, UnsafeStaging) and exc.what == MOUNTED_INSIDE:
        return {"entry": _as_text(str(exc.entry)), "what": exc.what}
    return {}


def spawn_hold(prof: profile.Profile, timeout: float = profiles.LAUNCH_HOLD_WAIT + 10.0) -> dict:
    """The helper's `hold-for-engine` (#1108): a detached `vault hold` that takes the profile's state lock, sees its
    volume open and keeps the lock until an engine holds the profile (profiles.hold_for_engine). Returns its first
    answer, {"held": true} once it holds the lock, or {"error": <code>}; the Shell starts the engine only after the
    first. For "storage-failed" with a file system mounted inside the staged folder, with the entry and what it is
    beside the code (mounted_inside(), #1532), and only as text; anything else the holder says beside a code is dropped.
    A holder that answers nothing in `timeout` is ended, and this fails."""
    launcher_dir = Path(__file__).resolve().parents[2]
    bootstrap = "import sys; sys.path.insert(0, sys.argv[1]); from nulavio_launcher.cli import main; sys.exit(main(sys.argv[2:]))"
    holder = subprocess.Popen(
        [sys.executable, "-I", "-c", bootstrap, str(launcher_dir), "vault", "hold", "--path", str(prof.path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,  # it outlives this API call: it lets the lock go once the engine has the profile
        close_fds=True,
    )
    import selectors

    with selectors.DefaultSelector() as selector:
        selector.register(holder.stdout, selectors.EVENT_READ)
        ready = selector.select(timeout)
    line = holder.stdout.readline() if ready else b""
    holder.stdout.close()
    try:
        answer = json.loads(line)
    except ValueError:
        answer = None
    if isinstance(answer, dict) and answer.get("held") is True:
        return {"held": True}
    if not isinstance(answer, dict) or "error" not in answer:
        holder.kill()
        raise VaultError("failed", "the hold did not start")
    code = answer["error"]
    if not isinstance(code, str) or code not in HOLD_REFUSALS:
        return {"error": "failed"}
    entry, what = answer.get("entry"), answer.get("what")
    if code == "storage-failed" and what == MOUNTED_INSIDE and isinstance(entry, str):
        return {"error": code, "entry": entry, "what": what}
    return {"error": code}


def _reauth(vault, current: str) -> None:
    profiles.reauthenticate(vault, current)


def api_request(request: dict) -> dict:
    """One operation for the Shell. Secrets arrive in the request body (stdin), never in argv."""
    op = request.get("op")
    if op == "capabilities":
        from . import link

        return {"storage": tools_available(), "sodium": sodium.available(), "keyring": keyring().available(),
                "phone": link.avahi_available()}  # fmt: skip
    if op == "phone-session":
        from . import phone_session

        action = request.get("action")
        if action not in ("status", "confirm", "cancel"):
            raise VaultError("bad-request", "action")
        return phone_session.control(str(request.get("session") or ""),
                                     {"action": action, "match": bool(request.get("match"))})  # fmt: skip
    path = request.get("path")
    if not isinstance(path, str) or not path.startswith("/"):
        raise VaultError("bad-request", "path")
    prof = profile.Profile(name=Path(path).name, path=Path(path))
    if op == "status":
        return profiles.status(prof)
    if op == "unlock":
        method = request.get("method")
        secret = request.get("secret")
        if method == "password":
            vault = profiles.unlock(prof, password=str(secret or ""))
        elif method == "recovery-code":
            vault = profiles.unlock(prof, recovery_code=str(secret or ""))
        elif method == "os-keyring":
            vault = profiles.unlock(prof, keyring=keyring())
        else:
            raise VaultError("no-such-method")
        vault.lock()
        if request.get("autolock", True):
            try:
                spawn_autolock(prof)
            except OSError:
                # No watcher would lock it again: fail closed (audit V7), when this unlock mounted the volume. One
                # that found it open answers the error and leaves it open: locking it would undo the unlock that
                # opened it, which keeps the watcher it started, if any (#793, #802).
                if not vault.found_open:
                    profiles.lock(prof)
                raise
        return {"unlocked": True, **({"recovery_code": vault.settled} if vault.settled else {}),
                **({"warning": vault.settle_warning} if vault.settle_warning else {})}  # fmt: skip
    if op == "lock":
        profiles.lock(prof)
        return {"locked": True}
    if op == "lock-on-exit":
        # "Bloquear agora" for the profile that is open in this browser (UX4): the Shell quits the
        # browser next; this watcher locks the volume once the engine is gone, even if none was
        # started at unlock. A second watcher finds it already locked and stops.
        try:
            encrypted = profiles.is_encrypted(prof)
        except StorageError:
            # P.vault refused (#954): an open profile is still closed once its engine is gone, as a lock request
            # closes it; a closed one is refused, and so is another file system mounted at P (#964 review, round 2).
            if not profiles.container(prof, closing=True).serves_own_volume():
                raise
            encrypted = True
        if not encrypted:
            raise VaultError("not-encrypted")
        spawn_autolock(prof)
        return {"watching": True}
    if op == "hold-for-engine":
        # Before the Shell starts an engine on a profile it read as unlocked (#1108): the watcher is kept off it until
        # that engine holds it, or this answers why not ("locked": its volume went away, and the launch becomes an
        # unlock).
        return spawn_hold(prof)
    if op == "phone-pair-start":
        return spawn_phone_session({"kind": "pair", "path": str(prof.path), "current": str(request.get("current") or "")})
    if op == "phone-unlock-start":
        if not profiles.is_encrypted(prof):
            raise VaultError("not-encrypted")
        return spawn_phone_session({
            "kind": "unlock", "path": str(prof.path), "envelope": request.get("envelope"),
            "password": request.get("password"), "autolock": request.get("autolock", True),
        })  # fmt: skip
    if op == "forget":
        # Before the browser deletes a protected profile: drop its keys, so what is left is unreadable.
        box = profiles.container(prof)
        if box.mounted() or prof.running_pid():
            raise VaultError("unlocked", "lock the profile first")
        if any(prof.path.iterdir()):
            raise VaultError("mountpoint-not-empty")
        box.check_root()  # never through a P.vault that is a link to another folder (#841)
        if (box.root / REKEY).exists():
            # A new key that was interrupted and not settled yet (its state lock refused, say): a copy may still be
            # mounted under rekey/, and nothing is deleted through a volume (#952 review, round 3).
            raise StorageError("storage-failed", "an interrupted new key is not settled yet")
        # Anything mounted at or in P.vault (a maintenance mount, another file system of the user's) is not the key
        # file's to delete through (#991): refused before anything is removed, read strictly, with a code of its own
        # ("vault-folder-mounted"), whose words say to unmount it and delete the profile again; "busy" would be said as
        # "try again in a moment", which no wait fixes. One mounted there after this look is refused by the deletion
        # itself, which goes through handles and stops at a mount point, with it and what is left kept: "busy", as for
        # the other clean-ups, and the next forget meets it at this look and names it (Settings asks forget only while
        # vault.json is there, which that first try may have deleted).
        try:
            vault_folder = box.root.parent.resolve() / box.root.name
            inside = any(Path(mount).is_relative_to(vault_folder) for mount in mounted_paths(strict=True))
        except (OSError, RuntimeError) as exc:
            raise StorageError("storage-failed", f"the mount table could not be read ({type(exc).__name__})") from None
        if inside:
            raise StorageError(
                "vault-folder-mounted", "a file system is mounted in the profile's vault folder: nothing was deleted"
            )
        _remove_tree(box.root, code="busy")
        os.chmod(prof.path, 0o700)
        log_event("vault.forget", profile=prof.name)
        return {"forgotten": True}
    if op == "encrypt":
        if profiles.is_encrypted(prof):
            raise VaultError("exists")
        if prof.running_pid():
            raise profile.ProfileInUse("in-use")
        password = str(request["password"]) if request.get("password") else None
        return {"recovery_code": _protect(prof, password, with_keyring=bool(request.get("keyring")))}
    if op == "rekey-check":
        # What a new key would need, before anything is asked (ADR 0015).
        box = profiles.container(prof)
        if not box.vault_path.exists():
            raise VaultError("not-encrypted")
        return {**rekey_space(box), "locked": not box.mounted(), "running": bool(prof.running_pid())}
    if op == "rekey":
        result = profiles.rekey(prof, current=str(request.get("current") or ""), keyring=keyring())
        return {"done": True, "carried": result["carried"], "dropped": result["dropped"]}
    if op in ("new-recovery-code", "confirm-recovery-code", "add-password", "add-keyring", "remove-method"):
        box = profiles.container(prof)
        vault = box.load_vault()
        _reauth(vault, str(request.get("current") or ""))
        try:
            result: dict = {"done": True}
            removed = made = None
            with box.recording(vault) as record:  # as in _change: the volume first, locked or not
                only_in_backup = vault.keyring_only_in_backup()  # as in _change: before the change
                if op == "new-recovery-code":
                    result["recovery_code"] = vault.replace_recovery_code()
                elif op == "confirm-recovery-code":
                    vault.confirm_recovery_code()  # `current` was the new code: the old one goes
                elif op == "add-password":
                    vault.add_password(str(request.get("password") or ""))
                elif op == "add-keyring":
                    made = add_os_keyring(vault, keyring(), label="computer login")
                else:
                    env = next((e for e in vault.envelopes() if e.id == request.get("envelope")), None)
                    if env is None:
                        raise VaultError("not-found")
                    if env.method == "os-keyring":
                        removed = remove_os_keyring(vault, env.id)
                    else:
                        vault.remove(env.id)
                try:
                    vault.save()
                except BaseException:
                    if removed is not None:
                        _taken_back(vault, removed, env.id)  # logged when left; the answer is the error
                    if made is not None:
                        _taken_back(vault, made.data["attributes"], made.id)  # as in _change (#1323)
                    raise
                if _record(record):
                    result["warning"] = "not-recorded"
                if removed is not None:
                    # As in _change: after the save, and a key the keyring keeps is no failure (#968). Its own field,
                    # never `warning`, which the pages read as "not recorded".
                    left = take_back(keyring(), removed)
                    if left:
                        result["keyring_left"] = left
                _backup_keys_taken_back(vault, only_in_backup)
        finally:
            vault.lock()
        return result
    raise VaultError("bad-request", "op")


def _api(args) -> int:
    raw = sys.stdin.read(API_LIMIT + 1)
    try:
        if len(raw) > API_LIMIT:
            raise VaultError("bad-request", "too large")
        request = json.loads(raw)
        if not isinstance(request, dict):
            raise VaultError("bad-request")
        result = api_request(request)
    except (VaultError, StorageError) as exc:
        # A file system mounted inside the staged folder (#991) is "storage-failed" with the entry and what it is
        # beside it (mounted_inside(), #1493). Any other "storage-failed" stays the code alone. An unlock whose clean-up
        # left the volume mounted has a code of its own (answer_code(), #1570).
        result = {"error": answer_code(exc), **mounted_inside(exc)}
    except profile.ProfileInUse:
        result = {"error": "in-use"}
    except (profile.ProfileError, ValueError, OSError) as exc:
        result = {"error": "failed", "detail": type(exc).__name__}
    print(json.dumps(result))
    return 0


def _phone_session(args) -> int:
    from . import phone_session

    return phone_session.main()


def _autolock(args) -> int:
    prof = target(args)
    profiles.autolock(prof, grace=args.grace)
    return 0


def _hold(args) -> int:
    """`vault hold`, started by the helper's `hold-for-engine` (spawn_hold): one JSON line, {"held": true} once it holds
    the profile's state lock with its volume open, or {"error": <code>}; then, held, it waits for the engine (#1108).
    "storage-failed" for a file system mounted inside the staged folder says the entry and what it is beside the code,
    as the helper's `status` and `unlock` do (mounted_inside(), #1532)."""
    answered = False
    said: dict = {}

    def ready() -> None:
        nonlocal answered
        print(json.dumps({"held": True}), flush=True)
        answered = True
        sys.stdout.close()  # the helper reads one line: nothing more is written

    try:
        profiles.hold_for_engine(target(args), ready=ready)
    except (VaultError, StorageError) as exc:
        code = exc.code
        said = mounted_inside(exc)
    except (profile.ProfileError, OSError, ValueError):
        code = "failed"
    else:
        return 0
    if not answered:
        with contextlib.suppress(OSError):  # the helper gone: nothing to tell
            print(json.dumps({"error": code, **said}), flush=True)
    return 0


HANDLERS = {
    "api": _api,
    "autolock": _autolock,
    "hold": _hold,
    "phone-session": _phone_session,
    "create": _create,
    "encrypt": _encrypt,
    "unlock": _unlock,
    "lock": _lock,
    "status": _status,
    "add-password": _change,
    "new-recovery-code": _change,
    "add-keyring": _change,
    "remove-method": _change,
    "rekey": _rekey,
}


def add_parser(sub) -> None:
    p = sub.add_parser("vault", help="encrypted profiles: create, unlock, lock, recovery")
    vsub = p.add_subparsers(dest="vault_cmd", required=True)
    q = vsub.add_parser("create", help="create a new encrypted profile")
    q.add_argument("name")
    q.add_argument("--keyring", action="store_true", help="also unlock with your computer login (system keyring)")
    q.add_argument("--no-password", action="store_true", help="no profile password (needs --keyring)")
    q.add_argument("--provider", default="builtin")
    q.add_argument("--password-stdin", action="store_true", help="read secrets from stdin, one per line")
    q = vsub.add_parser("encrypt", help="encrypt an existing, closed profile in place")
    q.add_argument("name", nargs="?")
    q.add_argument("--path", help="an engine profile directory instead of a launcher profile name")
    q.add_argument("--keyring", action="store_true")
    q.add_argument("--no-password", action="store_true")
    q.add_argument("--password-stdin", action="store_true")
    q = vsub.add_parser("unlock", help="unlock an encrypted profile until you lock it")
    q.add_argument("name", nargs="?")
    q.add_argument("--path")
    q.add_argument("--recovery", action="store_true")
    q.add_argument("--keyring", action="store_true")
    q.add_argument("--password-stdin", action="store_true")
    q = vsub.add_parser("lock", help="lock an encrypted profile")
    q.add_argument("name", nargs="?")
    q.add_argument("--path")
    q.add_argument("--force", action="store_true", help="close the profile's browser window first")
    q = vsub.add_parser("status", help="which profiles are encrypted, locked, and how they unlock")
    q.add_argument("name", nargs="?")
    q.add_argument("--path")
    q.add_argument("--json", action="store_true")
    for name, text in (
        ("add-password", "add a password"),
        ("new-recovery-code", "replace the recovery code"),
        ("add-keyring", "also unlock with your computer login"),
    ):
        q = vsub.add_parser(name, help=text)
        q.add_argument("name", nargs="?")
        q.add_argument("--path")
        q.add_argument("--password-stdin", action="store_true")
    q = vsub.add_parser("remove-method", help="remove one unlock method (see status for ids)")
    q.add_argument("name", nargs="?")
    q.add_argument("--path")
    q.add_argument("envelope")
    q.add_argument("--password-stdin", action="store_true")
    q = vsub.add_parser("rekey", help="a new key for the profile: what was removed stops opening old copies of the key file")
    q.add_argument("name", nargs="?")
    q.add_argument("--path")
    q.add_argument("--password-stdin", action="store_true")
    vsub.add_parser("api", help=argparse.SUPPRESS)  # JSON on stdin/stdout, used by the browser
    vsub.add_parser("phone-session", help=argparse.SUPPRESS)  # one pairing or phone unlock; started by `api`
    q = vsub.add_parser("autolock", help=argparse.SUPPRESS)
    q.add_argument("name", nargs="?")
    q.add_argument("--path")
    q.add_argument("--grace", type=float, default=120.0)
    q = vsub.add_parser("hold", help=argparse.SUPPRESS)  # keeps the watcher off while the Shell starts an engine; by `api`
    q.add_argument("--path", required=True)
    p.set_defaults(func=cmd)
