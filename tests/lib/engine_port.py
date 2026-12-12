"""A test server on a loopback address whose port no engine on this computer can listen on (#1411).

Since Firefox 161 the engine refuses to connect to any loopback address on a port where its own Marionette or Remote
Agent (WebDriver BiDi) listens, with NS_ERROR_PORT_ACCESS_NOT_ALLOWED: both call `Services.io.addBlockedLocalPort`
(`remote/marionette/server.sys.mjs`, `remote/components/RemoteAgent.sys.mjs`), and
`nsSocketTransport::InitiateSocket` compares the port only, for every address in 127.0.0.0/8. Those listeners bind
127.0.0.1 (or ::1 where localhost has no IPv4 address) at a port the kernel draws (`marionette.port` 0 in the harness,
`--remote-debugging-port=0` in an AI Workspace), and the kernel draws the same number for 127.0.0.2 or 127.0.0.3
whenever it likes: an address other than 127.0.0.1 does not conflict with it. Gecko's fixed list of banned ports
(`gBadPortList` in `netwerk/base/nsIOService.cpp`) ends at 10080, below Linux's ephemeral range (32768-60999), so it is
not what refused the port.

`serve` binds a ThreadingHTTPServer and holds the same port number on 127.0.0.1 and ::1 for as long as the server lives:
an engine that starts later cannot draw it, and a port an engine already listens on cannot be held, so it binds again.
A server on 127.0.0.1 needs none of this (the kernel never gives two listeners there the same port), and `serve` holds
only the addresses the server is not on.
"""

from __future__ import annotations

import errno
import http.server
import socket
import threading

# Where an engine's Marionette and Remote Agent listen (nsServerSocket's LoopbackOnly, IPv4 first).
ENGINE_LISTENS_ON = (("127.0.0.1", socket.AF_INET), ("::1", socket.AF_INET6))
ATTEMPTS = 50


class EngineSafeServer(http.server.ThreadingHTTPServer):
    """A ThreadingHTTPServer that also holds its port number on the addresses an engine listens on."""

    held: list[socket.socket]

    def server_close(self) -> None:
        super().server_close()
        for sock in getattr(self, "held", []):
            sock.close()
        self.held = []


def _hold(port: int, own: str) -> list[socket.socket] | None:
    """The port held on every engine address but `own`, or None when an engine (or anything else) has it there.

    Plain sockets, bound and never listening, without SO_REUSEADDR: the engine's listener sets SO_REUSEADDR, and Linux
    lets two sockets share an address and port only when both do."""
    held: list[socket.socket] = []
    for host, family in ENGINE_LISTENS_ON:
        if host == own:
            continue
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
        except OSError:  # no IPv6 on this computer: no engine listens on ::1 either
            continue
        try:
            sock.bind((host, port))
        except OSError as error:
            sock.close()
            if error.errno == errno.EADDRNOTAVAIL:  # ::1 is not configured on lo
                continue
            for other in held:
                other.close()
            return None
        held.append(sock)
    return held


def _start(address: str, handler, port: int) -> EngineSafeServer | None:
    server = EngineSafeServer((address, port), handler)
    held = _hold(server.server_address[1], address)
    if held is None:
        server.server_close()
        return None
    server.held = held
    return server


def serve(address: str, handler, attempts: int = ATTEMPTS) -> EngineSafeServer:
    """A server on `address` at a port the kernel draws, held from every engine's listeners, already serving.

    The caller closes it (`shutdown`, then `server_close`, which also lets the held port go)."""
    for _ in range(attempts):
        server = _start(address, handler, 0)
        if server is not None:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            return server
    raise OSError(errno.EADDRINUSE, f"no port on {address} that no engine listens on after {attempts} attempts")
