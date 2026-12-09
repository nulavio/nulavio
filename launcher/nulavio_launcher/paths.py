"""Filesystem layout and private-directory helpers.

Everything Nulavio writes lives under XDG base directories in a ``nulavio``
sub-directory, never under ``~/.mozilla`` or ``~/.config/mozilla`` (which
belong to the user's regular Firefox). ``NULAVIO_HOME`` relocates all of it,
which the test-suite uses for throwaway environments.
"""

from __future__ import annotations

import errno
import os
import secrets
import stat
from pathlib import Path

APP = "nulavio"
PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600


class UnsafePathError(RuntimeError):
    """A path we are about to trust is a symlink or belongs to someone else."""


class FileTooLargeError(ValueError):
    """A file read with a limit (read_private_file) is longer than it: never read whole, and taken as damaged."""


def repo_root() -> Path:
    """Root of the source checkout (launcher/nulavio_launcher/paths.py -> ../..)."""
    return Path(__file__).resolve().parents[2]


def _xdg(var: str, fallback: str) -> Path:
    value = os.environ.get(var, "")
    # The XDG spec says relative paths must be ignored.
    if value and os.path.isabs(value):
        return Path(value)
    return Path.home() / fallback


def _home_override() -> Path | None:
    value = os.environ.get("NULAVIO_HOME", "")
    return Path(value) if value and os.path.isabs(value) else None


def data_home() -> Path:
    override = _home_override()
    return override / "data" if override else _xdg("XDG_DATA_HOME", ".local/share") / APP


def state_home() -> Path:
    override = _home_override()
    return override / "state" if override else _xdg("XDG_STATE_HOME", ".local/state") / APP


def cache_home() -> Path:
    override = _home_override()
    return override / "cache" if override else _xdg("XDG_CACHE_HOME", ".cache") / APP


def runtime_home() -> Path | None:
    """Per-session directory for short-lived files ($XDG_RUNTIME_DIR/nulavio), or None.

    The XDG directory must be an absolute path, owned by the user and private
    (0700, as the spec requires); otherwise it is not used.
    """
    override = _home_override()
    if override:
        return override / "runtime"
    value = os.environ.get("XDG_RUNTIME_DIR", "")
    if not value or not os.path.isabs(value):
        return None
    try:
        if check_private(Path(value), PRIVATE_DIR_MODE):
            return None
    except (OSError, UnsafePathError):
        return None
    return Path(value) / APP


def profiles_root() -> Path:
    return data_home() / "profiles"


def config_dir() -> Path:
    return repo_root() / "browser" / "config"


def assets_dir() -> Path:
    return repo_root() / "docs" / "brand" / "assets"


def mountinfo_lines(*, strict: bool = False) -> list[bytes]:
    """/proc/self/mountinfo, one line per mount, as bytes. Split its fields on b" " only: the kernel escapes that
    one, not other white space a name may hold, and :func:`unescape_mount_field` turns a field back into the name,
    decoded as paths are (os.fsdecode), so a mount point whose name is not valid in that encoding (another disk's, a
    user's) neither raises nor hides the one asked about (#926 review, round 2; #942). Empty when it cannot be
    read, or with `strict` the OSError is raised: for a caller to whom an empty table would say "nothing mounted"
    when it means "not known" (#1042 review, round 2)."""
    try:
        return Path("/proc/self/mountinfo").read_bytes().split(b"\n")
    except OSError:
        if strict:
            raise
        return []


def unescape_mount_field(field: bytes) -> str:
    """A path field of /proc/self/mountinfo, which escapes space, tab, newline and backslash as octal, decoded as
    paths are. It is unescaped before it is decoded: in an encoding whose second byte of a character may be a
    backslash (GBK, Big5, Shift-JIS), decoding first would take the escape's backslash into the character (#951
    review, round 2)."""
    unescaped = field.replace(b"\\040", b" ").replace(b"\\011", b"\t").replace(b"\\012", b"\n")
    return os.fsdecode(unescaped.replace(b"\\134", b"\\"))


def ensure_private_dir(path: Path) -> Path:
    """Create ``path`` (and missing parents) with mode 0700.

    Refuses symlinks and directories owned by another user, then tightens
    permissions if they are broader than 0700. Returns the path.
    """
    path = Path(path)
    missing = []
    probe = path
    while not probe.exists() and not probe.is_symlink():
        missing.append(probe)
        probe = probe.parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory, PRIVATE_DIR_MODE)
        except FileExistsError:
            pass  # created meanwhile by another thread or process; checked below
    check_private(path, PRIVATE_DIR_MODE, fix=True)
    return path


def check_private(path: Path, mode: int, fix: bool = False) -> list[str]:
    """Return problems with ``path``'s ownership/mode; optionally fix the mode."""
    problems: list[str] = []
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise UnsafePathError(f"refusing to use symlink: {path}")
    if st.st_uid != os.getuid():
        raise UnsafePathError(f"not owned by the current user: {path}")
    current = stat.S_IMODE(st.st_mode)
    if current & ~mode:
        problems.append(f"{path}: mode {current:04o} broader than {mode:04o}")
        if fix:
            os.chmod(path, mode)
    return problems


def is_text(value: object) -> bool:
    """A string that can be printed or written as UTF-8. JSON allows a lone surrogate ("\\ud800"), which cannot (#675)."""
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def read_private_file(path: Path, limit: int | None = None) -> bytes:
    """Read a file the launcher trusts, such as one in a profile the browser can write.

    The last component is opened without following a symlink and without blocking on a FIFO, and the open file
    must be a regular file owned by the current user; otherwise ``UnsafePathError``. A missing file raises
    ``FileNotFoundError`` as ``open`` does. With `limit`, at most that many bytes and one more are read, and a longer
    file raises ``FileTooLargeError``: one put there by hand is never read whole, into memory (#841).
    """
    path = Path(path)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise UnsafePathError(f"refusing to use symlink: {path}") from None
        raise
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise UnsafePathError(f"not a regular file: {path}")
        if st.st_uid != os.getuid():
            raise UnsafePathError(f"not owned by the current user: {path}")
        if limit is None:
            return handle.read()
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise FileTooLargeError(f"larger than {limit} bytes: {path}")
    return data


def write_private_file(path: Path, data: str | bytes, *, via: Path | None = None) -> None:
    """Atomically replace path with a 0600 file. For a journaled write, consume the caller's empty
    staging marker in the final rename. Leave it empty on failure, even on a full filesystem.

    The temporary file's name is random, not the PID: a writer killed before its rename leaves its file, and a later
    process that got the same PID could not write here at all (#844). It is still opened with O_EXCL and O_NOFOLLOW,
    so nothing already at that name, a link included, is written through."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.tmp-{secrets.token_hex(8)}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, PRIVATE_FILE_MODE)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data.encode("utf-8") if isinstance(data, str) else data)
            handle.flush()
            os.fsync(handle.fileno())
            if via is not None:
                os.replace(tmp, via)
                try:
                    os.replace(via, path)
                except OSError:
                    # This descriptor still names our private inode. Discard the staged contents without
                    # following a pathname or allocating another file on a possibly full filesystem.
                    os.ftruncate(handle.fileno(), 0)
                    raise
                return
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
