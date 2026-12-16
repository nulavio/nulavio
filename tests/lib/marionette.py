"""Minimal Marionette client (stdlib only) for Nulavio test automation.

Marionette is Gecko's built-in remote protocol. Nulavio only enables it for
*disposable test profiles*: the launcher refuses to start a user profile with
remote control flags (see launcher/nulavio_launcher/engine.py).

Wire format: every packet is ``<length>:<json>``. Commands are
``[0, id, name, params]`` and responses are ``[1, id, error, result]``.
"""

from __future__ import annotations

import base64
import json
import socket
import time
from typing import Any

ELEMENT_KEY = "element-6066-11e4-a52e-4f735466cecf"  # how WebDriver names an element in arguments and origins


class MarionetteError(RuntimeError):
    """Raised when Marionette returns an error object."""

    def __init__(self, error: dict[str, Any]):
        self.error = error
        super().__init__(f"{error.get('error')}: {error.get('message')}")


class Marionette:
    def __init__(self, port: int, host: str = "127.0.0.1", timeout: float = 60.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._next_id = 0
        self._buffer = b""
        self.handshake: dict[str, Any] = {}

    # -- transport -------------------------------------------------------
    def connect(self, retries: int = 60, delay: float = 0.5) -> Marionette:
        last: Exception | None = None
        for _ in range(retries):
            try:
                self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
                self.handshake = self._read_packet()
                return self
            except OSError as exc:  # server not up yet
                last = exc
                time.sleep(delay)
        raise ConnectionError(f"Marionette not reachable on {self.host}:{self.port}: {last}")

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None

    def _read_packet(self) -> Any:
        assert self._sock is not None
        while b":" not in self._buffer:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise ConnectionError("Marionette closed the connection")
            self._buffer += chunk
        length_raw, rest = self._buffer.split(b":", 1)
        length = int(length_raw)
        while len(rest) < length:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise ConnectionError("Marionette closed the connection")
            rest += chunk
        payload, self._buffer = rest[:length], rest[length:]
        return json.loads(payload)

    def send(self, name: str, params: dict[str, Any] | None = None) -> Any:
        assert self._sock is not None, "call connect() first"
        self._next_id += 1
        msg_id = self._next_id
        data = json.dumps([0, msg_id, name, params or {}]).encode()
        self._sock.sendall(str(len(data)).encode() + b":" + data)
        while True:
            packet = self._read_packet()
            if isinstance(packet, list) and packet[0] == 1 and packet[1] == msg_id:
                _, _, error, result = packet
                if error:
                    raise MarionetteError(error)
                return result

    # -- convenience -----------------------------------------------------
    def new_session(self, capabilities: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.send("WebDriver:NewSession", {"capabilities": capabilities or {}})

    def navigate(self, url: str) -> None:
        self.send("WebDriver:Navigate", {"url": url})

    def title(self) -> str:
        return self.send("WebDriver:GetTitle")["value"]

    def current_url(self) -> str:
        return self.send("WebDriver:GetCurrentURL")["value"]

    def set_context(self, context: str) -> None:
        self.send("Marionette:SetContext", {"value": context})

    def execute(self, script: str, args: list[Any] | None = None, sandbox: str | None = None) -> Any:
        params: dict[str, Any] = {"script": script, "args": args or []}
        if sandbox:
            params["sandbox"] = sandbox
        return self.send("WebDriver:ExecuteScript", params)["value"]

    def execute_async(self, script: str, args: list[Any] | None = None) -> Any:
        return self.send("WebDriver:ExecuteAsyncScript", {"script": script, "args": args or []})["value"]

    def chrome(self, script: str, args: list[Any] | None = None) -> Any:
        """Run privileged JS (needs MOZ_REMOTE_ALLOW_SYSTEM_ACCESS=1 in the engine's environment, test-only)."""
        self.set_context("chrome")
        try:
            return self.execute(script, args)
        finally:
            self.set_context("content")

    def new_tab(self) -> str:
        # Identify the new tab by diffing handles: Mozilla's official 158 build
        # was observed returning the *current* handle from NewWindow, and the
        # handle list can lag briefly behind the response.
        before = set(self.window_handles())
        reported = self.send("WebDriver:NewWindow", {"type": "tab", "focus": True}).get("handle")
        deadline = time.monotonic() + 10
        created: list[str] = []
        while time.monotonic() < deadline:
            created = [h for h in self.window_handles() if h not in before]
            if reported in created or len(created) == 1:
                break
            if len(created) > 1:
                break  # an extension opened its own tab at the same time
            time.sleep(0.2)
        if reported in created:
            return reported
        if len(created) == 1:
            return created[0]
        for handle in created:  # several new tabs: ours is the blank one
            self.switch_to(handle)
            if self.current_url() == "about:blank":
                return handle
        raise MarionetteError({"error": "no such window", "message": "could not identify the new tab"})

    def window_handles(self) -> list[str]:
        return self.send("WebDriver:GetWindowHandles")

    def switch_to(self, handle: str) -> None:
        # focus=False: Mozilla's official headless build was observed hanging on focus.
        self.send("WebDriver:SwitchToWindow", {"handle": handle, "focus": False})

    def find_element(self, css: str) -> str:
        """Id of the first element matching a CSS selector (current context)."""
        value = self.send("WebDriver:FindElement", {"using": "css selector", "value": css})["value"]
        return next(iter(value.values()))

    # The point WebDriver's pointer actions take for an element: the centre of the part of its first non-empty box
    # inside the viewport, in whole CSS pixels (the remote agent's dom.getInViewCentrePoint).
    IN_VIEW_CENTRE = """
      const rects = arguments[0].getClientRects();
      const r = [...rects].find(r => r.width > 0 && r.height > 0) ?? rects[0];
      if (!r) { return null; }
      const left = Math.max(0, Math.min(r.x, r.right)), right = Math.min(innerWidth, Math.max(r.x, r.right));
      const top = Math.max(0, Math.min(r.y, r.bottom)), bottom = Math.min(innerHeight, Math.max(r.y, r.bottom));
      return [Math.floor((left + right) / 2), Math.floor((top + bottom) / 2)];
    """
    # The system pointer onto that point of the selected tab's page (the engine's own warp, gdk_device_warp), and back to
    # the screen's centre once the page menu has closed, or when none began to open within RETURN_MS. Only in a headful
    # engine: a headless one has no system pointer, and on Wayland the engine cannot move it (it does nothing).
    PLACE_POINTER = """
      if (Services.env.get("MOZ_HEADLESS")) { return false; }
      const move = (x, y) => windowUtils.sendNativeMouseEvent(Math.floor(x), Math.floor(y),
        Ci.nsIDOMWindowUtils.NATIVE_MOUSE_MESSAGE_MOVE, 0, 0, document.documentElement);
      const browser = gBrowser.selectedBrowser, box = browser.getBoundingClientRect(), zoom = browser.fullZoom;
      const at = windowUtils.toScreenRect(box.left + arguments[0] * zoom, box.top + arguments[1] * zoom, 0, 0);
      const menu = document.getElementById("contentAreaContextMenu");
      window.nulavioTestPointerBack?.();  // an earlier click's return, still waiting
      let timer = 0;
      const opening = () => window.clearTimeout(timer);
      const back = () => {
        window.clearTimeout(timer);
        menu.removeEventListener("popupshowing", opening);
        menu.removeEventListener("popuphidden", back);
        window.nulavioTestPointerBack = null;
        move(screen.width * devicePixelRatio / 2, screen.height * devicePixelRatio / 2);
      };
      menu.addEventListener("popupshowing", opening, { once: true });
      menu.addEventListener("popuphidden", back, { once: true });
      timer = window.setTimeout(back, arguments[2]);
      window.nulavioTestPointerBack = back;
      move(at.x, at.y);
      return true;
    """
    RETURN_MS = 3000

    def place_pointer(self, element: str) -> None:
        """Put the system pointer where a pointer action on `element` lands, as a person's pointer is when they click,
        for the page menu that click opens.

        Marionette's actions are synthesized in the page and never move the system pointer. On an X server with no
        window manager (a bare Xvfb), the pointer stays where the server put it, the screen's centre, and the keyboard
        focus follows it: a menu the engine draws over that point takes the focus from the window, and the engine closes
        the menu at once, before it was ever shown (it rolls its menus up when its window loses the focus). Which menus
        that hit depended on their size and the screen's (#1559). With the pointer on the clicked point, a menu opens
        beside it, as on any desktop. Once that menu has closed, or when none began to open within RETURN_MS (a page
        that cancels it), the pointer goes back to the centre, where every other popup of the run was drawn without it:
        left on the page, it took the focus from the next panel drawn over that point. `element` must be in the page of
        the window's selected tab, not in a frame."""
        point = self.execute(self.IN_VIEW_CENTRE, [{ELEMENT_KEY: element}])
        if point is not None:
            self.chrome(self.PLACE_POINTER, [*point, self.RETURN_MS])

    def context_click(self, css: str) -> None:
        """A real right click on an element (trusted input: the page's context menu opens), with the system pointer on
        that point first (`place_pointer`)."""
        element = self.find_element(css)
        self.place_pointer(element)
        pointer = [
            {"type": "pointerMove", "origin": {ELEMENT_KEY: element}, "x": 0, "y": 0},
            {"type": "pointerDown", "button": 2},
            {"type": "pointerUp", "button": 2},
        ]
        self.send(
            "WebDriver:PerformActions",
            {"actions": [{"type": "pointer", "id": "mouse", "parameters": {"pointerType": "mouse"}, "actions": pointer}]},
        )
        self.send("WebDriver:ReleaseActions")

    def menu_entries(self, id_suffix: str) -> list[str] | None:
        """Labels under a shown extension item of the open page menu (by id suffix), or None."""
        return self.chrome(
            "const m = document.getElementById('contentAreaContextMenu');"
            "const item = document.querySelector(`[id$='${arguments[0]}']`);"
            "if (m.state !== 'open' || !item || item.hidden) { return null; }"
            "return [...item.querySelectorAll('menuitem')].map(i => i.getAttribute('label'));",
            [id_suffix],
        )

    def menu_open(self) -> bool:
        return self.chrome("return document.getElementById('contentAreaContextMenu').state;") == "open"

    def close_menu(self) -> None:
        self.chrome("document.getElementById('contentAreaContextMenu').hidePopup();")

    def install_addon(self, path: str, temporary: bool = False) -> str:
        return self.send("Addon:Install", {"path": path, "temporary": temporary})["value"]

    def screenshot_png(self, full: bool = False, element: str | None = None) -> bytes:
        params = {"full": full}
        if element:
            params["id"] = element
        return base64.b64decode(self.send("WebDriver:TakeScreenshot", params)["value"])

    def quit(self) -> None:
        try:
            self.send("Marionette:Quit", {"flags": ["eForceQuit"]})
        except (ConnectionError, OSError, MarionetteError):
            pass
        finally:
            self.close()
