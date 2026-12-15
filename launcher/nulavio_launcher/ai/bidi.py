"""WebDriver BiDi client for the engine's remote agent (https://w3c.github.io/webdriver-bidi/).

One reader thread routes command results by id; callers block with a timeout
and an optional cancel event. A command whose cancel is already set is not sent
(#831), and a result is kept only while its command still waits for it: one that
comes after a timeout, a cancel or `until` is dropped (#765). Remote values are
converted to plain Python values, with DOM nodes kept as `{"sharedId": ...}` handles.

The open dialogs and the downloads are kept apart from the last 500 events, as the events arrive, so the events of
other tabs cannot push them out (#679). So is the newest event of each method for each tab, which a wait reads when
its event is no longer among those 500 (#1400). All three are bounded.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import queue
import threading
import time
from collections.abc import Callable

from .websocket import ConnectionClosed, WebSocket, WebSocketError


class BidiError(RuntimeError):
    def __init__(self, error: str, message: str = ""):
        super().__init__(f"{error}: {message}" if message else error)
        self.error = error


class PageError(BidiError):
    """An exception a script threw in the page: `text` is the page's own (untrusted, AI-T1), not the engine's."""

    def __init__(self, text: str):
        super().__init__("javascript error", text)
        self.text = text


class Cancelled(BidiError):
    def __init__(self):
        super().__init__("cancelled")


class Bidi:
    DIALOGS = 256  # tabs with a dialog open that are kept; the oldest goes first
    DOWNLOADS = 50  # downloads kept, the newest (downloads_list lists 50)
    WAIT_TABS = 1024  # tabs and frames whose newest events the waits can read past the 500 kept; least recent first out
    WAIT_METHODS = 16  # methods kept for each (the engines send six of them); the least recent goes first

    def __init__(self, port: int, timeout: float = 10.0):
        self.ws = WebSocket("127.0.0.1", port, "/session", timeout=timeout)
        self._ids = itertools.count(1)
        self._lock = threading.Condition()
        self._results: dict[int, dict] = {}
        self._waiting: set[int] = set()  # the ids of the commands still waiting for their result (#765)
        self._closed: str | None = None
        # Why the connection dropped: the reader refused what the engine sent (a message over the limit, a masked frame,
        # an unknown opcode, text that is not JSON, JSON that is not an object or is nested past the parser's limit, an
        # event whose method is not a string or whose params are not an object, an error reply whose error or message
        # is not a string, a success reply whose result is not an object), while the engine may still run, rather than
        # the engine closing its end, as one that quits by itself does (#1350, #1358, #1384).
        self._refused = False
        self._seq = 0
        self.events: list[tuple[int, dict]] = []
        # The dialog each tab has open, and the downloads in the order they began, each with its end once it came
        # (#679): read from here, not from `events`, which the events of other tabs push out after 500.
        self._dialogs: dict[str, dict] = {}
        # For each tab (context), the seq of the newest event of each method kept in `events` (#1400): a wait whose
        # event those 500 no longer hold finds it here. Only the seq, whatever the event's size; a closed tab's go (and
        # its frames'), and at most WAIT_TABS contexts with WAIT_METHODS methods each are kept.
        self._latest: dict[str, dict[str, int]] = {}
        self._downloads: list[list] = []  # [downloadWillBegin params, downloadEnd params or None]
        # Events with a handler (on()) go to it, in order, on a thread of their own: a handler may send
        # commands, whose results this reader delivers. They are not kept in `events`.
        self._handlers: dict[str, Callable[[dict], None]] = {}
        self._handled: queue.SimpleQueue[tuple[Callable[[dict], None], dict] | None] = queue.SimpleQueue()
        self._reader = threading.Thread(target=self._read_loop, name="bidi-reader", daemon=True)
        self._reader.start()
        threading.Thread(target=self._handle_loop, name="bidi-handler", daemon=True).start()
        # Page dialogs (alert, confirm, prompt) stay open for the agent to read and answer
        # with the `dialog` tool; leaving a page is never held up by "are you sure?".
        prompts = {"default": "ignore", "beforeUnload": "accept"}
        try:
            self.session = self.command(
                "session.new",
                {"capabilities": {"alwaysMatch": {"acceptInsecureCerts": False, "unhandledPromptBehavior": prompts}}},
            )
        except Exception:
            self.ws.close()
            raise

    @property
    def disconnected(self) -> bool:
        with self._lock:
            return self._closed is not None

    @property
    def refused(self) -> bool:
        """The connection dropped because the reader refused a message, not because the engine closed it (#1350)."""
        with self._lock:
            return self._refused

    def _disconnect(self, exc: Exception, refused: bool = False) -> None:
        with self._lock:
            self._closed = str(exc) or "closed"
            # A refusal stays the reason: the reader closes the socket itself on a message over the limit, so a send that
            # races it can fail as if the engine had closed its end (#1350).
            self._refused = self._refused or refused
            self._lock.notify_all()

    def _read_loop(self) -> None:
        try:
            while True:
                message = json.loads(self.ws.recv_text())
                # Anything else would end this thread on a TypeError or an AttributeError below, with the connection
                # not marked dropped and its commands waiting for their own timeout (#1358). The reason says nothing of
                # the message: it reaches the callers' errors.
                if not isinstance(message, dict):
                    raise ValueError("a message that is not a JSON object")
                kind = message.get("type")
                if kind == "event" and not isinstance(message.get("method", ""), str):
                    raise ValueError("an event whose method is not a string")
                # Nor what the waits and the callers read (#1384): kept, it failed later in the caller's thread, outside
                # BidiError, or was returned as is, and a `"result": null` read as the `until` event that came first.
                # Absent stays allowed, as {} and "" below.
                if kind == "event" and not isinstance(message.get("params", {}), dict):
                    raise ValueError("an event whose params are not an object")
                if kind == "error" and not all(isinstance(message.get(key, ""), str) for key in ("error", "message")):
                    raise ValueError("an error reply whose error or message is not a string")
                if kind == "success" and not isinstance(message.get("result", {}), dict):
                    raise ValueError("a success reply whose result is not an object")
                with self._lock:
                    if "id" in message and kind in ("success", "error"):
                        # Only for a command that still waits: one that stopped waiting (a timeout, a cancel, `until`)
                        # would never take it, and the connection would keep it until it closed (#765).
                        if isinstance(message["id"], int) and message["id"] in self._waiting:
                            self._results[message["id"]] = message
                    elif kind == "event":
                        method = message.get("method", "")
                        self._keep(method, message.get("params"))
                        handler = self._handlers.get(method)
                        if handler is not None:
                            self._handled.put((handler, message.get("params", {})))
                        elif method != "browsingContext.contextDestroyed":  # state only: kept out of `events` (#679)
                            self._seq += 1
                            self.events.append((self._seq, message))
                            del self.events[:-500]
                            self._keep_latest(method, message)
                    self._lock.notify_all()
        except (ConnectionClosed, OSError) as exc:  # the engine closed its end, or the socket failed
            self._disconnect(exc)
        except (WebSocketError, ValueError, RecursionError) as exc:
            # A frame or a text refused. ValueError: not JSON, not UTF-8, not an object, an event's method that is not a
            # string, a reply or an event of a shape the callers cannot use (#1384); RecursionError: JSON nested deeper
            # than the parser goes, which is not a ValueError (#1358).
            self._disconnect(exc, refused=True)
        self._handled.put(None)

    def _keep(self, method: str, params: object) -> None:
        """The dialog and download state, under the lock. An event of another shape changes nothing: an error here
        would end the reader with the connection not marked dropped (#1358)."""
        if not isinstance(params, dict):
            return
        context = params.get("context")
        if method == "browsingContext.userPromptOpened" and isinstance(context, str):
            self._dialogs.pop(context, None)  # the newest last, for the cap
            self._dialogs[context] = {"type": params.get("type"), "message": str(params.get("message", ""))[:500]}
            while len(self._dialogs) > self.DIALOGS:
                del self._dialogs[next(iter(self._dialogs))]
        elif method == "browsingContext.userPromptClosed" and isinstance(context, str):
            self._dialogs.pop(context, None)
        elif method == "browsingContext.contextDestroyed":
            # A closed tab's dialog goes, with those of its frames (its children, as far as the engine lists them).
            todo = [params]
            while todo:
                info = todo.pop()
                if not isinstance(info, dict):
                    continue
                if isinstance(info.get("context"), str):
                    self._dialogs.pop(info["context"], None)
                    self._latest.pop(info["context"], None)
                if isinstance(info.get("children"), list):
                    todo += info["children"]
        elif method == "browsingContext.downloadWillBegin" and isinstance(params.get("navigation"), (str, type(None))):
            self._downloads.append([params, None])
            del self._downloads[: -self.DOWNLOADS]
        elif method == "browsingContext.downloadEnd" and isinstance(navigation := params.get("navigation"), (str, type(None))):
            # The oldest download of that navigation still in progress: a navigation may be null, for more than one.
            for item in self._downloads:
                if item[0].get("navigation") == navigation and item[1] is None:
                    item[1] = params
                    break

    def _keep_latest(self, method: str, message: dict) -> None:
        """The seq of the newest event of this method for its tab, under the lock (#1400). One of another shape is left
        out."""
        params = message.get("params")
        if not isinstance(params, dict) or not isinstance(context := params.get("context"), str):
            return
        methods = self._latest.pop(context, {})  # the tab whose event is newest last, for the cap
        methods.pop(method, None)  # and so the method
        methods[method] = self._seq
        while len(methods) > self.WAIT_METHODS:
            del methods[next(iter(methods))]
        self._latest[context] = methods
        while len(self._latest) > self.WAIT_TABS:
            del self._latest[next(iter(self._latest))]

    def _seen(self, method: str, context: str, after: int) -> dict | None:
        """An event of this method for this tab after the mark `after`, under the lock: the first the last 500 events
        hold, or else, when the newest such event is after the mark but no longer among them, its method and tab only
        (#1400)."""
        for seq, event in self.events:
            params = event.get("params")
            if seq > after and event.get("method") == method and isinstance(params, dict) and params.get("context") == context:
                return event
        if self._latest.get(context, {}).get(method, 0) > after:
            return {"type": "event", "method": method, "params": {"context": context}}
        return None

    def open_dialog(self, context: str) -> dict | None:
        """The dialog open in this tab, if any: its type and message (the page's text, at most 500 characters)."""
        with self._lock:
            dialog = self._dialogs.get(context)
            return dict(dialog) if dialog is not None else None

    def downloads(self) -> list[tuple[dict, dict | None]]:
        """The downloads kept, oldest first: what downloadWillBegin said, and what downloadEnd said once it came."""
        with self._lock:
            return [(begun, ended) for begun, ended in self._downloads]

    def _handle_loop(self) -> None:
        while (item := self._handled.get()) is not None:
            handler, params = item
            with contextlib.suppress(Exception):  # a handler's failure must not stop the ones after it
                handler(params)

    def on(self, method: str, handler: Callable[[dict], None]) -> None:
        """Call `handler(params)` for each `method` event from now on, instead of keeping it in `events`."""
        with self._lock:
            self._handlers[method] = handler

    def command(self, method: str, params: dict, timeout: float = 30.0, cancel: threading.Event | None = None,
                until: tuple[str, str, int] | None = None) -> dict | None:  # fmt: skip
        """Send a command and wait for its result. `until=(event, context, mark)`: stop waiting (return None)
        if that event arrives first, e.g. a page dialog that holds the command until it is answered.

        `cancel`: the call's cancel. Set before the command is sent, the command is not sent (#831); set while it
        waits, the wait stops. Either way Cancelled. What a call does to take back its own refusal (the drop of the
        forms it was refused for) is sent without the call's cancel, so it still goes out (Bridge._forms_settle)."""
        command_id = next(self._ids)
        with self._lock:
            if self._closed:
                raise BidiError("disconnected", self._closed)
            if cancel is not None and cancel.is_set():
                raise Cancelled()  # a call already cancelled sends nothing more to the engine (#831)
            self._waiting.add(command_id)  # before the send: its result may come before the send returns
        try:
            try:
                self.ws.send_text(json.dumps({"id": command_id, "method": method, "params": params}))
            except OSError as exc:
                self._disconnect(exc)
                raise BidiError("disconnected", str(exc)) from exc
            deadline = time.monotonic() + timeout
            with self._lock:
                while command_id not in self._results:
                    if self._closed:
                        raise BidiError("disconnected", self._closed)
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    if until is not None and self._seen(*until) is not None:
                        return None
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise BidiError("timeout", f"{method} took longer than {timeout:.0f} s")
                    self._lock.wait(min(remaining, 0.2))
                message = self._results.pop(command_id)
        finally:
            with self._lock:  # it waits no more, whatever ended the wait: a later result is dropped (#765)
                self._waiting.discard(command_id)
                self._results.pop(command_id, None)
        # The reader let through only a string error and message, and a result that is an object (#1384), so None
        # stays what `until` alone returns. The error is capped too: it is the engine's code, and the activity
        # records it (`error:<code>`).
        if message["type"] == "error":
            raise BidiError(message.get("error", "unknown error")[:100], message.get("message", "")[:300])
        return message.get("result", {})

    def mark(self) -> int:
        """A position in the event stream; wait_event and `until` only see events after it."""
        with self._lock:
            return self._seq

    def wait_event(self, method: str, context: str, after: int, timeout: float,
                   cancel: threading.Event | None = None) -> dict | None:  # fmt: skip
        """Wait for an event of this method for this tab after the mark `after`, and return it (only its method and tab
        once the last 500 events no longer hold it); None at the timeout, the cancel or a dropped connection. However
        many events of other tabs came after it, it is seen (#1400); once those 500 no longer hold it, not if its tab
        was closed since or more than WAIT_TABS other tabs and frames had an event since (`_latest`)."""
        deadline = time.monotonic() + timeout
        with self._lock:
            while True:
                if (event := self._seen(method, context, after)) is not None:
                    return event
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._closed or (cancel is not None and cancel.is_set()):
                    return None
                self._lock.wait(min(remaining, 0.1))

    def close(self) -> None:
        try:
            self.command("session.end", {}, timeout=3)
        except BidiError:
            pass
        self.ws.close()


class Node(dict):
    """A node's {"sharedId", "localName"} handle: its own type, since a page's object can have the same keys.
    `node_type` is the DOM's nodeType (1 for an element), kept off the dict that tools show."""

    node_type: object = None


def deserialize(value: dict):
    """A BiDi RemoteValue as plain data; nodes become {"sharedId", "localName"} handles (Node).

    An object is a dict (its keys are property names, which BiDi sends as strings). A Map is a list of
    [key, value] pairs in the Map's order, whatever its keys: they can be of any type, and keys that read the
    same as text (1 and "1"; null and "None") would be one entry of a dict, the last value replacing the others
    (#789). A key is deserialized like any value, so null, undefined, NaN, Infinity and a BigInt too long for an
    int are all None there, in separate pairs."""
    kind = value.get("type")
    if kind in ("string", "boolean"):
        return value["value"]
    if kind == "number":
        v = value["value"]
        return None if isinstance(v, str) else v  # NaN, Infinity, -0 arrive as strings
    if kind in ("undefined", "null"):
        return None
    if kind == "bigint":
        try:
            return int(value["value"])
        except ValueError:  # past Python's limit on the digits of an int (4300); the page chooses them
            return None
    if kind in ("array", "set", "nodelist", "htmlcollection"):
        return [deserialize(v) for v in value.get("value", [])]
    if kind == "map":
        return [[key if isinstance(key, str) else deserialize(key), deserialize(item)] for key, item in value.get("value", [])]
    if kind == "object":
        out = {}
        for key, item in value.get("value", []):
            out[key if isinstance(key, str) else str(deserialize(key))] = deserialize(item)
        return out
    if kind == "node":
        node = Node(sharedId=value.get("sharedId"), localName=value.get("value", {}).get("localName"))
        node.node_type = value.get("value", {}).get("nodeType")
        return node
    return {"type": kind}


def script_result(result: dict) -> object:
    if result.get("type") == "exception":
        details = result.get("exceptionDetails", {})
        raise PageError(str(details.get("text", ""))[:300])
    return deserialize(result.get("result", {}))
