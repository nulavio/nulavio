"""tests/lib/engine_port.py: a test server's port is never one an engine listens on (#1411)."""

from __future__ import annotations

import errno
import http.server
import socket
import sys
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import engine_port


class Hello(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "5")
        self.end_headers()
        self.wfile.write(b"hello")

    def log_message(self, *_args):
        pass


def engine_listener(port: int = 0) -> socket.socket:
    """A listener bound the way the engine's Marionette and Remote Agent bind theirs (nsServerSocket: 127.0.0.1,
    SO_REUSEADDR)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    sock.listen()
    return sock


class EnginePortTest(unittest.TestCase):
    def serve(self, address: str = "127.0.0.2") -> engine_port.EngineSafeServer:
        server = engine_port.serve(address, Hello)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_it_serves(self):
        for address in ("127.0.0.2", "127.0.0.1"):
            server = self.serve(address)
            url = f"http://{address}:{server.server_address[1]}/"
            # Straight to the server: an http_proxy in the environment would otherwise take 127.0.0.2.
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=10) as response:
                self.assertEqual(response.read(), b"hello")

    def test_without_the_hold_an_engine_may_listen_on_the_same_port(self):
        # Why the helper exists: the kernel lets 127.0.0.1 have a port 127.0.0.2 serves on.
        # (A few draws, in case something else on this computer has one of them on 127.0.0.1.)
        shared = 0
        for _ in range(5):
            with http.server.ThreadingHTTPServer(("127.0.0.2", 0), Hello) as plain:
                try:
                    engine_listener(plain.server_address[1]).close()
                except OSError:
                    continue
                shared += 1
        self.assertGreater(shared, 0)

    def test_an_engine_that_starts_later_cannot_take_the_port(self):
        server = self.serve()
        port = server.server_address[1]
        with self.assertRaises(OSError) as raised:
            engine_listener(port)
        self.assertEqual(raised.exception.errno, errno.EADDRINUSE)
        # The hold ends with the server.
        server.shutdown()
        server.server_close()
        engine_listener(port).close()

    def test_a_port_an_engine_listens_on_is_drawn_again(self):
        engine = engine_listener()
        self.addCleanup(engine.close)
        taken = engine.getsockname()[1]
        start = engine_port._start
        asked: list[int] = []

        def first_draw_is_the_engines(address, handler, port):
            # The kernel's draw for 127.0.0.2, made to land on the engine's port once.
            asked.append(port)
            return start(address, handler, taken if len(asked) == 1 else port)

        with mock.patch.object(engine_port, "_start", first_draw_is_the_engines):
            server = self.serve()
        self.assertGreater(len(asked), 1)  # the engine's port was let go and another drawn
        self.assertNotEqual(server.server_address[1], taken)

    def test_it_gives_up_when_every_draw_is_taken(self):
        engine = engine_listener()
        self.addCleanup(engine.close)
        taken = engine.getsockname()[1]
        start = engine_port._start
        always_taken = mock.patch.object(engine_port, "_start", lambda address, handler, _: start(address, handler, taken))
        with always_taken, self.assertRaises(OSError) as raised:
            engine_port.serve("127.0.0.2", Hello, attempts=3)
        self.assertEqual(raised.exception.errno, errno.EADDRINUSE)
        self.assertIn("127.0.0.2", str(raised.exception))
        # Nothing it bound on the way is left behind.
        http.server.ThreadingHTTPServer(("127.0.0.2", taken), Hello).server_close()


if __name__ == "__main__":
    unittest.main()
