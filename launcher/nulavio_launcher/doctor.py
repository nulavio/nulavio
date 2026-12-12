"""`nulavio doctor` (`nulavio-doctor` from a package, #470): local environment and profile health checks.

Read-only. Reports facts the user can act on; never phones home.
"""

from __future__ import annotations

import ctypes.util
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from . import engine as engine_mod
from . import extensions, guard, paths, prefs, profile

NATIVE_MANIFEST_DIRS = [
    Path.home() / ".mozilla" / "native-messaging-hosts",
    Path("/usr/lib64/mozilla/native-messaging-hosts"),
    Path("/usr/lib/mozilla/native-messaging-hosts"),
]


_SURROGATE = re.compile("[\ud800-\udfff]")


def _escape_surrogate(match: re.Match[str]) -> str:
    point = ord(match.group())
    return f"\\x{point - 0xDC00:02x}" if 0xDC80 <= point <= 0xDCFF else f"\\u{point:04x}"


def _printable(text: str) -> str:
    """Text a UTF-8 report can carry. A byte of a path that is not UTF-8 comes from the system as a lone surrogate
    (PEP 383), which UTF-8 output refuses: it is shown as \\xNN, any other lone surrogate as \\uNNNN (#963). Each
    one on its own, so two never join into a character and one reads the same whatever else the text holds (#975)."""
    return _SURROGATE.sub(_escape_surrogate, text)


@dataclass
class Check:
    area: str
    name: str
    status: str  # ok | warn | fail | info
    detail: str

    def __post_init__(self) -> None:
        # Every check's name and detail, from a path, an exception or a file, as both outputs print them (#971).
        self.name = _printable(self.name)
        self.detail = _printable(self.detail)


def _run(cmd: list[str], timeout: float = 5.0) -> str:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip()


def _dbus_has_owner(name: str) -> bool:
    """Whether a name is owned right now. NameHasOwner never starts an activatable service."""
    out = _run(
        [
            "busctl",
            "--user",
            "--no-pager",
            "call",
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "NameHasOwner",
            "s",
            name,
        ]
    )
    return out.strip() == "b true"


def _dbus_name_owner(name: str) -> str | None:
    """Executable name owning a well-known name on the session bus, if any (never activates it)."""
    if not shutil.which("busctl") or not _dbus_has_owner(name):
        return None
    out = _run(["busctl", "--user", "--no-pager", "status", name])
    fields = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if not fields:
        return None
    return fields.get("Comm") or fields.get("Exe") or "unknown process"


def _answer(cmd: list[str]) -> str:
    """stdout of a package query that succeeded, or "": by its exit status, in the C locale, never by its wording
    (rpm says "not owned" in the person's language, on stdout, review of #507)."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=5.0, check=False,
                                env={**os.environ, "LC_ALL": "C", "LANGUAGE": "C"})  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


_DPKG_OWNER = re.compile(r"^([a-z0-9][a-z0-9+.-]*)(?::[a-z0-9-]+)?: (/.*)$")


def package_of(path: Path) -> str:
    """The package that owns `path`, from rpm or dpkg (#470: the .deb's engine has no rpm to ask), or ""."""
    if shutil.which("rpm"):
        owner = _answer(["rpm", "-qf", "--queryformat", "%{NAME}-%{VERSION}-%{RELEASE}.%{ARCH}\\n", str(path)])
        if owner:
            return owner.splitlines()[0]
    if shutil.which("dpkg-query"):
        for line in _answer(["dpkg-query", "-S", str(path)]).splitlines():
            # "nulavio: /usr/lib/nulavio/nulavio" (or "pkg:arch: …"); a diversion's lines ("diversion by …") are not owners.
            match = _DPKG_OWNER.match(line)
            if match and match.group(2) == str(path):
                name = match.group(1)
                version = _answer(["dpkg-query", "-W", "-f=${Version}", name])
                return f"{name} {version}".strip()
    return ""


def check_engine() -> list[Check]:
    try:
        eng = engine_mod.find_engine()
    except engine_mod.EngineError as exc:
        return [Check("engine", "binary", "fail", str(exc))]
    checks = [Check("engine", "binary", "ok", f"{eng.label} at {eng.path}")]
    try:
        engine_mod.check_supported(eng)
        checks.append(Check("engine", "version floor", "ok", f">= {engine_mod.MIN_ENGINE_MAJOR}"))
    except engine_mod.EngineError as exc:
        checks.append(Check("engine", "version floor", "fail", str(exc)))
    try:
        engine_mod.require_nulavio(eng, refusal=engine_mod.BRIDGE_NEEDS_NULAVIO)
        checks.append(Check("engine", "Nulavio build", "ok", f"{eng.vendor}: the AI Bridge can drive it"))
    except engine_mod.EngineError:
        checks.append(
            Check(
                "engine",
                "Nulavio build",
                "warn",
                f"{eng.path} is {eng.label}, not the Nulavio build: the AI Bridge will refuse it and an agent's "
                "tools will return an error. Install the Nulavio package (https://nulavio.net/en/download/), "
                "or set NULAVIO_ENGINE to a Nulavio build",
            )
        )
    owner = package_of(eng.path)
    if owner:
        checks.append(
            Check("engine", "updates", "ok", f"package {owner}: updates through the package manager, from its repository")
        )
    else:
        checks.append(Check("engine", "updates", "warn", "engine not owned by a package; make sure it auto-updates"))
    st = os.stat(eng.path)
    if st.st_uid == os.getuid() or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        checks.append(Check("engine", "binary integrity", "warn", "engine binary is writable by this user or others"))
    else:
        checks.append(
            Check(
                "engine",
                "binary integrity",
                "ok",
                "engine binary owned by another account (e.g. root) and not group/world-writable",
            )
        )
    return checks


def check_platform() -> list[Check]:
    checks = []
    session = os.environ.get("XDG_SESSION_TYPE", "unknown")
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "unknown")
    checks.append(Check("platform", "session", "ok" if session == "wayland" else "info", f"{session} / {desktop}"))
    if shutil.which("getenforce"):
        mode = _run(["getenforce"])
        checks.append(Check("platform", "SELinux", "ok" if mode == "Enforcing" else "info", mode or "unknown"))
    try:
        userns = int(Path("/proc/sys/user/max_user_namespaces").read_text().strip())
    except (OSError, ValueError):
        userns = -1
    checks.append(
        Check(
            "sandbox",
            "user namespaces",
            "ok" if userns > 0 else "warn",
            f"max_user_namespaces={userns} (engine sandbox uses them for content isolation)",
        )
    )
    seccomp = Path("/proc/sys/kernel/seccomp/actions_avail")
    checks.append(
        Check("sandbox", "seccomp-bpf", "ok" if seccomp.exists() else "warn", "available" if seccomp.exists() else "not detected")
    )
    overrides = engine_mod.sandbox_overrides()
    detail = (
        f"set here: {', '.join(overrides)}; Nulavio removes them before it starts the engine, "
        "other programs started from this environment keep them"
        if overrides
        else "none of the variables known to switch off or weaken the engine sandbox is set here"
    )
    checks.append(Check("sandbox", "environment", "warn" if overrides else "ok", detail))
    return checks


CODEC_PACKAGES = {  # distribution (ID or ID_LIKE in /etc/os-release) -> how to install the codec library
    "fedora": "sudo dnf install libavcodec-free",
    "debian": "sudo apt install libavcodec-extra",
    "ubuntu": "sudo apt install libavcodec-extra",
}
CODEC_DIRS = ("/usr/lib64", "/usr/lib/x86_64-linux-gnu", "/usr/lib", "/lib64", "/usr/local/lib64", "/usr/local/lib")


def codec_library() -> str | None:
    """The system's codec library (libavcodec), which the engine loads at run time: its file name, or None."""
    name = ctypes.util.find_library("avcodec")
    if name:
        return name
    for directory in CODEC_DIRS:
        found = sorted(Path(directory).glob("libavcodec.so.*"))
        if found:
            return found[-1].name
    return None


OS_RELEASE = Path("/etc/os-release")


def _distribution() -> set[str]:
    try:
        lines = OS_RELEASE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return set()
    names: set[str] = set()
    for line in lines:
        key, _, value = line.partition("=")
        if key in ("ID", "ID_LIKE"):
            names.update(value.strip().strip('"').split())
    return names


def check_media() -> list[Check]:
    """Without the system's codec library the engine says it cannot play AAC, nor Opus and FLAC in MP4 (#377)."""
    name = codec_library()
    if name:
        return [Check("media", "codec library", "ok", f"{name} (the engine uses it for AAC and for audio in MP4)")]
    install = next((how for distro, how in CODEC_PACKAGES.items() if distro in _distribution()), None)
    how = f"Install it: {install}" if install else "Install your distribution's FFmpeg libraries (libavcodec)"
    detail = f"not found: sound in MP4 (AAC, as most video sites send it) does not play. {how}, then start Nulavio again"
    return [Check("media", "codec library", "warn", detail)]


def check_secrets() -> list[Check]:
    checks = []
    owner = _dbus_name_owner("org.freedesktop.secrets")
    if owner:
        checks.append(
            Check(
                "secrets",
                "Secret Service",
                "info",
                f"org.freedesktop.secrets provided by {owner}. Note: the engine does not store web logins there; "
                "any same-user process can usually query an unlocked collection.",
            )
        )
    else:
        checks.append(Check("secrets", "Secret Service", "info", "org.freedesktop.secrets not on the session bus"))
    kwallet = _dbus_name_owner("org.kde.kwalletd6") or _dbus_name_owner("org.kde.kwalletd5")
    checks.append(Check("secrets", "KWallet", "info", f"running ({kwallet})" if kwallet else "not running"))
    return checks


def _check_manifest(path: Path) -> Check:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:  # RecursionError: nested deeper than the decoder goes
        return Check("native-messaging", path.name, "warn", f"unreadable manifest: {exc}")
    # The file may be another program's: one of another shape is reported like one that is not JSON (#675). Its text
    # must also be printable: JSON allows a lone surrogate, which UTF-8 output does not.
    if not isinstance(data, dict):
        return Check("native-messaging", path.name, "warn", "unreadable manifest: not a JSON object")
    name = data["name"] if paths.is_text(data.get("name")) else path.stem
    if not paths.is_text(data.get("path", "")):
        return Check("native-messaging", name, "warn", "unreadable manifest: 'path' is not a string")
    host = Path(data.get("path", ""))
    listed = data.get("allowed_extensions", [])
    bad_list = "'allowed_extensions' is not a list of strings"
    malformed = not isinstance(listed, list) or not all(paths.is_text(item) for item in listed)

    def unusable(problem: str) -> Check:
        # Reinstalling the host does not make this manifest usable: its own malformed list is named too (#947).
        return Check("native-messaging", name, "warn", f"{problem}; unreadable manifest: {bad_list}" if malformed else problem)

    try:
        # One stat: a host removed after an exists() check is missing too, not an error for the whole report.
        st = os.stat(host) if host.is_absolute() else None
    except (FileNotFoundError, NotADirectoryError, ValueError):  # ValueError: a path the kernel cannot take (a NUL)
        st = None
    except OSError as exc:
        # One that is there but cannot be read, such as under a folder this user cannot enter, is not missing.
        return unusable(f"host binary cannot be inspected: {host}: {exc.strerror or exc}")
    if st is None:
        return unusable(f"host binary missing: {host}")
    # The host is checked before the extension list, so a malformed list never hides a writable host.
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return Check("native-messaging", name, "fail", f"host {host} is group/world-writable")
    if malformed:
        return Check("native-messaging", name, "warn", f"unreadable manifest: {bad_list}")
    allowed = ", ".join(listed) or "none"
    return Check("native-messaging", name, "ok", f"{host} (allowed: {allowed}) [{path.parent}]")


def check_native_messaging() -> list[Check]:
    checks = []
    providers = profile.load_providers()["providers"]
    expected = {p["native_messaging"]["name"]: key for key, p in providers.items() if p.get("native_messaging")}
    seen = set()
    for directory in NATIVE_MANIFEST_DIRS:
        if not directory.is_dir():
            continue
        for manifest in sorted(directory.glob("*.json")):
            seen.add(manifest.stem)
            checks.append(_check_manifest(manifest))
    for name, provider_key in expected.items():
        if name not in seen:
            checks.append(
                Check(
                    "native-messaging",
                    name,
                    "info",
                    f"not registered (needed by provider '{provider_key}'; "
                    "the desktop app writes it when browser integration is enabled)",
                )
            )
    return checks


# 1Password's desktop app talks only to browsers it knows; any other browser's binary name goes in this file, one per
# line, written by root (support.1password.com/additional-browsers, read 2026-11-16). Nulavio never writes it (#81,
# the maintainer's decision of 2026-11-16): doctor says the exact command and the person runs it.
ONEPASSWORD_ALLOWED = Path("/etc/1password/custom_allowed_browsers")
ONEPASSWORD_APP = (Path("/opt/1Password/1password"), Path("/usr/bin/1password"))
# Browsers 1Password recognises by itself (Firefox among them): no step needed for Track A.
ONEPASSWORD_KNOWN = frozenset({"firefox", "firefox-bin", "firefox-esr"})


def _root_owned(path: Path) -> bool:
    """Whether the file and every folder above it belong to root and only root can change them (review of #478):
    the line 1Password's app is given trusts a name, so it is only offered for an engine nobody else can replace."""
    try:
        resolved = Path(path).resolve(strict=True)
    except OSError:
        return False
    for each in (resolved, *resolved.parents):
        try:
            info = os.stat(each)
        except OSError:
            return False
        if info.st_uid != 0 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return False
    return True


def check_1password(engine_path: Path | None = None) -> list[Check]:
    """When 1Password's desktop app is installed and the engine is a browser it does not know (the Nulavio build),
    whether its binary name is in custom_allowed_browsers, with the command that adds it. Nothing when the app is
    not installed. Reads only; never writes the file."""
    app = next((path for path in ONEPASSWORD_APP if path.exists()), None)
    if app is None:
        return []
    if engine_path is None:
        try:
            engine_path = engine_mod.find_engine().path
        except engine_mod.EngineError:
            return []
    name = Path(engine_path).name
    # The command below is pasted into a root shell: only a plain file name goes into it, and quoted.
    if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
        return [
            Check(
                "passwords",
                "1Password desktop app",
                "warn",
                f"the engine's file name {name!r} is not a plain name; no command given",
            )
        ]
    if name in ONEPASSWORD_KNOWN:
        return [Check("passwords", "1Password desktop app", "ok", f"{app}; it knows the engine ({name}) by itself")]
    try:
        listed = ONEPASSWORD_ALLOWED.read_text(encoding="utf-8")
    except FileNotFoundError:
        listed = ""
    except (OSError, UnicodeDecodeError) as exc:
        return [Check("passwords", "1Password desktop app", "warn", f"cannot read {ONEPASSWORD_ALLOWED}: {exc}")]
    allowed = {line.strip() for line in listed.splitlines()}
    root_only = _root_owned(Path(engine_path))
    if name in allowed:
        if not root_only:
            return [
                Check(
                    "passwords",
                    "1Password desktop app",
                    "warn",
                    f"'{name}' is in {ONEPASSWORD_ALLOWED}, but the engine ({engine_path}) can be changed without root: "
                    "the line lets any program with that name ask 1Password's app to unlock.",
                )
            ]
        return [Check("passwords", "1Password desktop app", "ok", f"'{name}' is in {ONEPASSWORD_ALLOWED}")]
    if not root_only:
        return [
            Check(
                "passwords",
                "1Password desktop app",
                "warn",
                f"the engine ({engine_path}) can be changed without root: adding '{name}' to {ONEPASSWORD_ALLOWED} would "
                "let any program with that name ask 1Password's app to unlock, so no command is given. It is given for "
                "an engine root alone can change (the RPM or DEB package, or the archive unpacked as root, e.g. under "
                "/opt); without it, the extension works with a sign-in in the browser.",
            )
        ]
    allowed_file = shlex.quote(str(ONEPASSWORD_ALLOWED))
    # A file whose last line has no line break would join the two names: one is put before ours then.
    command = f"printf '\\n%s\\n' {shlex.quote(name)}" if listed and not listed.endswith("\n") else f"echo {shlex.quote(name)}"
    command = f"{command} | sudo tee -a {allowed_file}"
    if not ONEPASSWORD_ALLOWED.parent.is_dir():
        command = f"sudo install -d -m 0755 {shlex.quote(str(ONEPASSWORD_ALLOWED.parent))} && {command}"
    return [
        Check(
            "passwords",
            "1Password desktop app",
            "info",
            f"to unlock the 1Password extension with the desktop app, add '{name}' to {ONEPASSWORD_ALLOWED}: "
            f"`{command}`, then quit 1Password (its menu > Quit) and open it again. The line trusts any program named "
            f"'{name}', so it is meant for an install root owns (RPM, DEB). Nulavio does not change that file. "
            "Without it, the extension still works with a sign-in in the browser.",
        )
    ]


def check_seeds(prof: profile.Profile) -> list[Check]:
    """Explain introductions that affect this profile (#935) and defaults that moved after it was seeded (#384)."""
    try:
        settings = prof.load_settings()
    except profile.ProfileError as exc:
        # Settings that are there but malformed stop `run`: doctor says so. A profile with none is not a problem here.
        return [Check("profile", f"{prof.name} settings", "fail", str(exc))] if prof.exists() else []
    except paths.UnsafePathError as exc:
        # A link or another user's entry was found without following it (#947); nothing is looked up past it (#963).
        return [Check("profile", f"{prof.name} settings", "fail", str(exc))]
    except OSError as exc:
        # Settings that cannot be read (mode 000, a folder in their place, a file in place of nulavio/) stop `run`
        # too (#947). Missing ones came as ProfileError above; the path is not looked at again (#963).
        # The path that failed, if the error names one (a folder in place of the file is named by its descriptor).
        where = exc.filename if isinstance(exc.filename, str) else prof.settings_path
        return [Check("profile", f"{prof.name} settings", "fail", f"{where}: {exc.strerror or exc}")]
    try:
        baseline = profile.baseline_prefs()
        states = profile.seed_states(prof, settings, baseline=baseline)
    except (paths.UnsafePathError, OSError, ValueError):
        return []  # prefs.js, the baseline or the seed history cannot be read: nothing to compare; check_guard says why
    checks = []
    closed = prof.running_pid() is None
    for pref in sorted(baseline, key=lambda p: p.name):
        name = pref.name
        if name not in states:
            continue
        state, want = states[name]
        if name in settings.get("introduced_protections", {}) and (name in settings.get("seeded", {}) or state == "current"):
            detail = "When this protection was introduced, the profile had a different saved value."
            if profile.introduced_value_matches(settings, name, want):
                detail += f" The one-time default was {prefs.format_value(want)}. {pref.why}"
            checks.append(Check("defaults", f"{prof.name}: {name}", "info", detail + " Later changes are kept."))
        if closed and state == "protect":
            detail = (
                f"At the next start, the launcher will replace a different saved value with the new protection"
                f" {prefs.format_value(want)}. {pref.why} Later changes are kept."
            )
            checks.append(Check("defaults", f"{prof.name}: {name}", "info", detail))
        elif closed and state == "new" and settings.get("seeded") and pref.meta.get("seed") == "protective":
            detail = f"At the next start, the launcher will seed this new protection with {prefs.format_value(want)}. {pref.why}"
            checks.append(Check("defaults", f"{prof.name}: {name}", "info", detail))
        elif closed and state == "preserve":
            checks.append(
                Check(
                    "defaults", f"{prof.name}: {name}", "info", "A different saved value predates this default and will be kept."
                )
            )
        elif state == "follows":
            detail = "has an earlier default of Nulavio; the next start of this profile brings the current one"
            checks.append(Check("defaults", f"{prof.name}: {name}", "info", detail))
        elif state == "kept" and profile.default_moved(settings, name, want):
            detail = (
                "this profile has its own value, and Nulavio keeps it. Nulavio's default changed since and is not in"
                f" effect here. To use it, set this value in about:config: {prefs.format_value(want)}"
            )
            checks.append(Check("defaults", f"{prof.name}: {name}", "warn", detail))
    return checks


def check_guard(prof: profile.Profile) -> list[Check]:
    """The Guard's findings on the prefs the engine loads. An open profile: its files as they are. A stopped one:
    what its next launch loads, since that launch appends to prefs.js and replaces user.js (#782); a user.js line
    there now, which that launch removes, does not count."""
    rules = guard.load_rules()  # outside the try below: a Guard configuration error is not this profile's
    try:
        if prof.running_pid() is not None:
            findings = guard.audit(prof.path, rules)
        else:
            # The next launch refuses a user.js that is not the person's own regular file before replacing it.
            try:
                paths.read_private_file(prof.path / "user.js")
            except FileNotFoundError:
                pass
            try:
                settings = prof.load_settings()
            except profile.ProfileError:
                # None (a locked protected profile, one not set up) or malformed, which check_seeds reports. The
                # launch that gets past them still replaces user.js. Settings that are a link or that the launcher
                # cannot open stop that launch: the handler below says so (review 2 of #962).
                settings = None
            findings = guard.audit(prof.path, rules, effective=profile.next_launch_prefs(prof, settings))
    except (paths.UnsafePathError, profile.ProfileError, prefs.PrefFileError, OSError) as exc:
        # Such as another user's file the launcher cannot open (PermissionError), or a pending pref whose name
        # prefs.js cannot hold: `run` stops on the same error.
        return [Check("guard", prof.name, "fail", f"{exc}; `nulavio run` refuses to start this profile")]
    checks = []
    for finding in findings:
        status = {"critical": "fail", "warning": "warn", "info": "info"}[finding.severity]
        # With repr, as the launch's audit prints it: a value that is not text, such as an escaped lone surrogate,
        # cannot be printed as it is (review 2 of #962).
        checks.append(Check("guard", f"{prof.name}: {finding.pref}", status, f"{finding.message} (value: {finding.actual!r})"))
    return checks


def _owner_access_problem(path: Path, mode: int) -> str | None:
    """A folder of the person's own that they cannot write to or enter: `nulavio run` creates its files there
    (prefs.js, user.js, settings.json and the start page, through a temporary file beside each) and stops with a
    PermissionError (#969). Read from the mode alone: nothing is written to find out. The way back is the mode the
    launcher gives its folders (I9). The detail names only what the mode takes away: at 0500 the folder can still
    be entered, at 0600 it can still be listed."""
    missing = [what for bit, what in ((0o200, "write to it"), (0o100, "enter it")) if not mode & bit]
    if not missing:
        return None
    return (
        f"{path}: mode {mode:04o} does not let you {' or '.join(missing)}, so `nulavio run` cannot start this"
        f" profile; run `chmod 0700 {profile.shell_quoted(path)}`"
    )


def _locked_mount_point(prof: profile.Profile, st: os.stat_result) -> bool:
    """The folder of a protected profile with no volume mounted on it, which stays 0500 while it is locked (I8) and
    which `nulavio run` unlocks rather than writes to. Seen without the Vault's own look (vault.profiles.container),
    which repairs what it finds: P.vault beside it, and P on the file system of its parent folder."""
    if not os.path.lexists(prof.path.with_name(prof.path.name + ".vault")):
        return False
    try:
        return st.st_dev == os.lstat(prof.path.parent).st_dev
    except OSError:
        return False


def _profile_access_problems(prof: profile.Profile) -> list[str]:
    """What keeps the person from writing to the profile's folder and its nulavio/ folder (#969)."""
    st = os.lstat(prof.path)  # check_private looked at it just before: the person's own folder, not a link
    if _locked_mount_point(prof, st):
        return []
    problem = _owner_access_problem(prof.path, stat.S_IMODE(st.st_mode))
    if problem:
        return [problem]  # nulavio/ is looked at once its parent can be entered
    try:
        meta = os.lstat(prof.meta_dir)
    except OSError:
        return []  # missing or unreadable: check_seeds says so, as it does of a link or another user's entry there
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid():
        return []
    problem = _owner_access_problem(prof.meta_dir, stat.S_IMODE(meta.st_mode))
    return [problem] if problem else []


def _enterable(folder: Path) -> bool:
    """Whether this user can go into `folder` (search permission, as the kernel decides it). check_private has
    already refused a link at the profile's place, so `folder` is the profile's own directory."""
    return os.access(folder, os.X_OK)


def check_profiles() -> list[Check]:
    checks = []
    for prof in profile.list_profiles():
        try:
            problems = paths.check_private(prof.path, paths.PRIVATE_DIR_MODE)
            problems += _profile_access_problems(prof)
        except paths.UnsafePathError as exc:
            checks.append(Check("profile", prof.name, "fail", str(exc)))
            continue
        checks.append(
            Check(
                "profile", f"{prof.name} permissions", "fail" if problems else "ok", "; ".join(problems) or "0700, owned by you"
            )
        )
        checks += check_seeds(prof)
        checks += check_guard(prof)
        if not _enterable(prof.path):
            continue  # nothing in it can be read: its permissions line already says so (#969; Python 3.12's exists() raises)
        locked = {e.id: e for e in extensions.load_lock().values()}
        for ext in extensions.installed_in_profile(prof.path):
            origin = "pinned in lock" if ext["id"] in locked else "installed by the user or another program"
            state = {
                "active": "active",
                "pending": "pending first start",
                "approval": "waiting for your approval (☰ menu)",
                "disabled": "disabled",
            }[extensions.state_of(ext)]
            checks.append(
                Check("extensions", f"{prof.name}: {ext['name']}", "info", f"{ext['version'] or '?'} - {state} - {origin}")
            )
    for entry, error in profile.unreadable_profiles():  # a fail: nothing in it is checked (#1077)
        checks.append(Check("profile", entry.name, "fail", profile.unreadable_profile_message(entry, error)))
    for folder in profile.refused_folders():  # made by an older launcher, which took a name ending in a line feed
        # A fail, not a warning: what the checks above would find in it (its settings, the Guard's audit of an engine
        # an older launcher still has open on it) is not looked at, and doctor must not pass it unseen (round 3).
        checks.append(Check("profile", repr(folder.name), "fail", profile.refused_folder_message(folder)))
        if not os.path.lexists(folder):
            continue  # only its interrupted protection's staging folder, or its P.vault, is there: said above
        # Its ownership, mode or link still fail the check, as they did while it was listed (#1056 review, round 2);
        # the path is given as bash reads it, so that its line feed splits nothing.
        quoted = profile.shell_quoted(folder)
        try:
            problems = paths.check_private(folder, paths.PRIVATE_DIR_MODE)
        except paths.UnsafePathError as exc:
            checks.append(Check("profile", f"{folder.name!r} permissions", "fail", str(exc).replace(str(folder), quoted)))
            continue
        if problems:
            detail = "; ".join(problems).replace(str(folder), quoted)
            checks.append(Check("profile", f"{folder.name!r} permissions", "fail", detail))
    if not checks:
        checks.append(
            Check("profile", "profiles", "info", "no launcher profile; the browser's own profiles are not read by this check")
        )
    return checks


def run_all() -> list[Check]:
    return (
        check_engine()
        + check_platform()
        + check_media()
        + check_secrets()
        + check_native_messaging()
        + check_1password()
        + check_profiles()
    )


def to_json(checks: list[Check]) -> str:
    return json.dumps([asdict(c) for c in checks], indent=2, ensure_ascii=False)
