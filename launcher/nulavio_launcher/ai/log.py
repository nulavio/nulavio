"""Logs of `nulavio ai serve` that never wait for the client (#1035).

The Bridge's client may give it a stderr pipe and never read it. A `print` to sys.stderr blocks once that pipe is
full (about 64 KiB), and the thread left waiting holds the lock of sys.stderr, which the interpreter's exit waits for
when it flushes the stream (the same mechanism as #886 for stdout). Here a line goes straight to the file descriptor,
and only when poll() says the pipe has room for it: a write of at most PIPE_BUF bytes to a pipe that poll() calls
writable does not block. A line that does not fit is dropped and counted, and the next line that goes out first says
how many were lost. The descriptor's flags are never changed: O_NONBLOCK belongs to the open file description, which
the client shares. A Unix socket can be writable by poll() and still not take a whole line (a small send buffer), so
there the line goes out in one send that does not wait (MSG_DONTWAIT, which changes no flag).

The line is encoded as the stream would (its encoding and error handler, through one encoder per stream, so a
byte-order mark goes out once); a line its codec cannot encode (a strict Latin-1 stream) is counted as lost, and only
a codec Python does not know gets UTF-8. A write cut short (a file at its size limit, a socket with less room than the
line, a text stream that takes part of it) counts the line as lost and keeps the earlier ones counted, and the next
line starts on a line of its own: a cut that splits a character (or a UTF-16 code unit) first sends the bytes that
finish it, so the stream still decodes.

All of this belongs to the stream it was written for (#1057): the lines lost, a line left open, the bytes owed and the
encoder. A host that swaps sys.stderr, or two streams in use at once, keep them apart, and the count of lost lines is
taken by the one write that says it. The state is found by the stream's identity and holds it only weakly, so a
stream its owner drops is not kept open; one that cannot be weakly referenced (None) keeps no state, so what it loses
is not reported.

A terminal is different (#1049): poll() calls a pseudo-terminal writable once a few hundred bytes of it are read, and
a blocking write of a whole line then waits for the rest. So a line for a terminal goes out through a description of
its own, opened again from /proc/self/fd with O_NONBLOCK (and O_NOCTTY, so it never becomes this process's
controlling terminal): the write takes what fits and the rest of the line is counted as lost, as for a socket. The
client's description, which the shell that started it may share, keeps its flags; setting O_NONBLOCK on it, even for
one write, would make the other writers to that terminal fail with EAGAIN meanwhile, and stay set if this process
were killed in between. A terminal that cannot be opened again (no /proc, a terminal of another user, the master side
of a pseudo-terminal, which would make a new one) loses the line, counted, rather than risk a write that waits. A
terminal the user stopped with Ctrl-S loses lines in the same way instead of holding them.

What Python itself writes to stderr goes through here too once `capture_uncaught()` ran (#1045, for the rest of the
process of `nulavio ai serve`): the traceback of an exception nothing catches, in the main thread (sys.excepthook)
or in another (threading.excepthook), the one of an exception Python can only ignore (sys.unraisablehook, a __del__
that fails), and its warnings (warnings.showwarning). A short line that says what failed goes first, then the
traceback one line at a time, so what does not fit is dropped and counted like any other line. The exit status is
Python's own (1 for an uncaught exception), since only the printing is replaced.

What it covers: a pipe, which is what an MCP client gives its server, a Unix socket and a terminal. What it does not:
another process writing to the same pipe between the poll and the write could still make that one write wait. The
Bridge's own children (the engine, the approval dialog) get /dev/null as their stderr.
"""

from __future__ import annotations

import codecs
import os
import select
import socket
import stat
import sys
import threading
import traceback
import warnings
import weakref

LINE = select.PIPE_BUF  # the most one log line may take, the note of lost lines included
_lock = threading.Lock()  # one poll and one write at a time; neither blocks, so no one waits long here
_count_lock = threading.Lock()  # held only to count or to look a stream up, never across a write
_local = threading.local()  # `busy` while this thread writes a line: a hook that runs then (a warning, a collection
# inside the write) drops its lines, uncounted, since the locks it would take may be this thread's, held now
_warnings_before = None  # warnings.showwarning before capture_uncaught(), for a warning that has a file of its own


class _Stream:
    """What the log keeps for one stream. Never the stream itself."""

    __slots__ = ("codec", "dropped", "encoder", "open", "tail")

    def __init__(self) -> None:
        self.dropped = 0  # lines lost since the last note
        self.open = False  # a write cut short left its line without an end: the next one starts on a new line
        self.tail = b""  # the bytes that finish a character such a write cut in two
        self.codec: tuple | None = None  # (encoding, errors) the encoder was made for
        self.encoder = None  # its incremental encoder, or None when the codec is unknown (UTF-8 then)


_streams: dict[int, tuple[weakref.ref, _Stream]] = {}  # id(stream) -> (a weak reference to it, its state)


def _state(stream) -> _Stream:
    """The state of this stream, made on its first line. Never raises."""
    key = id(stream)
    with _count_lock:
        entry = _streams.get(key)
        if entry is not None and entry[0]() is stream:
            return entry[1]
        state = _Stream()
        try:
            ref = weakref.ref(stream, lambda ref, key=key: _forget(key, ref))
        except TypeError:  # None, or a stream without weak references: a state of this line only
            return state
        _streams[key] = (ref, state)
        return state


def _forget(key: int, ref) -> None:
    """A stream was collected: its state goes too. No lock: the collector may run while this thread holds one."""
    entry = _streams.get(key)
    if entry is not None and entry[0] is ref:
        _streams.pop(key, None)


def log(text: str) -> None:
    """Write one line to stderr if it fits now, else drop it. Never blocks on a pipe nobody reads and never raises."""
    busy = getattr(_local, "busy", False)
    _local.busy = True  # the hooks below write nothing while this thread writes a line
    try:
        _log(text)
    finally:
        _local.busy = busy


def _log(text: str) -> None:
    stream = sys.stderr
    state = _state(stream)
    try:
        fd = stream.fileno()
    except Exception:
        _to_stream(stream, state, text)
        return
    if not _lock.acquire(timeout=1):  # only if a write waited after all (another writer filled the pipe)
        _count(state)
        return
    try:
        _write(fd, stream, state, text)
    except Exception:
        _count(state)
    finally:
        _lock.release()


def _to_stream(stream, state: _Stream, text: str) -> None:
    """Not a file (None, a test's StringIO, a stream with no descriptor): its own write, which a pipe nobody reads
    cannot block. A stream that cannot take it (closed) or takes only part of it loses the line, which is counted
    with the earlier ones."""
    with _count_lock:
        dropped, state.dropped = state.dropped, 0
        start = "\n" if state.open else ""
    line = start + _note(dropped) + text + "\n"
    try:
        written = stream.write(line)
        stream.flush()
    except Exception:
        with _count_lock:
            state.dropped += dropped + 1
        return
    if isinstance(written, int) and not isinstance(written, bool) and 0 <= written < len(line):
        with _count_lock:  # cut short: this line counts as lost, and the earlier ones stay counted
            state.dropped += dropped + 1
            state.open = state.open or written > 0
        return
    with _count_lock:
        state.open = False


def _write(fd: int, stream, state: _Stream, text: str) -> None:
    poller = select.poll()
    poller.register(fd, select.POLLOUT)
    events = poller.poll(0)
    if not events or not events[0][1] & select.POLLOUT:
        _count(state)  # full, closed, or not a descriptor any more
        return
    encoder = _encoder(stream, state)
    with _count_lock:  # taken: whatever else writes to this stream meanwhile does not say them again
        dropped, state.dropped = state.dropped, 0
    at = encoder.getstate() if encoder else None
    owed = state.tail
    head = ("\n" if state.open else "") + _note(dropped)
    try:
        data = owed + _encode(encoder, at, head + text + "\n")
        if len(data) > LINE:
            room = LINE - len(owed) - len(_encode(encoder, at, head + "\n"))
            while len(data) > LINE:  # cut whole characters until it fits
                body = len(data) - (LINE - room)
                text = text[: min(len(text) - 1, len(text) * room // body)]
                data = owed + _encode(encoder, at, head + text + "\n")
        # One write: no loop that would wait for the rest.
        mode = os.fstat(fd).st_mode
        if stat.S_ISSOCK(mode):
            sent = _send(fd, data)
        elif stat.S_ISCHR(mode) and os.isatty(fd):
            sent = _to_terminal(fd, data)
        else:
            sent = os.write(fd, data)
    except Exception:
        if encoder:
            encoder.setstate(at)  # nothing went out: a byte-order mark is still to come
        with _count_lock:
            state.dropped += dropped  # the caller counts this line
        raise
    if sent < len(data):
        if sent <= len(owed):  # none of this line went out: what is still owed stays owed
            state.tail = owed[sent:]
            if encoder:
                encoder.setstate(at)
        else:  # a part did: the bytes that finish its last character are owed to the next write
            state.open = True
            state.tail = _rest(encoder, at, head + text + "\n", sent - len(owed))
            _encode(encoder, at, head + text + "\n")  # the encoder as after the whole line (its mark sent)
        with _count_lock:  # cut short: this line counts as lost, and the earlier ones stay counted
            state.dropped += dropped + 1
        return
    state.open, state.tail = False, b""


def _rest(encoder, at, text: str, sent: int) -> bytes:
    """The bytes after the first `sent` of this text's encoding, up to the end of the character they cut (b"" when
    they end on one). The whole text encoded, so each of its beginnings does."""
    low, high = 0, len(text)
    while low < high:  # the fewest characters whose bytes reach past the cut
        middle = (low + high) // 2
        if len(_encode(encoder, at, text[:middle])) < sent:
            low = middle + 1
        else:
            high = middle
    return _encode(encoder, at, text[:low])[sent:]


def _send(fd: int, data: bytes) -> int:
    if socket.getdefaulttimeout() is not None:  # a socket object would then set O_NONBLOCK on the shared description
        raise BlockingIOError
    sock = socket.socket(fileno=fd)
    try:
        return sock.send(data, socket.MSG_DONTWAIT)  # raises BlockingIOError when no byte fits
    finally:
        sock.detach()  # the descriptor stays stderr's


def _to_terminal(fd: int, data: bytes) -> int:
    """One write to a terminal through a description of its own that does not wait (#1049): what fits goes out,
    and BlockingIOError when nothing does. The descriptor's own flags stay as they are."""
    link = f"/proc/self/fd/{fd}"
    if os.path.basename(os.readlink(link)) == "ptmx":  # a pseudo-terminal's master: opening it would make a new one
        raise BlockingIOError
    own = os.open(link, os.O_WRONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC)
    try:
        return os.write(own, data)
    finally:
        os.close(own)


def _note(dropped: int) -> str:
    return f"nulavio-ai: {dropped} log line{'s' if dropped != 1 else ''} dropped: stderr was not read\n" if dropped else ""


def _encoder(stream, state: _Stream):
    """The incremental encoder of this stream's codec, made again when its codec changes; None when the codec is
    unknown (UTF-8 then). A stream whose encoding or handler cannot be read gets UTF-8 and backslashreplace."""
    try:
        encoding = getattr(stream, "encoding", None) or "utf-8"
        errors = getattr(stream, "errors", None) or "backslashreplace"
    except Exception:
        encoding, errors = "utf-8", "backslashreplace"
    if state.codec != (encoding, errors):
        try:
            encoder = codecs.getincrementalencoder(encoding)(errors)
        except LookupError:
            encoder = None
        state.codec, state.encoder, state.tail = (encoding, errors), encoder, b""
    return state.encoder


def _encode(encoder, at, text: str) -> bytes:
    """The text as the stream would write it after what already went out (at), or in UTF-8 when its codec is
    unknown. Raises what the stream would (UnicodeEncodeError for a strict handler, LookupError for one the codecs do
    not know), the encoder left as it was: that line is lost, not written in another encoding."""
    if encoder is None:
        return text.encode("utf-8", "backslashreplace")
    encoder.setstate(at)
    try:
        return encoder.encode(text)
    except Exception:
        encoder.setstate(at)
        raise


def _count(state: _Stream) -> None:
    with _count_lock:
        state.dropped += 1


def capture_uncaught() -> None:
    """From now on, for the rest of the process, what Python itself would print to stderr goes through log() (#1045):
    the traceback of an exception nothing catches, in any thread, one Python can only ignore, and a warning. Not
    undone when `nulavio ai serve` returns: the main thread's traceback is printed after, and a daemon thread may
    still fail while the interpreter exits."""
    global _warnings_before
    if warnings.showwarning is not _showwarning:
        _warnings_before = warnings.showwarning
    sys.excepthook = _excepthook
    sys.unraisablehook = _unraisablehook
    threading.excepthook = _thread_excepthook
    warnings.showwarning = _showwarning


def _excepthook(kind, value, tb) -> None:
    _report(f"nulavio-ai: an error nothing caught: {_name(kind)}", kind, value, tb)


def _thread_excepthook(args) -> None:
    if args.exc_type is SystemExit:  # as Python's own: a thread that exits says nothing
        return
    try:
        where = f" in thread {args.thread.name}" if args.thread is not None else ""
    except Exception:
        where = ""
    _report(f"nulavio-ai: an error nothing caught{where}: {_name(args.exc_type)}", args.exc_type, args.exc_value,
            args.exc_traceback)  # fmt: skip


def _unraisablehook(args) -> None:
    _report(f"nulavio-ai: an error Python ignored: {_name(args.exc_type)}", args.exc_type, args.exc_value,
            args.exc_traceback)  # fmt: skip


def _showwarning(message, category, filename, lineno, file=None, line=None) -> None:
    """A warning for stderr goes through log(), one line at a time; one for a file of its own goes there as before."""
    if file is not None and file is not sys.stderr and _warnings_before is not None:
        _warnings_before(message, category, filename, lineno, file, line)
        return
    if getattr(_local, "busy", False):
        return
    try:
        lines = warnings.formatwarning(message, category, filename, lineno, line).splitlines()
    except Exception:
        lines = [f"nulavio-ai: a warning: {_name(category)}"]
    for text in lines:
        log(text)


def _report(summary: str, kind, value, tb) -> None:
    """A short line that says what failed, then the traceback one line at a time: what does not fit is dropped and
    counted. Never raises and never writes through sys.stderr, whose lock a blocked write would hold."""
    if getattr(_local, "busy", False):
        return
    log(summary)
    try:
        lines = "".join(traceback.format_exception(kind, value, tb)).splitlines()
    except Exception:
        return
    for text in lines:
        log(text)


def _name(kind) -> str:
    try:
        return kind.__qualname__
    except Exception:
        return "exception"
