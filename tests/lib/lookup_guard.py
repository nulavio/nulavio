"""A unit test of the AI Bridge that looks a name up on this computer by accident fails (#1530).

#1518, #1522 and #1523 took real lookups of example.org out of tests/unit/test_ai_bridge.py and test_assistant.py by
hand; nothing failed on them. Such a lookup waits on this computer's resolver (up to tools.LOCAL_LOOKUP_TIMEOUT through
a Bridge), and one that fails makes the host local, so the test may pass through a refusal instead of the path it names.

A module that sets `load_tests = lookup_guard.load_tests` runs each of its tests with socket.getaddrinfo replaced: a
loopback name (localhost, *.localhost) or an address goes to the real one; any other name is not looked up, the call
fails as a name that does not resolve would, and the test fails naming itself and the name. A test that sets a lookup up
on purpose (mocks policy.socket.getaddrinfo, policy._resolves_locally or tools.Bridge._lookup) never reaches it. The
Bridge looks names up in a thread of its own, which is why the guard is per test and not per thread.
"""

from __future__ import annotations

import ipaddress
import socket
import threading
import unittest
from collections.abc import Iterator
from contextlib import AbstractContextManager
from unittest import mock


def stays_here(host: object) -> bool:
    """Whether getaddrinfo(host, …) stays on this computer without a resolver: no host, a loopback name, an address."""
    if host is None:
        return True
    if isinstance(host, bytes | bytearray):
        host = bytes(host).decode("ascii", "replace")
    name = str(host).lower().rstrip(".")
    if name in ("", "localhost") or name.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(name.strip("[]").partition("%")[0])  # an address is read, never looked up
    except ValueError:
        return False
    return True


def guard(test: unittest.TestCase) -> AbstractContextManager:
    """A patch of socket.getaddrinfo, for the length of `test`'s run, that fails `test` on a name outside loopback."""
    real = socket.getaddrinfo
    looked_up: list[str] = []
    lock = threading.Lock()

    def check() -> None:
        with lock:
            names = ", ".join(dict.fromkeys(looked_up))
        test.fail(
            f"{test.id()} looked up {names} on this computer: pin the lookup (tools.Bridge._lookup, "
            "policy._resolves_locally or policy.socket.getaddrinfo), as #1522 and #1528 did (#1530)"
        )

    def getaddrinfo(host, *args, **kwargs):
        if stays_here(host):
            return real(host, *args, **kwargs)
        with lock:
            if not looked_up:
                test.addCleanup(check)  # from any thread: cleanups added while they run are run too
            looked_up.append(repr(host))
        raise socket.gaierror(socket.EAI_NONAME, f"not looked up in a unit test (#1530): {host!r}")

    return mock.patch.object(socket, "getaddrinfo", getaddrinfo)


def _cases(tests: unittest.TestSuite) -> Iterator[unittest.TestCase]:
    for test in tests:
        if isinstance(test, unittest.TestSuite):
            yield from _cases(test)
        else:
            yield test


def load_tests(loader: unittest.TestLoader, tests: unittest.TestSuite, pattern: str | None) -> unittest.TestSuite:
    """unittest's load_tests protocol: every test the module holds runs under `guard`, whatever its class or setUp."""
    for test in _cases(tests):
        run = test.run

        def guarded(result=None, test=test, run=run):
            with guard(test):
                return run(result)

        test.run = guarded  # TestCase.__call__ calls self.run
    return tests
