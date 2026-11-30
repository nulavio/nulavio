"""Logs of `nulavio ai serve` that never wait for the client (#1035).

The Bridge's client may give it a stderr pipe and never read it. A `print` to sys.stderr blocks once that pipe is
full (about 64 KiB), and the thread left waiting holds the lock of sys.stderr, which the interpreter's exit waits for
when it flushes the stream (the same mechanism as #886 for stdout). Here a line goes straight to the file descriptor,
and only when poll() says the pipe has room for it: a write of at most PIPE_BUF bytes to a pipe that poll() calls
writable does not block. A line that does not fit is dropped and counted, and the next line that goes out first says
how many were lost. The descriptor's flags are never changed: O_NONBLOCK belongs to the open file description, which
the client shares.

What it does not cover: another process writing to the same pipe between the poll and the write could still make
that one write wait. The Bridge's own children (the engine, the approval dialog) get /dev/null as their stderr.
"""

from __future__ import annotations

import contextlib
import os
import select
import sys
import threading

LINE = select.PIPE_BUF  # the most one log line may take, the note of lost lines included
_lock = threading.Lock()  # one poll and one write at a time; neither blocks, so no one waits long here
_count_lock = threading.Lock()  # held only to count, never across a write
_dropped = 0


def log(text: str) -> None:
    """Write one line to stderr if it fits now, else drop it. Never blocks on the reader and never raises."""
    stream = sys.stderr
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        # Not a file (None, or a test's StringIO): its own write, which a pipe nobody reads cannot block.
        with contextlib.suppress(Exception):
            stream.write(text + "\n")
            stream.flush()
        return
    if not _lock.acquire(timeout=1):  # only if a write waited after all (another writer filled the pipe)
        _count()
        return
    try:
        _write(fd, text)
    except Exception:
        _count()
    finally:
        _lock.release()


def _write(fd: int, text: str) -> None:
    global _dropped
    poller = select.poll()
    poller.register(fd, select.POLLOUT)
    events = poller.poll(0)
    if not events or not events[0][1] & select.POLLOUT:
        _count()  # full, closed, or not a descriptor any more
        return
    with _count_lock:
        dropped = _dropped
    note = f"nulavio-ai: {dropped} log line{'s' if dropped != 1 else ''} dropped: stderr was not read\n" if dropped else ""
    head = note.encode()
    body = (text + "\n").encode(errors="replace")
    if len(head) + len(body) > LINE:
        body = body[: LINE - len(head) - 1].decode(errors="ignore").encode() + b"\n"
    os.write(fd, head + body)  # one write: no loop that would wait for the rest
    if dropped:
        with _count_lock:
            _dropped -= dropped


def _count() -> None:
    global _dropped
    with _count_lock:
        _dropped += 1
