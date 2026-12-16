"""The trace of a moved tab's delivery, for tests/integration/test_routing.py test_06b (#1559).

test_06b sometimes finds the moved page requested twice and two tabs of it in Trabalho, 0.02 s apart. The one path found
that can deliver a command line twice: Pessoal's synchronous send times out at the D-Bus client although Trabalho got
the call, so the Shell starts an engine with the same line, and that engine forwards it to Trabalho over D-Bus. This
module keeps what shows which way a run went: `dbus-monitor` on the session's private bus (the engine's remote service
calls `OpenURL` on the instance's bus name, toolkit/components/remote/nsDBusRemoteClient.cpp), the decoded command
lines it carried, and a compact summary of those beside what the test recorded in both engines.

Tracing is passive and never fails a test: a missing `dbus-monitor` or `dbus-send` (CI containers may have neither), a
bus that is not there, or a monitor that would not start leaves a note that says so, and everything else still runs.
Like trace_clock, this module imports nothing of the harness and finds or starts no engine, so the unit suite checks it
(tests/unit/test_routing_trace.py) without a browser.
"""

from __future__ import annotations

import base64
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

# What the monitor keeps: the remote service's call (its interface is org.mozilla.<app>, so only the member is matched:
# MOZ_DBUS_APP_NAME can change the app's part), every other call to an object under /org/mozilla/ (the client's
# g_dbus_proxy_new_for_bus_sync loads the Remote object's properties first, a call that can wait as long as OpenURL),
# every reply and error (the calls' own are picked out by reply_serial), and the bus's NameOwnerChanged signals, which
# say which connection owns which name when.
MATCH_RULES = (
    "type='method_call',member='OpenURL'",
    "type='method_call',path_namespace='/org/mozilla'",
    "type='method_return'",
    "type='error'",
    "type='signal',sender='org.freedesktop.DBus',member='NameOwnerChanged'",
)
KINDS = ("method call", "method return", "error", "signal")
HEADER = re.compile(r"^(method call|method return|error|signal) time=(\S+) (.*)$")
STRING_ARG = re.compile(r'^\s*string "(.*)"$', re.M)
HEX_BYTE = re.compile(r"\b[0-9a-f]{2}\b")
ATTACH_WAIT = 5.0  # seconds for the monitor to show it is attached (the bus's NameAcquired to it, its first message)


def monitor_argv(binary: str, address: str) -> list[str]:
    return [binary, "--address", address, "--monitor", *MATCH_RULES]


class BusMonitor:
    """`dbus-monitor` on a private bus, writing to `out` (flushed at each message, so the file can be read while it
    runs). `start` and `stop` never raise: what went wrong is in `note`, `started` says whether it ever ran (its file
    is then the trace, whatever came after) and `active` whether it runs."""

    def __init__(self, address: str | None, out: Path, which: Callable[[str], str | None] = shutil.which):
        self.address = address
        self.out = Path(out)
        self.which = which
        self.process: subprocess.Popen | None = None
        self.started = False
        self.note = "not started"

    @property
    def active(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def start(self) -> subprocess.Popen | None:
        """Start the monitor; the process, or None (see `note`)."""
        if not self.address:
            self.note = "no D-Bus trace: the session has no private bus (no dbus-daemon), nothing to watch"
            return None
        binary = self.which("dbus-monitor")
        if binary is None:
            self.note = "no D-Bus trace: dbus-monitor is not installed here"
            return None
        try:
            with open(self.out, "wb") as output:
                self.process = subprocess.Popen(
                    monitor_argv(binary, self.address),
                    env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
        except OSError as e:
            self.process = None
            self.note = f"no D-Bus trace: dbus-monitor did not start ({e})"
            return None
        self.started = True
        deadline = time.monotonic() + ATTACH_WAIT
        while time.monotonic() < deadline and self.process.poll() is None and "member=NameAcquired" not in self.text():
            time.sleep(0.05)
        if self.process.poll() is not None:
            self.note = f"no D-Bus trace: dbus-monitor exited with {self.process.returncode}: {self.text()[-300:]!r}"
        elif "member=NameAcquired" not in self.text():
            self.note = f"D-Bus trace in {self.out.name}, but the monitor did not show it was attached in {ATTACH_WAIT} s"
        else:
            self.note = f"D-Bus trace in {self.out.name}"
        return self.process

    def status(self) -> str:
        """`note`, and whether the monitor has exited since it started (it does when the bus goes)."""
        if self.started and self.process is not None and self.process.poll() is not None:
            return f"{self.note}; dbus-monitor exited with {self.process.returncode}, the trace ends there"
        return self.note

    def stop(self) -> None:
        """Stop and reap the monitor; never raises. The handle stays until a wait reaps it, so a later call can retry
        (the session's clean-up also kills and reaps it, as a tracked child)."""
        process = self.process
        if process is None:
            return
        try:
            process.terminate()
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.note += "; dbus-monitor was not reaped 5 s after it was killed"
                return
            except OSError:
                pass
        except OSError:
            pass
        self.process = None

    def text(self) -> str:
        try:
            return self.out.read_text(errors="replace")
        except OSError:
            return ""

    def messages(self) -> list[dict] | None:
        """The messages so far, or None when the monitor never ran."""
        return parse_monitor(self.text()) if self.started else None


def parse_monitor(text: str) -> list[dict]:
    """The messages of dbus-monitor's --monitor output: each a dict with `kind` (method call, method return, error,
    signal), `time` (seconds since the epoch, the monitor's clock), the header's fields (sender, destination, serial,
    reply_serial, path, interface, member, error_name; None when absent), `strings` (its one-line string arguments) and
    `payload` (its byte array, or None). A line that is no header belongs to the message before it."""
    messages: list[dict] = []
    body: list[str] = []

    def close() -> None:
        if messages:
            joined = "\n".join(body)
            messages[-1]["strings"] = STRING_ARG.findall(joined)
            messages[-1]["payload"] = byte_array(joined)
        body.clear()

    for line in text.splitlines():
        match = HEADER.match(line)
        if not match:
            body.append(line)
            continue
        close()
        try:
            when = float(match.group(2))
        except ValueError:
            when = None
        fields = header_fields(match.group(3))
        messages.append({"kind": match.group(1), "time": when, **fields})
    close()
    return messages


def header_fields(rest: str) -> dict:
    fields = dict.fromkeys(("sender", "destination", "serial", "reply_serial", "path", "interface", "member", "error_name"))
    rest = rest.replace("destination=(null destination)", "destination=").replace(" -> ", " ")
    for token in rest.split():
        key, sep, value = token.rstrip(";").partition("=")
        if sep and key in fields:
            fields[key] = value or None
    for key in ("serial", "reply_serial"):
        try:
            fields[key] = int(fields[key]) if fields[key] is not None else None
        except ValueError:
            fields[key] = None
    return fields


def byte_array(body: str) -> bytes | None:
    """The first byte array of a message body: dbus-monitor prints one in hex (`array of bytes [ 02 00 ... ]`), or as a
    string when every byte is printable (`array of bytes "..."`, with ` + \\0` for a final NUL)."""
    start = body.find("array of bytes [")
    if start >= 0:
        end = body.find("]", start)
        return bytes(int(h, 16) for h in HEX_BYTE.findall(body[start + len("array of bytes [") : end if end >= 0 else None]))
    quoted = re.search(r'array of bytes "(.*)"( \+ \\0)?', body)
    if quoted:
        return quoted.group(1).encode("latin-1", "replace") + (b"\0" if quoted.group(2) else b"")
    return None


def decode_command_line(data: bytes | None) -> dict | None:
    """The command line the remote service sends (toolkit/components/remote/RemoteUtils.cpp, ConstructCommandLine):
    [argc][offset of each argument] as little-endian int32, then the working directory and each argument, each ending
    in NUL. {"cwd", "argv"}, or None when `data` is not one."""
    if not data or len(data) < 4:
        return None
    argc = int.from_bytes(data[:4], "little")
    head = 4 * (argc + 1)
    if argc < 0 or argc > 4096 or head > len(data):
        return None
    try:
        cwd = data[head : data.index(b"\0", head)].decode("utf-8", "replace")
        argv = []
        for i in range(argc):
            offset = int.from_bytes(data[4 * (i + 1) : 4 * (i + 2)], "little")
            argv.append(data[offset : data.index(b"\0", offset)].decode("utf-8", "replace"))
    except ValueError:
        return None
    return {"cwd": cwd, "argv": argv}


def bus_suffix(profile: str) -> str:
    """The last part of the bus name an instance takes for `profile` (nsDBusRemoteServer::Startup): its base64, with
    every character but [A-Za-z0-9_] made `_` (XREAppData::SanitizeNameForDBus). The whole name is cut at 255."""
    return re.sub(r"[^A-Za-z0-9_]", "_", base64.b64encode(profile.encode()).decode())


def label_of_name(name: str, profiles: dict[str, str]) -> str | None:
    """The label in `profiles` ({label: profile path}) whose bus name `name` is, or None."""
    last = name.rsplit(".", 1)[-1]
    for label, path in profiles.items():
        suffix = bus_suffix(path)
        if last == suffix or (len(last) >= 16 and suffix.startswith(last) and len(name) == 255):
            return label
    return None


class Owners:
    """Which unique connection owned which well-known name, when: the bus's NameOwnerChanged signals replayed in time
    order, with a snapshot ({name: unique}) for names taken before the monitor started (Pessoal's). A profile's instance
    stops and starts several times in a class, so a final mapping would name the wrong connection."""

    def __init__(self, messages: list[dict], snapshot: dict[str, str] | None = None):
        self.snapshot = dict(snapshot or {})
        self.changes: dict[str, list[tuple[float, str, str]]] = {}
        self.connected: dict[str, list[float | None]] = {}
        for m in messages:
            if m["kind"] != "signal" or m.get("member") != "NameOwnerChanged" or len(m.get("strings", [])) != 3:
                continue
            name, old, new = m["strings"]
            when = m["time"] if m["time"] is not None else 0.0
            if name.startswith(":"):
                span = self.connected.setdefault(name, [None, None])
                if new and span[0] is None:
                    span[0] = when
                if not new:
                    span[1] = when
            else:
                self.changes.setdefault(name, []).append((when, old, new))
        for history in self.changes.values():
            history.sort(key=lambda change: change[0])

    def owner(self, name: str, when: float) -> str | None:
        """The unique name owning `name` at `when` (None when nothing did, or it is not known)."""
        history = self.changes.get(name, [])
        before = [new for at, _old, new in history if at <= when]
        if before:
            return before[-1] or None
        if history:
            return history[0][1] or None  # its first change says who owned it before
        return self.snapshot.get(name)

    def names(self, unique: str, when: float) -> list[str]:
        """The well-known names `unique` owned at `when`."""
        return sorted(name for name in {*self.changes, *self.snapshot} if self.owner(name, when) == unique)


def open_urls(messages: list[dict], since: float | None = None, others: bool = False) -> list[dict]:
    """Each OpenURL call (at `since` or after), with its decoded command line and its reply: `reply` is "return",
    the error's name, or None when none came; `took` its seconds after the call (None when a time did not parse).
    `others`: instead, each other call to an object under /org/mozilla/ (`member` says which), with no line. The line
    keeps only `argv`: its working directory is the test runner's (the harness starts each engine in it), often a home
    path, and nothing here needs it."""
    replies = {}
    for m in messages:
        if m["kind"] in ("method return", "error") and m.get("reply_serial") is not None:
            replies.setdefault((m.get("destination"), m["reply_serial"]), m)
    calls = []
    for m in messages:
        if m["kind"] != "method call":
            continue
        if (m.get("member") == "OpenURL") == others or (others and not (m.get("path") or "").startswith("/org/mozilla/")):
            continue
        if since is not None and (m["time"] is None or m["time"] < since):
            continue
        reply = replies.get((m.get("sender"), m.get("serial")))
        calls.append(
            {
                "time": m["time"],
                "sender": m.get("sender"),
                "destination": m.get("destination"),
                "serial": m.get("serial"),
                "member": m.get("member"),
                "line": None if others else _argv_only(decode_command_line(m.get("payload"))),
                "reply": None if reply is None else ("return" if reply["kind"] == "method return" else reply.get("error_name")),
                "took": None if reply is None or reply["time"] is None or m["time"] is None else reply["time"] - m["time"],
            }
        )
    return calls


def _argv_only(line: dict | None) -> dict | None:
    return None if line is None else {"argv": line["argv"]}


def bus_snapshot(address: str | None, which: Callable[[str], str | None] = shutil.which) -> tuple[dict, dict, str | None]:
    """({well-known name: unique owner}, {unique name: PID}, note) from the bus itself (ListNames, GetNameOwner,
    GetConnectionUnixProcessID through dbus-send). Empty with a note when dbus-send or the bus is not there."""
    if not address:
        return {}, {}, "no bus snapshot: no private bus"
    binary = which("dbus-send")
    if binary is None:
        return {}, {}, "no bus snapshot: dbus-send is not installed here"

    def ask(method: str, *args: str) -> str | None:
        try:
            done = subprocess.run(
                [
                    binary,
                    f"--bus={address}",
                    "--print-reply",
                    "--reply-timeout=2000",
                    "--dest=org.freedesktop.DBus",
                    "/org/freedesktop/DBus",
                    f"org.freedesktop.DBus.{method}",
                    *args,
                ],
                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return done.stdout if done.returncode == 0 else None

    listed = ask("ListNames")
    if listed is None:
        return {}, {}, "no bus snapshot: ListNames did not answer"
    names = STRING_ARG.findall(listed)
    owners, pids = {}, {}
    for name in names:
        if name.startswith(":") or name == "org.freedesktop.DBus":
            continue
        reply = ask("GetNameOwner", f"string:{name}")
        found = STRING_ARG.findall(reply or "")
        if found:
            owners[name] = found[0]
    for name in names:
        if name.startswith(":"):
            reply = ask("GetConnectionUnixProcessID", f"string:{name}")
            found = re.findall(r"uint32 (\d+)", reply or "")
            if found:
                pids[name] = int(found[0])
    return owners, pids, None


def _at(when: float | None, t0: float) -> str:
    return "?" if when is None else f"{when - t0:+.3f} s"


GAVE_UP_MARGIN = 0.05  # seconds; a real give-up is followed by an engine's start before the reply comes


def _given_up(call: dict, sender: object) -> float | None:
    """When Pessoal's sendCommandLine that was waiting on `call` gave up (the epoch's seconds), if it did before the
    call's reply came: a record that threw, began by the call's time and ended after it, and ended clearly before the
    reply (GAVE_UP_MARGIN; or no reply came; a reply whose time is not known is not taken for a late one). The margin
    keeps a send that threw because an error reply came from being marked: Date.now() has whole milliseconds and the
    monitor sees a reply before the client does. A client's own timeout puts
    nothing on the bus, so a late return there reads like success, and only this tells it apart. None when no record
    fits."""
    if not isinstance(sender, list) or call.get("time") is None:
        return None
    for r in sender:
        try:
            if r.get("what") != "sendCommandLine" or not r.get("threw") or r.get("took") is None:
                continue
            began, ended = r["at"] / 1000, (r["at"] + r["took"]) / 1000
        except (KeyError, TypeError):
            continue
        during = began - 0.05 <= call["time"] <= ended
        late = call["took"] is not None and call["time"] + call["took"] > ended + GAVE_UP_MARGIN
        if during and (call["reply"] is None or late):
            return ended
    return None


def _reply(call: dict, t0: float, sender: object = None) -> str:
    """`sender` is Pessoal's records, passed only for a call Pessoal made: another instance's call to a stalled
    receiver can fall inside a send Pessoal gave up on, and is not one it waited for."""
    if call["reply"] is None:
        text = "no reply"
    else:
        text = f"{call['reply']} after " + ("? s" if call["took"] is None else f"{call['took']:.3f} s")
    gave_up = _given_up(call, sender)
    if gave_up is not None:
        text += f" (Pessoal's sendCommandLine had given up at {_at(gave_up, t0)})"
    return text


def _who(unique: str | None, when: float | None, t0: float, owners: Owners, profiles: dict, pids: dict, pid_labels: dict) -> str:
    if not unique:
        return "?"
    if not unique.startswith(":"):
        return f"{unique} [{label_of_name(unique, profiles) or 'name'}]"
    parts = []
    labels = sorted({label_of_name(n, profiles) or n for n in owners.names(unique, when or 0.0)})
    if labels:
        parts.append("=".join(labels))
    pid = pids.get(unique)
    if pid is not None:
        parts.append(f"pid {pid}" + (f" {pid_labels[pid]}" if pid in pid_labels else ""))
    span = owners.connected.get(unique)
    if span:
        parts.append(f"connected {_at(span[0], t0)}" + ("" if span[1] is None else f", gone {_at(span[1], t0)}"))
    return f"{unique} [{', '.join(parts) or 'unknown'}]"


def summarize(
    path: str,
    t0: float,
    *,
    bus_note: str,
    messages: list[dict] | None,
    snapshot: tuple[dict, dict, str | None] = ({}, {}, None),
    profiles: dict[str, str] | None = None,
    pid_labels: dict[int, str] | None = None,
    sender: object = None,
    receiver: object = None,
    hits: list[float] | None = None,
    installs: dict[str, float] | None = None,
) -> str:
    """The compact summary of one move: the OpenURL calls (all since `t0`, and which of them carry `path`), Pessoal's
    sendCommandLine and execProcess records (`sender`, a list, or what was read instead), Trabalho's handled command
    lines, opened tabs and windows and main-thread gaps (`receiver`, a dict, or what was read instead), and the
    fixture's requests of `path` (`hits`), all in seconds after `t0` (the epoch's, as the monitor's and Date.now()); and
    how long each instance took to answer the call that put its trace in before the move (`installs`, seconds): one that
    waited out a stopped main thread shows there, since the trace itself began after it. An OpenURL that Pessoal's
    sendCommandLine had given up on before its reply came says so: the client's timeout is its own, and the return
    the bus shows once the receiver answers would otherwise read as a delivery Pessoal saw."""
    profiles, pid_labels = profiles or {}, pid_labels or {}
    owners_snapshot, pids, snapshot_note = snapshot
    lines = [f"trace of {path} (#1559), seconds after the move's start:"]
    if messages is None:
        lines.append(f"  D-Bus: {bus_note}")
    else:
        owners = Owners(messages, owners_snapshot)

        def pessoals(c: dict) -> object:
            if not c["sender"]:
                return None
            labels = {label_of_name(n, profiles) for n in owners.names(c["sender"], c["time"] or 0.0)}
            labels.add(pid_labels.get(pids.get(c["sender"])))
            return sender if "Pessoal" in labels else None

        calls = open_urls(messages, since=t0 - 0.1)  # the monitor's clock and the test's are the same one
        carrying = [c for c in calls if c["line"] and any(path in a for a in c["line"]["argv"])]
        note = f"; {snapshot_note}" if snapshot_note else ""
        lines.append(f"  D-Bus: {len(carrying)} OpenURL with {path}, {len(calls)} OpenURL in all ({bus_note}{note})")
        for c in calls:
            argv = c["line"]["argv"][1:] if c["line"] else "undecoded"
            reply = _reply(c, t0, pessoals(c))
            mark = "*" if c in carrying else " "
            who = _who(c["sender"], c["time"], t0, owners, profiles, pids, pid_labels)
            to = _who(c["destination"], c["time"], t0, owners, profiles, pids, pid_labels)
            lines.append(f"   {mark}{_at(c['time'], t0)} {who} -> {to}: {argv}; {reply}")
        other = open_urls(messages, since=t0 - 0.1, others=True)
        lines.append(f"  D-Bus: {len(other)} other calls to /org/mozilla/ objects")
        for c in other:
            reply = _reply(c, t0, pessoals(c))  # the client's proxy loads the properties first, with the same timeout
            who = _who(c["sender"], c["time"], t0, owners, profiles, pids, pid_labels)
            to = _who(c["destination"], c["time"], t0, owners, profiles, pids, pid_labels)
            lines.append(f"    {_at(c['time'], t0)} {who} -> {to}: {c['member']}; {reply}")
    if isinstance(sender, list):
        lines.append(f"  Pessoal: {len(sender)} sendCommandLine/execProcess")
        for r in sender:
            took = "still running" if r.get("took") is None else f"took {r['took'] / 1000:.3f} s"
            threw = f", threw {r['threw']}" if r.get("threw") else ""
            lines.append(f"    {_at((r.get('at') or 0) / 1000, t0)} {r.get('what')}({r.get('args')}) {took}{threw}")
    else:
        lines.append(f"  Pessoal: {sender}")
    if isinstance(receiver, dict):
        handled = receiver.get("lines", [])
        with_path = sum(1 for h in handled if any(path in a for a in h.get("args", [])))
        lines.append(f"  Trabalho: {with_path} command lines with {path}, {len(handled)} in all")
        for h in handled:
            lines.append(f"    {_at(h['at'] / 1000, t0)} state {h.get('state')}: {h.get('args')}")
        tabs = receiver.get("tabs", [])
        lines.append(
            f"  Trabalho: {len(tabs)} TabOpen: "
            + ", ".join(f"{_at(t['at'] / 1000, t0)} w{t.get('window')} {t.get('url')}" for t in tabs)
        )
        if receiver.get("windows"):
            lines.append(
                "  Trabalho: windows opened: "
                + ", ".join(f"{_at(w['at'] / 1000, t0)} w{w.get('window')}" for w in receiver["windows"])
            )
        gaps = receiver.get("gaps", [])
        lines.append(
            "  Trabalho: main-thread gaps over 1 s: "
            + (", ".join(f"{g['gap'] / 1000:.3f} s ending {_at(g['at'] / 1000, t0)}" for g in gaps) or "none")
        )
    else:
        lines.append(f"  Trabalho: {receiver}")
    if installs:
        took = ", ".join(f"{label} {seconds:.3f} s" for label, seconds in installs.items())
        lines.append(f"  trace put in before the move: {took} (a long one waited for a stopped main thread)")
    lines.append("  requests: " + (", ".join(_at(h, t0) for h in hits) if hits is not None else "not read"))
    return "\n".join(lines)
