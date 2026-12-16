"""Optional outer confinement of the engine with bubblewrap (docs/security/phase5-spikes.md).

`nulavio run --confined` starts the engine inside a bubblewrap mount
namespace where the home folder is an empty in-memory folder with only these
put back: the profile and the Downloads folder (read-write), and the few
read-only settings a desktop browser needs (fonts, themes, the desktop's
folder names, registered native-messaging hosts). The profile and Downloads
are put back at the paths the browser is given too, when those go through a
symlink in a hidden folder (a `~/Downloads` link to another disk, a data
folder reached through a link), since that link is not there inside (#711).
So are Downloads and the read-only settings when the home folder itself is
such a link (`/home/u` linked to another disk): the browser uses $HOME as
given, not the folder it leads to (#722).
Refused instead: a path with a link that goes into a folder put back read-only (a linked ~/.fonts holding Downloads),
a $HOME that leads inside to a folder under the resolved home rather than to it (#960),
a profile or Downloads folder that is / or would cover a folder hidden or put back (the home folder, a Downloads
folder above the profiles, a `~/Downloads` link to the home folder or above it), a Downloads folder that holds the
engine's folder, and an engine's folder that is / or would cover a folder hidden or put back (the engine straight in
the home folder, #712).
The rest of the system is
visible read-only, as for any program; /tmp, /var/tmp, /dev/shm and removable
media are empty, and so are the user's runtime folder and Nulavio's own
folders wherever they are, except for what is put back. /dev is bubblewrap's
own minimal one (null, zero, random, its own terminals) with only the GPU and
the cameras put back: no input devices, terminals of the session, HID or other
hardware nodes (the terminal `nulavio run` was started from stays the engine's
standard input; --new-session keeps it from typing into it). System V IPC is
its own too.

From the runtime folder only the display and sound sockets are put back
(Wayland, PipeWire, PulseAudio) and KeePassXC's browser socket when it is
there: not the session bus, the user's service manager, agents or other
programs' sockets. The session bus is therefore not reachable inside (no
portals, desktop notifications or media keys), and an X server is not offered:
on a session with X11 only, the confined start is refused, since any X client
can read and type into the other windows.

It limits what a compromised browser can reach (SSH keys, cloud credentials,
documents, other profiles and apps). It does not stop a program running as
the user outside the browser from reading the profile. The engine's own
sandboxes are untouched: no PID namespace (the profile lock and the launcher
see real PIDs), no network namespace (the browser needs the network), user
namespaces stay available so the engine still sandboxes its content processes
(seccomp and namespaces; checked by tests/integration/test_confined.py).

Where the engine could not build those namespaces inside bubblewrap (Ubuntu's
`bwrap-userns-restrict` AppArmor profile takes the capabilities away, #282),
the confined start is refused: hiding the home folder is not bought with the
engine's own sandbox (SEC-19).

Inside, the profile's parent folder is an in-memory one, so the engine takes
only an in-memory `<profile>.migrating.lock` (engine patch 0018) and sees no
staged folder of the host's. The launcher takes the host's lock instead
(vault.storage.hold_for_start) and holds it until the engine holds the
profile's own lock (#1561). It hands bubblewrap a copy of it (`--sync-fd`,
start()), which bubblewrap's own process inside keeps until the sandbox
exits, so a launcher stopped mid-start does not let it go under an engine
that is still starting. The sandboxed command is not given that copy, but
can reach it: with no PID namespace and the host's /proc, a process inside
can reopen the lock's file through bubblewrap's process (write to it, change
its mode, wait for the lock) and end that process, with no ptrace, and where
ptrace is allowed (ptrace_scope 0, Fedora's default) take bubblewrap's copy
with pidfd_getfd and let the lock go. Before the hand-over a compromised
engine can so, with the launcher running or not, have the lock let go early, keep it
for itself or leave its file unusable, within that profile's lock (R97). The
launcher's own descriptors could not be opened or taken from inside. The
launcher stays bubblewrap's parent until the browser exits.
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import paths

SEARCH_PATH = "/usr/bin:/bin"
# Read-only, when present: what the browser reads from the home folder to look like the desktop.
READ_ONLY_HOME = (
    ".config/fontconfig",
    ".local/share/fonts",
    ".fonts",
    ".config/gtk-3.0",
    ".config/gtk-4.0",
    ".config/kdeglobals",
    ".config/user-dirs.dirs",
    ".config/mimeapps.list",
    ".icons",
    ".local/share/icons",
    ".mozilla/native-messaging-hosts",
)
EMPTY_DIRS = ("/tmp", "/var/tmp", "/dev/shm", "/mnt", "/media", "/run/media")  # noqa: S108 - hidden, not used
# Put back from the runtime folder, read-only (a socket stays usable): sound and KeePassXC's browser socket, which
# its native-messaging proxy connects to. The Wayland socket is added by name ($WAYLAND_DISPLAY).
RUNTIME_SOCKETS = ("pipewire-0", "pulse/native", "app/org.keepassxc.KeePassXC")
# Not passed inside: the session bus is not there, and no X server is offered.
UNSET_ENV = ("DBUS_SESSION_BUS_ADDRESS", "DISPLAY", "XAUTHORITY")
# Device nodes put back from the host's /dev, when present, as they are at the start: the GPU (rendering, video
# decoding) and the cameras (which PipeWire offers too). Nothing else: not input devices, the session's terminals, HID
# devices (security keys among them) or other hardware. A node that appears later (a camera plugged in) is not there.
DEVICE_DIRS = ("dri", "nvidia-caps")
DEVICE_GLOBS = ("nvidia*", "video[0-9]*")


# Run inside bubblewrap: new user, PID, network, IPC and UTS namespaces in one call, as the engine's content
# sandbox makes them, then a capability used inside them (sethostname in the new UTS namespace). Creating them is
# not enough: a policy can let a namespace be made and deny its capabilities afterwards (Ubuntu's
# unprivileged_userns profile does). Exit 3 when refused.
NAMESPACE_PROBE = (
    "import ctypes, os, sys\n"
    "libc = ctypes.CDLL(None, use_errno=True)\n"
    "if libc.unshare(0x10000000 | 0x20000000 | 0x40000000 | 0x08000000 | 0x04000000) != 0"
    " or libc.sethostname(b'nulavio-probe', 13) != 0:\n"
    "    sys.stderr.write(os.strerror(ctypes.get_errno()) + '\\n')\n"
    "    sys.exit(3)\n"
)
NAMESPACES_REFUSED = 3


class ConfineError(RuntimeError):
    pass


def bwrap() -> str | None:
    return shutil.which("bwrap", path=SEARCH_PATH)


def check() -> str:
    """The bwrap binary, after proving it runs here and the engine could still sandbox its content inside it."""
    binary = bwrap()
    if not binary:
        raise ConfineError("bubblewrap (bwrap) is not installed; install it, or run without --confined")
    probe = subprocess.run(
        [binary, "--ro-bind", "/", "/", "--dev", "/dev", "--", sys.executable, "-I", "-c", NAMESPACE_PROBE],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    detail = (probe.stderr.strip().splitlines()[-1:] or ["unknown error"])[0]
    if probe.returncode == NAMESPACES_REFUSED:
        raise ConfineError(
            f"not starting: inside bubblewrap the engine could not give its content processes their own "
            f"user, PID and network namespaces here ({detail}; on Ubuntu, AppArmor's bwrap-userns-restrict does this), "
            "so --confined would weaken the engine's own sandbox. Without --confined, an engine installed from "
            "Nulavio's package keeps that sandbox, but the browser can read your whole home folder"
        )
    if probe.returncode != 0:
        raise ConfineError(f"bubblewrap cannot run here ({detail}); run without --confined")
    return binary


def download_dir(home: Path | None = None) -> Path:
    """The desktop's Downloads folder (XDG user dirs), else ~/Downloads; never the home folder itself."""
    home = home or Path.home()
    try:
        text = (home / ".config" / "user-dirs.dirs").read_text(encoding="utf-8")
    except OSError:
        text = ""
    match = re.search(r'^XDG_DOWNLOAD_DIR="([^"\n]+)"', text, re.M)
    value = match.group(1).replace("$HOME", str(home)) if match else ""
    folder = Path(value) if value.startswith("/") else home / "Downloads"
    if _resolved(folder) == _resolved(home):
        folder = home / "Downloads"  # some desktops point Downloads at $HOME: never expose all of it
    return folder


def runtime_dirs() -> list[Path]:
    """The user's runtime folders: $XDG_RUNTIME_DIR and /run/user/<uid>, when they exist."""
    found: list[Path] = []
    for value in (os.environ.get("XDG_RUNTIME_DIR", ""), f"/run/user/{os.getuid()}"):
        if value.startswith("/") and Path(value).is_dir() and _resolved(Path(value)) not in found:
            found.append(_resolved(Path(value)))
    return found


def wayland_socket(runtime: Path | None) -> Path | None:
    """The compositor's socket named by $WAYLAND_DISPLAY (a name in the runtime folder, or a path), if it is one."""
    name = os.environ.get("WAYLAND_DISPLAY", "")
    if not name:
        return None
    path = Path(name) if name.startswith("/") else (runtime / name if runtime else None)
    return path if path is not None and path.is_socket() else None


def device_nodes(dev: Path = Path("/dev")) -> list[Path]:
    """The host's device nodes put back inside (DEVICE_DIRS, DEVICE_GLOBS); never a symlink."""
    found = [dev / name for name in DEVICE_DIRS if (dev / name).is_dir() and not (dev / name).is_symlink()]
    for pattern in DEVICE_GLOBS:
        found += [p for p in sorted(dev.glob(pattern)) if p.is_char_device() and not p.is_symlink()]
    return found


def nulavio_dirs() -> list[Path]:
    """Nulavio's own folders (profiles, Vault, AI Bridge settings, temporary profiles), wherever they are."""
    found: list[Path] = []
    for folder in (paths.data_home(), paths.state_home(), paths.cache_home(), paths.runtime_home()):
        if folder is not None and folder.is_dir() and _resolved(folder) not in found:
            found.append(_resolved(folder))
    return found


def _one_line(text: object) -> str:
    """`text` with line breaks and other unprintable characters escaped, so that a refusal stays one line (#976)."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in str(text))


def _resolved(path: Path, folder: str = "") -> Path:
    """`path` with every link resolved, or a ConfineError naming it when that cannot be done (#955).

    A link replaced by a folder while it is followed (a concurrent install or move) makes resolving fail with OSError,
    and a symbolic link loop makes Path.resolve() raise RuntimeError on Python 3.11 and 3.12. Later versions return
    the looping path from a non-strict resolve(), so it is resolved strictly first (a loop is then OSError ELOOP
    there), and non-strictly, as before, on any other error (a Downloads folder not made yet, a link to an unplugged
    disk). Either way confined mode cannot tell what the path leads to, so the start is refused with a message, not a
    traceback. A loop that appears between the two lookups (a folder missing for a moment, then a looping link there)
    would still come back from the non-strict one, so its result is looked up once more and refused on ELOOP (#982);
    any other error there (still missing) leaves it as it was.
    """
    try:
        try:
            return path.resolve(strict=True)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise
        resolved = path.resolve()
        try:
            os.stat(resolved)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise
        return resolved
    except (OSError, RuntimeError) as exc:
        detail = " ".join((exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)).split())
        raise ConfineError(
            f"not starting: confined mode could not follow the links in {_one_line(folder or path)} ({detail}): a "
            "link there loops, or changed while it was read. Fix the link, or try again, or run without --confined"
        ) from None


def _link_target(candidate: Path, folder: str) -> Path | None:
    """What the link `candidate` points to, read once; None when it is not a link, or no longer one (#955).

    One read, not is_symlink() and then readlink(): a link replaced by a folder between the two would make readlink()
    raise. The errors is_symlink() takes as "not a link" are taken so here too, and the path is walked as it is now.
    """
    try:
        return Path(os.readlink(candidate))
    except OSError as exc:
        if exc.errno in (errno.EINVAL, errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP):
            return None
        raise ConfineError(
            f"not starting: confined mode could not read {_one_line(candidate)} in {_one_line(folder)} "
            f"({exc.strerror}). Make it readable, or run without --confined"
        ) from None


def _inside_hidden(path: Path, hidden: list[Path]) -> bool:
    # `path` has every link resolved; a hidden folder may be written under a linked parent (/var/tmp, /var a link).
    folders = {form for folder in hidden for form in (folder, _resolved(folder))}
    return any(path != folder and path.is_relative_to(folder) for folder in folders)


def seen_inside(path: Path, hidden: list[Path], read_only: list[Path] = (), writable: list[Path] = (),
                name: str = "", ends_in: list[Path] | None = None) -> Path | None:  # fmt: skip
    """Where a folder must also be bound so that `path` reaches it inside, or None when its resolved path does.

    A path with no link in it is the same inside, so its resolved path, bound at itself, is enough (even inside a
    folder put back read-only, as before #711). Otherwise a hidden folder is empty inside, so a symlink in it is not
    there (#711), and `path` is followed as the kernel would follow it inside, given the folders already bound
    writable (`writable`):
    - a link that is still visible, or inside one of those folders, is followed;
    - a hidden link above one of them is the plain folder bubblewrap made there on the way to it;
    - the first other link met in a hidden folder ends the walk, and the path from there on is returned (bubblewrap
      makes plain folders for it in the empty one).
    Refused: a path with a link that goes into a folder put back read-only (`read_only`, such as ~/.fonts), a link and
    then '..', and a walk that does not end in a folder bound writable (or at one of `ends_in` itself, when given: the
    resolved home for $HOME, which is hidden, so a link inside it is not followed). What the browser finds there
    inside is not the folder, and putting it back would mean emulating more of bubblewrap's mounts than this checks.
    """
    folder = f"the {name} folder {path}" if name else str(path)
    if not path.is_absolute():
        raise ConfineError(f"not starting: {folder} is not an absolute path")
    if _resolved(path, folder) == path:
        return None  # no link on the way

    def through_read_only(at: Path) -> None:
        through = next((f for f in read_only if at.is_relative_to(f)), None)
        if through is not None:
            raise ConfineError(
                f"not starting: {folder} goes through a link into {through}, which confined mode puts back read-only, "
                "so the browser could not keep files there. Give the folder's own path (no link), or one outside "
                f"{through}, or run without --confined"
            )

    pending = list(reversed(path.parts[1:]))
    current, links = Path("/"), 0
    while pending:
        part = pending.pop()
        if part in ("", "."):
            continue
        if part == "..":
            current = current.parent
            continue
        candidate = current / part
        through_read_only(candidate)
        if candidate in writable:
            current = candidate  # a mount point: a folder inside, whatever the host has at that path
            continue
        hidden_here = _inside_hidden(candidate, hidden) and not any(candidate.is_relative_to(f) for f in writable)
        if hidden_here and any(f.is_relative_to(candidate) for f in writable):
            current = candidate  # a folder bubblewrap made on the way to an earlier bind: the host's is not read
            continue
        target = _link_target(candidate, folder)  # a link replaced meanwhile is walked as what is there now (#955)
        # A hidden link, or anything in such a made folder (`current` then still goes through the link outside).
        if hidden_here and (target is not None or _resolved(current, folder) != current):
            rest = list(reversed(pending))
            if ".." in rest:
                raise ConfineError(
                    f"not starting: {folder} goes through a link and then '..', which confined mode does not "
                    "follow. Give the folder's own path (no link), or run without --confined"
                )
            seen = candidate.joinpath(*rest)
            through_read_only(seen)  # the rest may go into a put-back (~/.local/share linked, then fonts/...)
            return seen
        if target is None:
            current = candidate
            continue
        links += 1
        if links > 40:  # the kernel's own limit
            raise ConfineError(f"not starting: too many levels of symbolic links in {folder}")
        if target.is_absolute():
            current = Path("/")
        pending.extend(reversed(target.parts[1:] if target.is_absolute() else target.parts))
    if ends_in is not None:
        # $HOME: only the resolved home itself, where the settings and Downloads are put back. A folder under it is
        # not there inside (the home is hidden), so the browser would look for them in a missing folder (#960).
        reached = current in ends_in
        expected = " or ".join(str(f) for f in ends_in)
    else:
        # The profile and Downloads: anywhere under a folder bound writable, which shows the host's folder there, so
        # what the browser keeps lands on disk (a plain Downloads in a profile bound at a hidden link's path, #960).
        reached = any(current.is_relative_to(f) for f in writable)
        expected = "the folder put back writable"
    if not reached:
        raise ConfineError(
            f"not starting: inside confinement {folder} would lead to {current}, not to {expected}, so the browser "
            "could not keep files there. Give the folder's own path (no link), or run without --confined"
        )
    return None


def start(command: list[str], hold=None, **popen) -> subprocess.Popen:
    """Start a command wrap() made. With a hold of the protection's lock (vault.storage.StartHold) that has a lock,
    bubblewrap gets a copy of it (`--sync-fd`), which its own process inside keeps until the sandbox exits; the
    sandboxed command is not given it, though it can reach it through that process (the module's words, #1561).
    `hold.spawning` is set from just before the start, and `hold.child` once it
    is known."""
    if hold is None or hold.fd is None:
        return subprocess.Popen(command, **popen)
    fd = hold.fd
    hold.spawning = True
    try:
        child = subprocess.Popen([command[0], "--sync-fd", str(fd), *command[1:]], pass_fds=(fd,), **popen)
    except OSError:
        hold.spawning = False  # nothing was started: no other copy of the lock exists
        raise
    hold.child = child
    return child


def wrap(command: list[str], *, profile_dir: Path, engine_dir: Path, supervised: bool = False,
         home: Path | None = None, binary: str | None = None) -> list[str]:  # fmt: skip
    """The engine command inside bubblewrap. Paths must exist; the Downloads folder is created if missing.

    Everything is hidden first and put back after, so a folder put back is never covered by a later empty one.
    """
    given_home = home or Path.home()  # $HOME as the engine uses it, which may be a link (#722)
    home = _resolved(given_home, f"the home folder {given_home}")
    if not given_home.is_absolute():
        given_home = home
    runtime = runtime_dirs()
    env_runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    socket_dir = Path(env_runtime) if env_runtime.startswith("/") else (runtime[0] if runtime else None)
    wayland = wayland_socket(socket_dir)
    if wayland is None and os.environ.get("DISPLAY"):
        raise ConfineError(
            "not starting: this session has no Wayland display, only X11, where any program with a window can read "
            "and type into the others, so --confined would not keep a compromised browser in. Log in to a Wayland "
            "session, or run without --confined"
        )
    binary = binary or check()
    profile_dir = Path(profile_dir)
    if not profile_dir.is_absolute() or not profile_dir.is_dir():
        raise ConfineError(f"not starting: the profile folder {profile_dir} is not there")
    downloads = download_dir(given_home)  # $HOME in the desktop's setting is the one the engine sees
    try:
        downloads.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfineError(
            f"not starting: the Downloads folder {downloads} is not a folder and cannot be made ({exc.strerror}); "
            "if it is a link, the folder it points to is missing. Make that folder, or run without --confined"
        ) from None
    # Writable /proc: the engine maps user ids for its own content sandboxes there. bubblewrap's own /dev, with
    # only the GPU and cameras put back (--dev-bind: device nodes work only on such a mount); its own System V IPC.
    args = [binary, "--ro-bind", "/", "/", "--dev", "/dev", "--bind", "/proc", "/proc", "--unshare-ipc"]
    nodes = device_nodes()
    for node in nodes:
        args += ["--dev-bind", str(node), str(node)]
    # Hidden: empty in-memory folders. A socket under a read-only mount still accepts connections, so the runtime
    # folder is hidden whole rather than left read-only.
    hidden = [Path("/home"), home, *(Path(f) for f in EMPTY_DIRS), *runtime, *nulavio_dirs()]
    emptied: list[Path] = []
    for folder in sorted(hidden, key=lambda f: len(f.parts)):
        if folder.is_dir() and not folder.is_symlink():  # /home is a link on some systems
            emptied.append(folder)
    # Each is emptied where it leads on the host (#798): a folder under a linked parent (/var/tmp, /var a link) is
    # reached inside through that link, which a folder emptied before may have taken away (/var -> /mnt/var-link with
    # /mnt hidden), and bubblewrap then stops ("Can't mkdir parents"). The resolved path has no link, so the empty
    # folder lands there, a folder before those inside it; bubblewrap makes the folders on the way in one emptied
    # before. A path with no link (all but EMPTY_DIRS under a linked parent) is mounted as before.
    places = {folder: _resolved(folder, f"the hidden folder {folder}") for folder in emptied}
    for folder in sorted(emptied, key=lambda f: len(places[f].parts)):
        # A runtime folder stays private (0700), as programs that use it check.
        args += ["--perms", "0700"] if folder in runtime else []
        args += ["--tmpfs", str(places[folder])]
    # Put back.
    sockets = [wayland] if wayland else []
    if socket_dir is not None:
        sockets += [socket_dir / name for name in RUNTIME_SOCKETS if (socket_dir / name).exists()]
    read_only: list[Path] = []
    for path in sockets:
        args += ["--ro-bind", str(_resolved(path)), str(path)]
        read_only.append(path)
    # Also at $HOME as given, when it goes through a link in a hidden folder (#722): that link is not there inside,
    # so the settings are put back in the plain folder bubblewrap makes at its place. The folders put back from the
    # host are there inside as on the host, so a link in them is followed: the runtime folders put back so far, the
    # read-only settings, and the engine's folder, the profile and Downloads put back below, at their resolved paths
    # and, outside $HOME as given, at the paths the browser is given (a home link in ~/.fonts, in the engine's folder
    # or in the profile, as on main). The resolved home is where the walk must end, but it is hidden, so a link inside
    # it (HOME=/data/u/alias, alias -> /data/u) is not there either.
    home_seen = None
    if given_home != home:
        ahead: list[Path] = []  # where the profile and Downloads are bound below, as far as is known here
        for name, path in (("profile", profile_dir), ("Downloads", downloads)):
            ahead.append(_resolved(path, f"the {name} folder {path}"))
            if not path.is_relative_to(given_home):  # under $HOME as given, its place inside comes from this walk
                with contextlib.suppress(ConfineError):  # refused below, with every check of the put-back
                    seen = seen_inside(path, emptied, read_only, list(ahead), name)
                    ahead += [seen] if seen is not None else []
        settings = [home / f for f in READ_ONLY_HOME if (home / f).exists()]
        shown = [*read_only, *settings, _resolved(Path(engine_dir), f"the engine's folder {engine_dir}"), *ahead]
        home_seen = seen_inside(given_home, emptied, (), shown, "home", [home])
    if home_seen is None and given_home != home and downloads.is_relative_to(given_home):
        # That link is still there inside, so the resolved path is enough, as before #722 (and a plain Downloads in a
        # read-only put-back is bound at itself, not refused as a path through a link into it). The same folder as the
        # one made above: the desktop's setting is read once.
        downloads = home / downloads.relative_to(given_home)
    copies: list[Path] = []  # the settings put back at $HOME as given
    for relative in READ_ONLY_HOME:
        path = home / relative
        if path.exists():
            args += ["--ro-bind", str(path), str(path)]
            read_only.append(path)
            if home_seen is not None:
                args += ["--ro-bind", str(path), str(home_seen / relative)]
                read_only.append(home_seen / relative)
                copies.append(home_seen / relative)
    # The engine's folder may live under a hidden folder. Refused: / or a folder that holds one hidden or put back
    # before, such as the home folder (an engine straight in it, NULAVIO_ENGINE=~/nulavio) or a folder above it: put
    # back read-only there, it would show the browser what is hidden (#712).
    # A folder hidden under a linked parent (/var/tmp, /var a link) is emptied where the link leads (#798): that place
    # counts too.
    engine_dir = _resolved(Path(engine_dir), f"the engine's folder {engine_dir}")
    linked = [places[f] for f in emptied if places[f] != f]
    earlier = [Path("/proc"), Path("/dev"), *nodes, *emptied, *linked, *read_only]
    covered = Path("/") if engine_dir == Path("/") else next((f for f in earlier if f.is_relative_to(engine_dir)), None)
    if covered is not None:
        raise ConfineError(
            f"not starting: the engine's folder {engine_dir} would be put back read-only over {covered}, which "
            "confined mode hides or puts back on its own, so the browser could read what is hidden there. Put the "
            f"engine in a folder of its own that is not / and does not hold {covered} (not the home folder itself), "
            "or run without --confined"
        )
    args += ["--ro-bind", str(engine_dir), str(engine_dir)]
    read_only.append(engine_dir)
    # Writable: the profile and Downloads, at their resolved paths, and also at the paths the browser is given when
    # those go through a link that is hidden inside: otherwise the engine would make an empty folder there, in
    # memory, and a download or a whole profile would be lost when it closes (#711). A link inside a folder bound
    # writable before (a Downloads link inside the profile) is there inside and needs nothing more. Refused: a path
    # through a folder put back read-only, and a bind over a folder hidden or put back before, or over /. Downloads
    # is found from $HOME as given, so a home folder that is itself such a link gets it there too (#722).
    earlier.append(engine_dir)
    bound: dict[Path, Path] = {}  # destination: source

    def put_back(name: str, path: Path, real: Path, at: Path) -> None:
        if bound.get(at) == real:
            return  # Downloads is the profile folder, or reached the same way
        covered = Path("/") if at == Path("/") else next((f for f in [*earlier, *bound] if f.is_relative_to(at)), None)
        if covered == engine_dir:
            raise ConfineError(
                f"not starting: the {name} folder {path} holds the engine's folder {engine_dir}, which confined mode "
                f"puts back read-only, so the browser could change the engine. Move the engine out of {path}, or run "
                "without --confined"
            )
        if covered is not None:
            raise ConfineError(
                f"not starting: the {name} folder {path} would be put back writable at {at}, over {covered}, which "
                "confined mode hides or puts back on its own. Choose a folder that is not / and does not hold "
                f"{covered}, or run without --confined"
            )
        args.extend(["--bind", str(real), str(at)])
        bound[at] = real

    folders = [("profile", profile_dir, read_only), ("Downloads", downloads, read_only)]
    if home_seen is not None and downloads.is_relative_to(given_home):
        # Downloads is also where main found it, from the resolved home, as a saved download folder may name it.
        as_main = home / downloads.relative_to(given_home)
        as_main_read_only = [f for f in read_only if f not in copies]  # what main had
        if _resolved(as_main, f"the Downloads folder {as_main}") == as_main:
            # No link under the home: at $HOME it is in the copy of the settings as at the resolved home, so a plain
            # ~/.fonts/Downloads is bound over the read-only copy there too, not refused as a path into it.
            folders[1] = ("Downloads", downloads, as_main_read_only)
        else:
            folders.append(("Downloads", as_main, as_main_read_only))  # a Downloads link, followed as on main
    for name, path, through in folders:
        real = _resolved(path, f"the {name} folder {path}")
        put_back(name, path, real, real)
        seen = seen_inside(path, emptied, through, list(bound), name)
        if seen is not None and seen != real:
            put_back(name, path, real, seen)
    for name in UNSET_ENV:
        args += ["--unsetenv", name]
    args += ["--chdir", str(home), "--new-session"]
    if supervised:
        args.append("--die-with-parent")
    return [*args, "--", *command]
