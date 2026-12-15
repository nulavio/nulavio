"""Write a set of pictures and the manifest that describes them into the tree as one step (#908).

``capture_site.py`` (``compose``, ``cut``) and ``scene_stills.py`` write pictures and a manifest that gives each
one's hash and time. The tree must never hold a manifest beside pictures it does not describe, so:

* `publish` writes every file beside its place first (``.<name>.part``), then renames each into place, the
  manifest last. A write that fails (a full disk) removes what it staged and changes nothing. While the files
  are renamed, Ctrl-C, SIGTERM, SIGHUP and SIGQUIT wait (they arrive once the set is in place), and a rename
  that fails puts back every file already replaced, from a link to it made before the first rename;
* `exclusive` holds a lock on a folder from before its manifest is read until the new set is in place, so two
  runs in one checkout never stage the same names or merge against the same manifest: the second one stops.

A signal sent to the process can reach any of its threads, so on the main thread the four signals' handlers are
also swapped for one that only notes them, and the signals noted are raised again once the set is in place. SIGKILL
or a power cut during the renames can still leave part of a set (and ``.part`` or ``.old`` files); the folders
are in Git, where ``git status`` shows it and ``git restore`` puts the published set back.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import signal
import threading
from collections.abc import Iterator
from pathlib import Path

HELD = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT}


@contextlib.contextmanager
def exclusive(folder: Path) -> Iterator[None]:
    """Hold the folder's own lock (flock on its descriptor, no file added to it), or stop if a run holds it."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f"{folder}: another run is writing here; run again once it has finished") from None
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the lock


@contextlib.contextmanager
def held_signals() -> Iterator[None]:
    """Hold HELD while the body runs: masked for this thread, and on the main thread (where Python runs every
    signal's handler) noted by a stand-in handler wherever the signal arrives. Each is delivered after the body."""
    came: list[int] = []
    previous = {}
    if threading.current_thread() is threading.main_thread():
        for sig in sorted(HELD):
            if signal.getsignal(sig) is not None:  # None: a handler set outside Python, which cannot be put back
                previous[sig] = signal.signal(sig, lambda signum, _frame: came.append(signum))
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, HELD)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)  # one pending for this thread reaches the stand-in now
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        # In the order they came, Ctrl-C last: its KeyboardInterrupt would stop any raised after it.
        for sig in sorted(dict.fromkeys(came), key=lambda sig: sig == signal.SIGINT):
            signal.raise_signal(sig)  # to the handler it was meant for


def publish(files: dict[Path, bytes]) -> None:
    """Write `files` (path -> bytes, the manifest last) as described above: all of them, or none."""
    staged: list[tuple[Path, Path]] = []
    try:
        for path, data in files.items():
            part = path.with_name(f".{path.name}.part")
            staged.append((part, path))
            part.write_bytes(data)
    except BaseException:
        for part, _ in staged:
            part.unlink(missing_ok=True)
        raise
    backups: dict[Path, Path] = {}
    replaced: list[Path] = []
    with held_signals():
        try:
            for _, path in staged:  # a second name for each file about to be replaced: no copy, no space
                if path.exists():
                    backup = path.with_name(f".{path.name}.old")
                    backup.unlink(missing_ok=True)
                    os.link(path, backup)
                    backups[path] = backup
            for part, path in staged:
                os.replace(part, path)
                replaced.append(path)
        except BaseException:
            for path in reversed(replaced):  # the set as it was: the old file back, or no file where there was none
                if path in backups:
                    os.replace(backups.pop(path), path)
                else:
                    path.unlink(missing_ok=True)
            raise
        finally:
            for part, _ in staged:
                part.unlink(missing_ok=True)
            for backup in backups.values():
                backup.unlink(missing_ok=True)
