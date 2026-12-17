"""Command-line interface of the `nulavio` tools: profiles, the Vault, the AI Bridge and diagnostics."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

from . import __version__, confine, connect, doctor, extensions, guard, log, paths, profile, temporary
from . import engine as engine_mod
from . import prefs as prefs_mod

DEFAULT_PROFILE = "default"


def _out(message: str = "") -> None:
    print(message)


def _err(message: str) -> None:
    print(f"nulavio: {message}", file=sys.stderr)


def _profile_display(text: str) -> str:
    """Keep a path's line feed inside its profile row or diagnostic. A shell_quoted recovery command already
    spells LF as backslash-n; leave every other character in its arguments alone."""
    return text.replace("\n", r"\n")


def _confirm(question: str, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        _err("not a terminal; re-run with --yes to accept the plan shown above")
        return False
    answer = input(f"{question} [Y/n] ").strip().lower()
    return answer in {"", "y", "yes", "s", "sim"}


def _short_hash(digest: str) -> str:
    return f"{digest[:8]}…{digest[-8:]}"


def _launcher_path() -> Path:
    return paths.repo_root() / "bin" / "nulavio"


# -- commands -------------------------------------------------------------


def cmd_setup(args: argparse.Namespace) -> int:
    eng = engine_mod.find_engine()
    engine_mod.check_supported(eng)
    engine_mod.require_nulavio(eng)
    prof = profile.get(args.profile)
    if prof.exists():
        _err(_profile_display(f"profile '{prof.name}' already exists at {prof.path}"))
        return 1
    lock = extensions.load_lock()
    ublock = lock["ublock-origin"]
    providers = profile.load_providers()["providers"]
    if args.provider not in providers:
        _err(f"unknown provider '{args.provider}' (choose: {', '.join(providers)})")
        return 2
    baseline = profile.baseline_prefs()
    _out("Nulavio — setup\n")
    _out(f"  Engine     {eng.label} ({eng.path})")
    _out(f"  Profile    {prof.path}")
    _out("             new directory, mode 0700, separate from any Firefox profile")
    _out(f"  Defaults   {len(baseline)} privacy/security preferences (list: `nulavio prefs explain`)")
    if args.no_ublock:
        _out("  Filter     none (--no-ublock). Engine tracking protection (Strict) still applies.")
    else:
        _out(f"  Filter     {ublock.name} {ublock.version} from addons.mozilla.org")
        _out(f"             sha256 {_short_hash(ublock.sha256)}, Mozilla signature verified by the engine")
        _out("             removable any time in Add-ons; per-site off switch in its toolbar button")
    _out(f"  Passwords  {providers[args.provider]['label']}")
    if eng.builtin_theme:
        _out("  Theme      Nulavio Horizon, built into this engine")
    _out("  Network    no telemetry; on its own, the browser contacts no Nulavio server\n")
    if not _confirm("Create this profile?", args.yes):
        return 1
    prof = profile.create(args.profile, provider=args.provider)
    if not args.no_ublock:
        extensions.install(ublock, prof.path)
        _out(f"✓ {ublock.name} {ublock.version} verified and placed in the profile")
        _out("  Some engines (Mozilla's own builds) ask before enabling newly added extensions:")
        _out("  if so, approve it from the ☰ menu on first start. Nulavio never bypasses that prompt.")
    if args.install_provider_extension:
        _install_provider_extension(prof, args.provider)
    _out(f"✓ profile '{prof.name}' ready. Start it with: {_launcher_path()} run")
    return 0


def _install_provider_extension(prof: profile.Profile, provider_key: str) -> None:
    provider = profile.load_providers()["providers"][provider_key]
    key = provider.get("extension")
    if not key:
        return
    entry = extensions.load_lock()[key]
    extensions.install(entry, prof.path)
    _out(f"✓ official {entry.name} {entry.version} verified (sha256 {_short_hash(entry.sha256)}) and placed in the profile")


def _filter_context(prof: profile.Profile) -> dict[str, str]:
    lock = extensions.load_lock()
    ublock = lock["ublock-origin"]
    for ext in extensions.installed_in_profile(prof.path):
        if ext["id"] == ublock.id:
            # One not registered yet is the pinned file; a registered one whose version is unknown shows no version.
            version = ext["version"] or ("" if ext["registered"] else ublock.version)
            return {"filter": f"{ublock.name} {version}".strip(), "filter_state": extensions.state_of(ext)}
    return {"filter": "", "filter_state": "absent"}


def cmd_run(args: argparse.Namespace) -> int:
    eng = engine_mod.find_engine()
    engine_mod.check_supported(eng)
    engine_mod.require_nulavio(eng)
    if args.temporary:
        return _run_temporary(args, eng)
    prof = profile.get(args.profile)
    from .vault import cli as vault_cli
    from .vault import profiles as vault_profiles
    from .vault.storage import StorageError

    try:
        # A P.vault that is a link or not a folder is refused here, never run as a plain profile (#954).
        # The second look too: one put back in between is said the same way (#964 review).
        box = vault_profiles.container(prof) if vault_profiles.is_encrypted(prof) else None
    except StorageError as exc:
        _err(vault_cli.refusal(exc, str(exc)))  # an entry refused beside the profile is named (#1069)
        return 1
    gocryptfs = other = False
    if box is not None:
        try:
            # Open only with a gocryptfs volume alone at P, by the mount table's type field, from one read of it
            # (#984): the engine is never started on another file system mounted there (SSHFS, say), alone or over the
            # volume, nor on another encrypted folder's volume alone there (its source is not P.vault/cipher, #1438).
            # A strict read, as the last look's: a mount table that cannot be read (ENOMEM) is not taken for a
            # locked profile, and a P that cannot be resolved (EACCES, ENOENT, a link loop) is not looked up as given
            # nor a traceback (#1050).
            gocryptfs, other = box.mount_kinds(strict=True)
        except (OSError, RuntimeError) as exc:
            _refuse_unchecked(prof, exc)
            return 1
    if other:
        _refuse_other_mount(prof)
        return 1
    locked = box is not None and not gocryptfs
    if locked:
        return _run_encrypted(args, eng, prof, box)
    return _run(args, eng, prof, box=box, coordinate=True)


def _refuse_other_mount(prof) -> None:
    _err(f"another file system is mounted at the folder of protected profile '{prof.name}'; nothing was started")


def _refuse_unchecked(prof, exc: Exception, when: str = "") -> None:
    """A look at P that could not be made: the mount table unreadable, or P unresolvable (#1042 review, #1050), a link
    loop there included (storage.UnresolvedFolder, #1071)."""
    from .vault.storage import check_detail

    detail = check_detail(exc)
    _err(f"could not check the folder of protected profile '{prof.name}'{when} ({detail}); nothing was started")


def _run_encrypted(args: argparse.Namespace, eng, prof, box) -> int:
    """Locked profile: unlock, run the engine as a child, lock again when it exits (ADR 0006: lock)."""
    from .vault import cli as vault_cli
    from .vault import profiles as vault_profiles
    from .vault.core import VaultError
    from .vault.storage import StorageError

    core_limit = vault_cli.no_core_dumps()  # this process holds the password and the DEK for a moment
    try:
        vault = vault_cli.unlock_for_run(prof, password_stdin=args.password_stdin)
    except (VaultError, StorageError) as exc:
        _err(vault_cli.refusal(exc, str(exc)))
        return 1
    vault.lock()  # the DEK is not needed while the volume is mounted
    if vault.settled:  # a recovery code replacement left unfinished, settled by this unlock (#187)
        _err(f"note: {vault_cli.SETTLED[vault.settled]}")
    if vault.settle_warning:
        _err(vault_cli.MESSAGES["not-recorded"])
    vault_cli.restore_core_limit(core_limit)  # the engine keeps the system's own setting
    try:
        return _run(args, eng, prof, supervise=True, box=box, coordinate=True)
    finally:
        try:
            vault_profiles.lock(prof, after_exit=True)
        except Exception as exc:
            _err(f"could not lock profile '{prof.name}': {exc}")


def _run_temporary(args: argparse.Namespace, eng) -> int:
    """A new temporary profile: run the engine as a child, delete the profile when it exits."""
    temp = temporary.create()
    try:
        if not eng.builtin_theme and not args.no_ublock:
            # The Nulavio build installs uBlock Origin by policy; distribution Firefox gets the pinned copy.
            extensions.install(extensions.load_lock()["ublock-origin"], temp.path)
        where = (
            "in memory"
            if temp.in_memory and not temp.swap_on_disk
            else ("in memory (may reach swap on disk)" if temp.in_memory else "in a temporary folder on disk")
        )
        _out(f"Temporary profile, kept {where}; deleted when Nulavio closes.")
        return _run(args, eng, temp.profile, supervise=True)
    finally:
        try:
            temporary.remove(temp.path)
        except (OSError, temporary.TemporaryError) as exc:
            _err(f"could not delete the temporary profile: {exc}")
        temp.release()


def _guard_allows(args: argparse.Namespace, prof, findings: list[guard.Finding] | None = None) -> bool:
    """Report the Guard's findings on the profile's prefs (`findings`, when the audit has run already); False when a
    critical one refuses the start."""
    if findings is None:
        findings = guard.audit(prof.path)
    for finding in findings:
        if finding.severity != "info":
            _err(f"guard [{finding.severity}] {finding.pref}={finding.actual!r}: {finding.message}")
    critical = [f for f in findings if f.severity == "critical"]
    if critical and not args.allow_weakened:
        _err("refusing to start a profile with critical findings; fix them or pass --allow-weakened")
        log.event("launch.refused", profile=prof.name, critical=[f.pref for f in critical])
        return False
    return True


def _unenterable(prof) -> str | None:
    """The profile's folder, quoted as bash reads it back, when its mode does not let its owner enter it (0600, 0400),
    else None. Read from the mode, as doctor does (#1290), so root is told the same. A locked protected profile's
    folder (0500, I8) can be entered."""
    if prof.path.exists() and not prof.path.stat().st_mode & stat.S_IXUSR:
        return profile.shell_quoted(prof.path)
    return None


def _unenterable_meta(prof) -> str | None:
    """The profile's nulavio/ folder, quoted as bash reads it back, when it is a folder whose mode does not let its
    owner enter it (0600, 0400), else None (#1302). Asked once the profile's folder can be entered. Its own entry, as
    doctor looks at it: a link or a file there is not told to be chmod-ed, which through a link would change the
    folder it leads to; it goes on to what `_run` says of it today."""
    try:
        st = prof.meta_dir.lstat()
    except OSError:
        return None
    if stat.S_ISDIR(st.st_mode) and not st.st_mode & stat.S_IXUSR:
        return profile.shell_quoted(prof.meta_dir)
    return None


def _run(args: argparse.Namespace, eng, prof, supervise: bool = False, box=None, coordinate: bool = False) -> int:
    """Prepare the profile, audit it and start the engine on it. `box`: a protected profile's container, whose folder
    is looked at once more right before the engine is started (#1013).

    `coordinate` (a saved profile, not a temporary one), with --confined: the protection's lock beside the profile is
    held from before anything in it is looked at until the confined engine holds the profile's own lock (#1561). The
    engine inside bubblewrap cannot see or take that lock itself, so a protection or an undo of an interrupted one
    waits for this start, or this start for it (vault.storage.hold_for_start)."""
    hold = None
    if coordinate and getattr(args, "confined", False):
        from .vault import cli as vault_cli
        from .vault import storage

        try:
            hold = storage.hold_for_start(prof.path, protected=box is not None)
        except storage.StorageError as exc:
            _err(vault_cli.refusal(exc, str(exc)))
            log.event("launch.refused", profile=prof.name, code=exc.code)
            return 1
    try:
        return _start(args, eng, prof, supervise, box, hold)
    finally:
        if hold is not None:
            hold.release()


def _start(args: argparse.Namespace, eng, prof, supervise: bool, box, hold) -> int:
    """_run()'s start, under `hold` when it has one."""
    quoted = _unenterable(prof)
    if quoted:
        # Before anything in it is looked at: Python 3.12's exists() raises there, and newer ones would call the
        # folder missing (#1294). A protected profile comes here unlocked, its volume mounted over the 0500 folder.
        _err(f"{quoted}: this profile folder cannot be entered, so it cannot be started; run `chmod 0700 {quoted}`")
        return 1
    quoted = _unenterable_meta(prof)
    if quoted:
        # The same one level down: exists() below reads nulavio/settings.json (#1302).
        _err(f"{quoted}: this profile's nulavio folder cannot be entered, so it cannot be started; run `chmod 0700 {quoted}`")
        return 1
    if not prof.exists():
        _err(f"profile '{prof.name}' does not exist yet; run `nulavio setup` first")
        return 1
    pid = prof.running_pid()
    if pid is not None:
        # An open profile is not prepared again: its files as they are now are audited before anything else.
        findings = guard.audit(prof.path)
        # It may have closed during the audit: then it is started afresh, prepared and audited below, and this audit
        # neither refuses nor is reported, a critical user.js line it found being one preparing may remove (#805).
        pid = prof.running_pid()
        if pid is not None and not _guard_allows(args, prof, findings):
            return 3
    command = engine_mod.build_command(eng, prof.path, url=args.url, private=args.private)
    confined = bool(getattr(args, "confined", False))
    if confined and pid is not None:
        # The engine would hand this request to the running instance, which is not confined by this command.
        _err(f"profile '{prof.name}' is already open; close it, then start it again with --confined")
        return 1
    applied: list[str] = []
    if pid is None:
        try:
            # user.js is replaced below, before the audit: one the audit refused (a symlink, a FIFO, another
            # user's file) still stops the start, and is left as it is.
            paths.read_private_file(prof.path / "user.js")
        except FileNotFoundError:
            pass
        locale = prof.load_settings().get("locale", "en")
        if locale != "en":
            profile.sync_langpack(prof, engine_mod.langpack(eng, locale))
        applied = profile.prepare_for_launch(prof, {"engine": eng.label, **_filter_context(prof)})
        # After the launcher has written prefs.js and replaced user.js: the Guard audits the prefs the engine is
        # about to load, not a user.js line that is gone at start (#704). A refusal leaves the profile prepared.
        if not _guard_allows(args, prof):
            return 3
    if confined:
        # Only once the Guard allows the start: setting up the confinement makes the Downloads folder.
        try:
            command = confine.wrap(command, profile_dir=prof.path, engine_dir=eng.path.resolve().parent, supervised=supervise)
        except confine.ConfineError as exc:
            _err(str(exc))
            return 1
    if pid is None:
        # Preparing checked the lock, and the audit and the confinement came after it: a profile another start
        # opened meanwhile is refused as in use, as it was when preparing came last.
        prof.require_not_running()
    if box is not None:
        # cmd_run looked at P before the unlock, preparing and the audit: another file system mounted over the volume
        # since (SSHFS, say) is what the engine would open by that path, and a `nulavio vault lock` meanwhile leaves
        # it the bare, read-only folder. Asked again as the last step before the start, after the in-use check and a
        # supervised unlock too, each in one line. This narrows the gap to the engine's own start, it does not close
        # it: the engine gets a path, not the volume (vault-and-unlock.md, #1013, #1042 review).
        try:
            # A strict read: a mount table that cannot be read (ENOMEM) is not taken for a locked profile, P met as a
            # link loop (storage.UnresolvedFolder, on every Python: #1071) is no traceback (round 2), and a P
            # that cannot be resolved (its folder made unreachable after preparing: EACCES) is not looked up as given
            # (#1050).
            gocryptfs, other = box.mount_kinds(strict=True)
        except (OSError, RuntimeError) as exc:
            _refuse_unchecked(prof, exc, " before it started")
            return 1
        if other:
            _refuse_other_mount(prof)
            return 1
        if not gocryptfs:
            _err(f"protected profile '{prof.name}' was locked before it could start; nothing was started")
            return 1
    if pid is None:
        log.event(
            "launch", profile=prof.name, engine=eng.label, private=args.private, url_given=bool(args.url), seeded=len(applied),
            confined=confined,
        )  # fmt: skip
    else:
        # The engine forwards the request to the instance already using this profile.
        log.event("launch.forward", profile=prof.name, private=args.private, url_given=bool(args.url))
    if args.dry_run:
        # Quoted for a POSIX shell: a path with a space in it reads back as one argument, in a shell or with
        # shlex.split (the integration harness, #956). A command with nothing to quote reads as it did.
        _out(shlex.join(command))
        return 0
    if supervise or confined:
        # Supervised: the volume must stay mounted exactly as long as the engine runs. Confined: the launcher holds the
        # protection's lock until the engine holds the profile's (#1561), and stays bubblewrap's parent until it exits;
        # unsupervised, it returns bubblewrap's exit status, and that browser (a plain profile's, or an unlocked protected
        # one's) still outlives Ctrl+C and a closed terminal (its own session).
        output = None if args.engine_output else subprocess.DEVNULL
        previous = {}
        interrupted: list[int] = []
        waited = (signal.SIGINT, signal.SIGHUP)
        try:
            if hold is not None and not supervise:
                # A Ctrl+C, or a closed terminal (SIGHUP, which bubblewrap and the engine do not get: each is in a
                # session of its own), before the hand-over waits for it, so the lock is let go under our engine rather
                # than left with bubblewrap until the browser closes (R97). Only a second Ctrl+C before the hand-over
                # stops waiting (not one while the handed-over lock is let go). A SIGHUP never does: a closed terminal
                # can send it twice (bash resends it to its jobs, and the kernel sends one when the session leader
                # exits). The status is 128 plus the first signal's number. One the launcher was started with ignored
                # (nohup) stays ignored. A Python handler: the engine does not inherit it.
                def wait_for_hand_over(signum, _frame):
                    if signum == signal.SIGINT and signal.SIGINT in interrupted and not hold.handed:
                        raise KeyboardInterrupt
                    interrupted.append(signum)

                for sig in waited:
                    if signal.getsignal(sig) is not signal.SIG_IGN:
                        previous[sig] = signal.signal(sig, wait_for_hand_over)
            child = confine.start(command, hold, env=engine_mod.launch_env(), stdout=output, stderr=output,
                                  start_new_session=True)  # fmt: skip
            if supervise:
                previous = {sig: signal.signal(sig, lambda *_: child.terminate()) for sig in (signal.SIGINT, signal.SIGTERM)}
            if hold is not None:
                hold.hand_over()
            if not supervise:
                for sig in waited:
                    if sig in previous:
                        signal.signal(sig, previous.pop(sig))
            if interrupted and child.poll() is None:
                # Stopped before the hand-over, now done (or no lock to hand over): the browser goes on. One whose
                # bubblewrap exited first goes on below, to its exit status.
                return 128 + interrupted[0]
            child.wait()
        except KeyboardInterrupt:
            # Unsupervised: a second Ctrl+C before the hand-over (the status is still 128 plus the first signal's number:
            # 129 after a SIGHUP), or one once it is done; the browser goes on. `interrupted` is only filled before the
            # hand-over of an unsupervised start.
            # Supervised, a Ctrl+C ends the engine through the handlers above, but one inside confine.start() or before
            # they are in place lands here too, and the engine is left running while the volume is locked, or the
            # temporary profile removed, behind it: a window that was there before #1561 (the same KeyboardInterrupt
            # went up through the same finally blocks), not changed here.
            return 128 + interrupted[0] if interrupted else 130
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        log.event("engine.exit", profile=prof.name, code=child.returncode)
        if supervise:
            return 0
        return child.returncode if child.returncode >= 0 else 128 - child.returncode
    if not args.engine_output:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
    os.execve(command[0], command, engine_mod.launch_env())  # noqa: S606 - argv is allow-listed by build_command()
    return 0  # pragma: no cover


def cmd_profile(args: argparse.Namespace) -> int:
    if args.profile_cmd == "list":
        damaged = False
        for prof in profile.list_profiles():
            try:
                # A link, the settings file or its folder, is read too, so that it is refused, even one that leads nowhere.
                # The folder first, and before anything through it: on Python 3.11 to 3.13 a look through a link into
                # a folder this user cannot enter raises PermissionError, which would name the file, not the link (#947).
                link = prof.meta_dir.is_symlink() or prof.settings_path.is_symlink()
                settings = prof.load_settings() if link or prof.exists() else {}
            except (profile.ProfileError, paths.UnsafePathError, OSError) as exc:
                # One damaged profile is reported, and the others are still listed (#675).
                _err(_profile_display(str(exc)))
                settings, damaged = {}, True
            state = "running" if prof.running_pid() else "stopped"
            row = f"{prof.name:16} provider={settings.get('provider', '?'):12} {state:8} {prof.path}"
            _out(_profile_display(row))
        for entry, error in profile.unreadable_profiles():  # one line each, and the others are listed above (#1077)
            _err(profile.unreadable_profile_message(entry, error))
            damaged = True
        for folder in profile.refused_folders():  # made by an older launcher; not listed above, but not hidden either
            _err(profile.refused_folder_message(folder))
            damaged = True
        return 1 if damaged else 0
    prof = profile.get(args.name)
    if args.profile_cmd == "path":
        _out(str(prof.path))
        return 0
    if args.profile_cmd == "delete":
        if not args.yes:
            _err(_profile_display(f"this permanently deletes {prof.path} (history, cookies, saved logins). Re-run with --yes"))
            return 1
        profile.delete(prof)
        _out(f"deleted profile '{prof.name}'")
        return 0
    return 2


def cmd_extensions(args: argparse.Namespace) -> int:
    lock = extensions.load_lock()
    if args.ext_cmd == "list":
        prof = profile.get(args.profile)
        quoted = _unenterable(prof)
        if quoted:
            # Nothing in it can be read, and every pin would be listed as absent (#1293).
            _err(f"{quoted}: this profile folder cannot be entered, so its extensions cannot be read; run `chmod 0700 {quoted}`")
            return 1
        installed = {e["id"]: e for e in extensions.installed_in_profile(prof.path)} if prof.path.exists() else {}
        for entry in lock.values():
            state = installed.get(entry.id)
            status = "-" if not state else ("active" if state["active"] else "pending" if not state["registered"] else "disabled")
            _out(f"{entry.key:18} {entry.version:12} {entry.role:20} {status:9} sha256 {_short_hash(entry.sha256)}")
        for ext_id, state in installed.items():
            if ext_id not in {e.id for e in lock.values()}:
                _out(f"{'(unpinned)':18} {state['version'] or '?':12} {state['name']}")
        damaged = sorted(ext_id for ext_id, state in installed.items() if state["malformed"])
        for ext_id in damaged:
            # Quoted with its control characters escaped: the id comes from a file the browser writes, and a line
            # break in it would split this message or start one that looks like another (round 3).
            _err(f"extensions.json of profile '{prof.name}': the entry {ext_id!r} has a name or version that is not text")
        return 1 if damaged else 0
    if args.ext_cmd == "fetch":
        keys = args.keys or list(lock)
        for key in keys:
            entry = lock[key]
            path = extensions.fetch(entry)
            _out(f"✓ {entry.key} {entry.version} verified → {path}")
        return 0
    if args.ext_cmd == "install":
        prof = profile.get(args.profile)
        prof.require_not_running()
        entry = lock[args.key]
        extensions.install(entry, prof.path)
        _out(
            f"✓ {entry.name} {entry.version} verified (sha256 {_short_hash(entry.sha256)}); active on next start of '{prof.name}'"
        )
        return 0
    return 2


def cmd_provider(args: argparse.Namespace) -> int:
    prof = profile.get(args.profile)
    providers = profile.load_providers()["providers"]
    if args.provider_cmd == "show":
        settings = prof.load_settings()
        current = settings.get("provider")
        for key, provider in providers.items():
            mark = "●" if key == current else "○"
            _out(f"{mark} {key:12} {provider['priority']:8} {provider['label']}")
        return 0
    if args.provider_cmd == "set":
        provider = profile.set_provider(prof, args.provider)
        if provider["extension"]:
            _out(
                textwrap.dedent(
                    f"""\
                    Credential provider for '{prof.name}': {provider["label"]}
                    • The engine's own "save password?" and autofill prompts will be OFF
                      on next start, so only one manager offers to fill.
                    • Logins already saved in the engine are NOT deleted.
                    • Undo any time: nulavio provider set builtin --profile {prof.name}"""
                )
            )
            if args.install_extension:
                _install_provider_extension(prof, args.provider)
            else:
                _out(
                    f"• Install the official extension: nulavio extensions install {provider['extension']} --profile {prof.name}"
                )
            native = provider.get("native_messaging")
            if native:
                found = [d for d in doctor.NATIVE_MANIFEST_DIRS if (d / f"{native['name']}.json").exists()]
                if found:
                    _out(f"• Native messaging host '{native['name']}' found in {found[0]}")
                elif native.get("required"):
                    _out(
                        f"• Native messaging host '{native['name']}' is not registered yet. Enable browser "
                        "integration for Firefox in the desktop app; it writes the manifest itself."
                    )
        else:
            _out(f"Credential provider for '{prof.name}': engine built-in. Save/fill prompts return on next start.")
        return 0
    return 2


def cmd_prefs(args: argparse.Namespace) -> int:
    for pref in profile.baseline_prefs():
        if args.category and pref.category != args.category:
            continue
        _out(f"{pref.name} = {prefs_mod.format_value(pref.value)}   [{pref.category}, {pref.mode}]")
        _out(f"    why: {pref.why}")
        if pref.tradeoff:
            _out(f"    trade-off: {pref.tradeoff}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    checks = doctor.run_all()
    if args.json:
        _out(doctor.to_json(checks))
    else:
        icons = {"ok": "✓", "warn": "!", "fail": "✗", "info": "·"}
        area = None
        for check in checks:
            if check.area != area:
                area = check.area
                _out(f"\n[{area}]")
            row = f"  {icons[check.status]} {check.name}: {check.detail}"
            _out(_profile_display(row) if area in ("profile", "guard") else row)
    return 1 if any(c.status == "fail" for c in checks) else 0


def cmd_integrations(args: argparse.Namespace) -> int:
    if args.integrations_cmd == "api":
        from . import connect_p1

        raw = sys.stdin.read(TEMPORARY_API_LIMIT * 4 + 1)
        try:
            request = json.loads(raw) if len(raw) <= TEMPORARY_API_LIMIT * 4 else None
        except ValueError:
            request = None
        try:
            if not isinstance(request, dict):
                raise connect_p1.ConnectP1Error("bad-request")
            result = connect_p1.api_request(request)
        except connect_p1.ConnectP1Error as exc:
            result = {"error": exc.code}
        except (OSError, ValueError) as exc:
            result = {"error": "failed", "detail": type(exc).__name__}
        _out(json.dumps(result))
        return 0
    statuses = connect.discover()
    if args.json:
        _out(connect.to_json(statuses))
        return 0
    marks = {"enabled": "✓", "available": "•", "unavailable": "–", "error": "!", "unknown": "?"}
    for s in statuses:
        _out(f"{marks[s.state]} {s.id} [{s.state}] {s.detail}")
        for item in s.evidence:
            _out(f"    {item}")
    return 0


TEMPORARY_API_LIMIT = 4096


def cmd_temporary(args: argparse.Namespace) -> int:
    if args.temporary_cmd == "clean":
        removed = temporary.cleanup()
        _out(f"{removed} temporary profile(s) deleted")
        return 0
    if args.temporary_cmd == "reap":
        outcome = temporary.reap(Path(args.path), args.guard_fd, grace=args.grace)
        log.event("temporary.reap", outcome=outcome)
        return 0
    raw = sys.stdin.read(TEMPORARY_API_LIMIT + 1)
    try:
        try:
            request = json.loads(raw) if len(raw) <= TEMPORARY_API_LIMIT else None
        except ValueError:
            request = None
        if not isinstance(request, dict):
            raise temporary.TemporaryError("bad-request")
        result = temporary.api_request(request)
    except temporary.TemporaryError as exc:
        result = {"error": exc.code}
    except (profile.ProfileError, paths.UnsafePathError, ValueError, OSError) as exc:
        result = {"error": "failed", "detail": type(exc).__name__}
    print(json.dumps(result))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nulavio", description="Nulavio's command-line tools")
    parser.add_argument("--version", action="version", version=f"nulavio-launcher {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("setup", help="create a Nulavio profile (shows the plan first)")
    p.add_argument("--profile", default=DEFAULT_PROFILE)
    p.add_argument("--provider", default="builtin")
    p.add_argument("--install-provider-extension", action="store_true", help="also install the provider's official extension")
    p.add_argument("--no-ublock", action="store_true")
    p.add_argument("--yes", action="store_true", help="accept the plan without prompting")
    p.set_defaults(func=cmd_setup)

    p = sub.add_parser("run", help="start Nulavio with a profile")
    p.add_argument("url", nargs="?")
    p.add_argument("--profile", default=DEFAULT_PROFILE)
    p.add_argument("--private", action="store_true", help="open a private window")
    p.add_argument("--allow-weakened", action="store_true", help="start even if Guard reports critical findings")
    p.add_argument("--engine-output", action="store_true", help="keep engine stdout/stderr (may include page console noise)")
    p.add_argument("--dry-run", action="store_true", help="prepare the profile and print the engine command, shell-quoted")
    p.add_argument("--password-stdin", action="store_true", help="encrypted profile: read its password from stdin")
    p.add_argument("--temporary", action="store_true", help="a new profile, deleted when Nulavio closes (ignores --profile)")
    p.add_argument(
        "--confined", action="store_true",
        help="run inside bubblewrap: the browser sees only this profile and Downloads in your home folder",
    )  # fmt: skip
    p.add_argument("--no-ublock", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("profile", help="manage profiles")
    psub = p.add_subparsers(dest="profile_cmd", required=True)
    psub.add_parser("list")
    q = psub.add_parser("path")
    q.add_argument("name", nargs="?", default=DEFAULT_PROFILE)
    q = psub.add_parser("delete")
    q.add_argument("name")
    q.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_profile)

    p = sub.add_parser("extensions", help="pinned extensions")
    esub = p.add_subparsers(dest="ext_cmd", required=True)
    q = esub.add_parser("list")
    q.add_argument("--profile", default=DEFAULT_PROFILE)
    q = esub.add_parser("fetch")
    q.add_argument("keys", nargs="*")
    q = esub.add_parser("install")
    q.add_argument("key")
    q.add_argument("--profile", default=DEFAULT_PROFILE)
    p.set_defaults(func=cmd_extensions)

    p = sub.add_parser("provider", help="choose the credential provider")
    vsub = p.add_subparsers(dest="provider_cmd", required=True)
    q = vsub.add_parser("show")
    q.add_argument("--profile", default=DEFAULT_PROFILE)
    q = vsub.add_parser("set")
    q.add_argument("provider")
    q.add_argument("--profile", default=DEFAULT_PROFILE)
    q.add_argument("--install-extension", action="store_true")
    p.set_defaults(func=cmd_provider)

    p = sub.add_parser("prefs", help="explain the privacy/security defaults")
    p.add_argument("action", choices=["explain"])
    p.add_argument("--category")
    p.set_defaults(func=cmd_prefs)

    p = sub.add_parser("doctor", help="check engine, sandbox prerequisites, secrets, native messaging, profiles")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("integrations", help="what the desktop offers (KDE, portals, secret storage, default browser); read-only")
    p.add_argument("--json", action="store_true")
    p.add_argument("integrations_cmd", nargs="?", choices=["api"], help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_integrations)

    p = sub.add_parser("temporary", help="temporary profiles (deleted on close); `nulavio run --temporary` opens one")
    tsub = p.add_subparsers(dest="temporary_cmd", required=True)
    tsub.add_parser("clean", help="delete temporary profiles left behind by a crash")
    tsub.add_parser("api", help=argparse.SUPPRESS)
    q = tsub.add_parser("reap", help=argparse.SUPPRESS)
    q.add_argument("--path", required=True)
    q.add_argument("--guard-fd", type=int)
    q.add_argument("--grace", type=float, default=120.0)
    p.set_defaults(func=cmd_temporary)

    from .ai import cli as ai_cli
    from .vault import cli as vault_cli

    ai_cli.add_parser(sub)
    vault_cli.add_parser(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    args = build_parser().parse_args(argv)
    report = _err
    if getattr(args, "ai_cmd", None) == "serve":
        from .ai.log import capture_uncaught, log

        capture_uncaught()  # a traceback or a warning never waits for that pipe either, until the process ends (#1045)

        def report(message: str) -> None:  # a stderr pipe its client leaves unread: the line never waits for it (#1035)
            log(f"nulavio: {message}")

    try:
        return args.func(args)
    except (
        engine_mod.EngineError,
        profile.ProfileError,
        extensions.IntegrityError,
        paths.UnsafePathError,
        prefs_mod.PrefFileError,
    ) as exc:
        message = str(exc)
        report(_profile_display(message) if args.func in (cmd_profile, cmd_provider, cmd_run) else message)
        return 1
    except KeyError as exc:
        report(f"unknown item: {exc}")
        return 2
    except OSError as exc:
        report(f"{exc.__class__.__name__}: {exc}")
        return 1
