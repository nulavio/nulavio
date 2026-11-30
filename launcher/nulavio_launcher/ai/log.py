"""Logs of `nulavio ai serve` that never wait for the client (#1035).

The Bridge's client may give it a stderr pipe and never read it. A `print` to sys.stderr blocks once that pipe is
full (about 64 KiB), and the thread left waiting holds the lock of sys.stderr, which the interpreter's exit waits for
when it flushes the stream (the same mechanism as #886 for stdout). Here a line goes straight to the file descriptor,
and only when poll() says the pipe has room for it: a write of at most PIPE_BUF bytes to a pipe that poll() calls
writable does not block. A line that does not fit is dropped and counted, and the next line that goes out first says
how many were lost. The descriptor's flags are never changed: O_NONBLOCK belongs to the open file description, which
the client shares. A Unix socket can be writable by poll() and still not take a whole line (a small send buffer), so
there the line goes out in one send that does not wait (MSG_DONTWAIT, which changes no flag).

The line is encoded as the stream would (its encoding and error handler, through one encoder kept while sys.stderr is
that stream, so a byte-order mark goes out once). A write cut short (a file at its size limit, a socket with less room
than the line) counts the line as lost and keeps the earlier ones counted, and the next line starts on a line of its
own: a cut that splits a character (or a UTF-16 code unit) first sends the bytes that finish it, so the stream still
decodes.

What it covers: a pipe, which is what an MCP client gives its server, and a Unix socket. What it does not: a terminal
whose other side nobody reads can still make a write wait after poll() calls it writable (#1049), and another process
writing to the same pipe between the poll and the write could still make that one write wait. The Bridge's own
children (the engine, the approval dialog) get /dev/null as their stderr.
"""

from __future__ import annotations

import codecs
import os
import select
import socket
import stat
import sys
import threading

LINE = select.PIPE_BUF  # the most one log line may take, the note of lost lines included
_lock = threading.Lock()  # one poll and one write at a time; neither blocks, so no one waits long here
_count_lock = threading.Lock()  # held only to count, never across a write
_dropped = 0
_open = False  # a write cut short left its line without an end: the next one starts on a new line
_tail = b""  # the bytes that finish a character such a write cut in two, for the stream in _sink only
_sink: tuple | None = None  # (stream, encoding, errors, its incremental encoder or None)


def log(text: str) -> None:
    """Write one line to stderr if it fits now, else drop it. Never blocks on a pipe nobody reads and never raises."""
    stream = sys.stderr
    try:
        fd = stream.fileno()
    except Exception:
        _to_stream(stream, text)
        return
    if not _lock.acquire(timeout=1):  # only if a write waited after all (another writer filled the pipe)
        _count()
        return
    try:
        _write(fd, stream, text)
    except Exception:
        _count()
    finally:
        _lock.release()


def _to_stream(stream, text: str) -> None:
    """Not a file (None, a test's StringIO, a stream with no descriptor): its own write, which a pipe nobody reads
    cannot block. A stream that cannot take it (closed) loses the line, which is counted with the earlier ones."""
    global _dropped
    with _count_lock:
        dropped, _dropped = _dropped, 0
    try:
        stream.write(_note(dropped) + text + "\n")
        stream.flush()
    except Exception:
        with _count_lock:
            _dropped += dropped + 1


def _write(fd: int, stream, text: str) -> None:
    global _dropped, _open, _tail
    poller = select.poll()
    poller.register(fd, select.POLLOUT)
    events = poller.poll(0)
    if not events or not events[0][1] & select.POLLOUT:
        _count()  # full, closed, or not a descriptor any more
        return
    with _count_lock:
        dropped = _dropped
    encoder = _encoder(stream)  # first: a stream of its own drops the bytes owed to another
    state = encoder.getstate() if encoder else None
    owed = _tail
    head = ("\n" if _open else "") + _note(dropped)
    data = owed + _encode(encoder, state, head + text + "\n")
    if len(data) > LINE:
        room = LINE - len(owed) - len(_encode(encoder, state, head + "\n"))
        while len(data) > LINE:  # cut whole characters until it fits
            body = len(data) - (LINE - room)
            text = text[: min(len(text) - 1, len(text) * room // body)]
            data = owed + _encode(encoder, state, head + text + "\n")
    try:
        # One write: no loop that would wait for the rest.
        sent = _send(fd, data) if stat.S_ISSOCK(os.fstat(fd).st_mode) else os.write(fd, data)
    except Exception:
        if encoder:
            encoder.setstate(state)  # nothing went out: a byte-order mark is still to come
        raise
    if sent < len(data):
        if sent <= len(owed):  # none of this line went out: what is still owed stays owed
            _tail = owed[sent:]
            if encoder:
                encoder.setstate(state)
        else:  # a part did: the bytes that finish its last character are owed to the next write
            _open = True
            _tail = _rest(encoder, state, head + text + "\n", sent - len(owed))
            _encode(encoder, state, head + text + "\n")  # the encoder as after the whole line (its mark sent)
        _count()  # cut short: this line counts as lost, and the earlier ones stay counted
        return
    _open, _tail = False, b""
    if dropped:
        with _count_lock:
            _dropped -= dropped


def _rest(encoder, state, text: str, sent: int) -> bytes:
    """The bytes after the first `sent` of this text's encoding, up to the end of the character they cut (b"" when
    they end on one). The text is encoded as _encode did: by the stream's codec, or in UTF-8 if that failed."""
    if encoder:
        encoder.setstate(state)
        try:
            encoder.encode(text)
        except (LookupError, UnicodeError):
            encoder = None
    low, high = 0, len(text)
    while low < high:  # the fewest characters whose bytes reach past the cut
        middle = (low + high) // 2
        if len(_encode(encoder, state, text[:middle])) < sent:
            low = middle + 1
        else:
            high = middle
    return _encode(encoder, state, text[:low])[sent:]


def _send(fd: int, data: bytes) -> int:
    if socket.getdefaulttimeout() is not None:  # a socket object would then set O_NONBLOCK on the shared description
        raise BlockingIOError
    sock = socket.socket(fileno=fd)
    try:
        return sock.send(data, socket.MSG_DONTWAIT)  # raises BlockingIOError when no byte fits
    finally:
        sock.detach()  # the descriptor stays stderr's


def _note(dropped: int) -> str:
    return f"nulavio-ai: {dropped} log line{'s' if dropped != 1 else ''} dropped: stderr was not read\n" if dropped else ""


def _encoder(stream):
    """The incremental encoder of this stream's codec, kept while sys.stderr is that stream; None when the codec is
    unknown (UTF-8 then). A stream whose encoding or handler cannot be read gets UTF-8 and backslashreplace."""
    global _sink, _tail
    try:
        encoding = getattr(stream, "encoding", None) or "utf-8"
        errors = getattr(stream, "errors", None) or "backslashreplace"
    except Exception:
        encoding, errors = "utf-8", "backslashreplace"
    if _sink is None or _sink[0] is not stream or _sink[1:3] != (encoding, errors):
        try:
            encoder = codecs.getincrementalencoder(encoding)(errors)
        except LookupError:
            encoder = None
        _sink, _tail = (stream, encoding, errors, encoder), b""
    return _sink[3]


def _encode(encoder, state, text: str) -> bytes:
    """The text as the stream would write it after what already went out (state), else in UTF-8."""
    if encoder:
        encoder.setstate(state)
        try:
            return encoder.encode(text)
        except (LookupError, UnicodeError):  # a handler the codecs do not know, or a strict one that fails
            encoder.setstate(state)
    return text.encode("utf-8", "backslashreplace")


def _count() -> None:
    global _dropped
    with _count_lock:
        _dropped += 1
