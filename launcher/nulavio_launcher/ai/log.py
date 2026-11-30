"""Logs of `nulavio ai serve` that never wait for the client (#1035).

The Bridge's client may give it a stderr pipe and never read it. A `print` to sys.stderr blocks once that pipe is
full (about 64 KiB), and the thread left waiting holds the lock of sys.stderr, which the interpreter's exit waits for
when it flushes the stream (the same mechanism as #886 for stdout). Here a line goes straight to the file descriptor,
and only when poll() says the pipe has room for it: a write of at most PIPE_BUF bytes to a pipe that poll() calls
writable does not block. A line that does not fit is dropped and counted, and the next line that goes out first says
how many were lost. The descriptor's flags are never changed: O_NONBLOCK belongs to the open file description, which
the client shares.

The line is encoded as the stream would (its encoding and error handler). A write cut short (a file at its size
limit) counts the line as lost and keeps the earlier ones counted.

What it covers: a pipe, which is what an MCP client gives its server, and a Unix stream socket. What it does not:
a terminal whose other side nobody reads can still make a write wait after poll() calls it writable (#1049), and
another process writing to the same pipe between the poll and the write could still make that one write wait. The
Bridge's own children (the engine, the approval dialog) get /dev/null as their stderr.
"""

from __future__ import annotations

import os
import select
import sys
import threading

LINE = select.PIPE_BUF  # the most one log line may take, the note of lost lines included
_lock = threading.Lock()  # one poll and one write at a time; neither blocks, so no one waits long here
_count_lock = threading.Lock()  # held only to count, never across a write
_dropped = 0


def log(text: str) -> None:
    """Write one line to stderr if it fits now, else drop it. Never blocks on a pipe nobody reads and never raises."""
    stream = sys.stderr
    try:
        fd = stream.fileno()
    except Exception:
        # Not a file (None, a test's StringIO, a stream with no descriptor): its own write, which a pipe nobody reads
        # cannot block. A stream that cannot take it (closed) loses the line, which is counted.
        try:
            stream.write(text + "\n")
            stream.flush()
        except Exception:
            _count()
        return
    encoding = getattr(stream, "encoding", None) or "utf-8"
    errors = getattr(stream, "errors", None) or "backslashreplace"
    if not _lock.acquire(timeout=1):  # only if a write waited after all (another writer filled the pipe)
        _count()
        return
    try:
        _write(fd, text, encoding, errors)
    except Exception:
        _count()
    finally:
        _lock.release()


def _write(fd: int, text: str, encoding: str, errors: str) -> None:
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
    head = _encode(note, encoding, errors)
    end = _encode("\n", encoding, errors)
    body = _encode(text, encoding, errors)
    while len(head) + len(body) + len(end) > LINE:  # cut whole characters until it fits
        text = text[: min(len(text) - 1, len(text) * (LINE - len(head) - len(end)) // len(body))]
        body = _encode(text, encoding, errors)
    data = head + body + end
    if os.write(fd, data) < len(data):  # one write: no loop that would wait for the rest
        _count()  # cut short: this line counts as lost, and the earlier ones stay counted
        return
    if dropped:
        with _count_lock:
            _dropped -= dropped


def _encode(text: str, encoding: str, errors: str) -> bytes:
    try:
        return text.encode(encoding, errors)
    except (LookupError, UnicodeError):  # an encoding or handler the codecs do not know, or a strict one that fails
        return text.encode("utf-8", "backslashreplace")


def _count() -> None:
    global _dropped
    with _count_lock:
        _dropped += 1
