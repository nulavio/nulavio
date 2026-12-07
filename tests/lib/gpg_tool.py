"""The one gate for the unit tests that drive the host's GnuPG (#1126).

The signing and release-script tests make throwaway keys and check signatures with `gpg` (some also with `gpgv`,
`gpgconf` or `gpg-connect-agent`). Where one of those is not on PATH such a test is skipped, as a missing optional
tool's tests are. With NULAVIO_REQUIRE_GPG=1, which CI's unit job sets, it fails instead: a runner image or container
without GnuPG must not turn these tests into silent skips (I12). tests/unit/test_gpg_tool.py checks that no unit test
looks for a GnuPG tool on its own.

Three forms, each deciding the same way:
- `@requires_gpg` on a class or a test method (`gpg` only), or `@requires_gpg("gpgconf", ...)` for more tools: decided
  when the module is imported; under the knob a class fails in setUpClass, a method fails when it runs, even with
  another skip or an expected failure under the gate (put the gate outermost);
- `require(test, "gpg-connect-agent", ...)` inside a test or a subTest, for a tool only one case needs.

A test that makes a GnuPG home takes the folder around it from `gnupg_base()` (#1134): where there is no
/run/user/<uid> (a container, some CI runners), gpg-agent keeps its sockets in the home, and a long TMPDIR gives a socket
path it cannot start with. Where the code under test makes its own home with `tempfile`, `short_tempdir()` gives
that module the same choice of folder.
"""

from __future__ import annotations

import contextlib
import functools
import os
import shutil
import tempfile
import unittest
from unittest import mock

KNOB = "NULAVIO_REQUIRE_GPG"
# The GnuPG programs a unit test may need; tests/unit/test_gpg_tool.py bans looking any of them up outside this module.
TOOLS = ("gpg", "gpgv", "gpgconf", "gpg-connect-agent", "gpg-agent", "gpgsm")
# The longest of the sockets gpg-agent makes in its GnuPG home when there is no /run/user/<uid>, and the longest such
# path it starts with: 107 bytes fails ("no agent running"; GnuPG 2.4.9, measured in a user namespace with /run/user
# hidden), one less than a Unix socket's 108 with the final NUL (#1134).
AGENT_SOCKET = "S.gpg-agent.browser"
SOCKET_PATH_MAX = 106


def _known(tools: tuple[str, ...]) -> None:
    unknown = [tool for tool in tools if tool not in TOOLS]
    if unknown:
        raise ValueError(f"not a GnuPG tool this gate knows: {', '.join(map(repr, unknown))}")


def missing(*tools: str) -> list[str]:
    """`gpg` and the tools given, in that order, that are not on PATH."""
    _known(tools)
    return [tool for tool in dict.fromkeys(("gpg", *tools)) if not shutil.which(tool)]


def reason(lacking: list[str]) -> str:
    return f"needs {', '.join(lacking)} (CI sets {KNOB}=1)"


def refusal(lacking: list[str], what: str) -> str:
    return f"{KNOB}=1 but {', '.join(lacking)} not on PATH: {what} cannot run"


def require(test: unittest.TestCase, *tools: str) -> None:
    """Inside a test: go on where `gpg` and `tools` are on PATH, else skip it, or fail it under NULAVIO_REQUIRE_GPG=1."""
    lacking = missing(*tools)
    if not lacking:
        return
    if os.environ.get(KNOB) == "1":
        raise RuntimeError(refusal(lacking, test.id()))  # an error, never a skip
    test.skipTest(reason(lacking))


def _gate(target, tools: tuple[str, ...]):
    lacking = missing(*tools)
    if not lacking:
        return target
    if os.environ.get(KNOB) != "1":
        return unittest.skip(reason(lacking))(target)
    if isinstance(target, type):

        def refuse(klass) -> None:
            raise RuntimeError(refusal(lacking, klass.__qualname__))

        target.setUpClass = classmethod(refuse)  # an error for the class, never a skip
        # A skip stacked under this gate (`@requires_gpg` over `@skipIf(...)`) would keep unittest from calling
        # setUpClass at all: the missing GnuPG must fail the class even then. Over the gate, a skip still wins.
        target.__unittest_skip__ = False
        return target

    @functools.wraps(target)
    def refuse_test(self, *args, **kwargs) -> None:
        raise RuntimeError(refusal(lacking, target.__qualname__))

    # functools.wraps copied the markers of an inner skip or `@unittest.expectedFailure`: the refusal wins over both
    # (as above), and an expected failure must not absorb it as the failure it expected.
    refuse_test.__unittest_skip__ = False
    refuse_test.__unittest_expecting_failure__ = False
    return refuse_test


def requires_gpg(*tools):
    """Decorator for a TestCase class or a test method: run it where `gpg` (and each tool named) is on PATH, else skip
    it, or fail it under NULAVIO_REQUIRE_GPG=1. `@requires_gpg` needs `gpg`; `@requires_gpg("gpgconf")` both."""
    if len(tools) == 1 and not isinstance(tools[0], str):
        return _gate(tools[0], ())
    _known(tools)  # a misspelt tool fails at import, not as a skip
    return lambda target: _gate(target, tools)


def short_bases(tail: int) -> list[str]:
    """TMPDIR, then /tmp: those that leave room below them for `tail` bytes of an agent socket's path."""
    return [base for base in (tempfile.gettempdir(), "/tmp") if len(os.fsencode(base)) + tail <= SOCKET_PATH_MAX]


def socket_tail(prefix: str, home: str = "") -> int:
    """The bytes below a base folder to the deepest agent socket: in `home` (relative, "" for the folder itself) of a
    folder mkdtemp makes there with `prefix` (and its 8 random characters)."""
    return len(os.fsencode("/".join(["", f"{prefix}12345678", *filter(None, [home]), AGENT_SOCKET])))


def usable(base: str) -> bool:
    """A folder the tests can write in and run a file from: the folder around a GnuPG home often holds a stand-in or a
    shim the case runs (a /tmp mounted noexec would stop those where TMPDIR did not)."""
    try:
        return os.access(base, os.W_OK | os.X_OK) and not os.statvfs(base).f_flag & getattr(os, "ST_NOEXEC", 0)
    except OSError:
        return False


def gnupg_base(prefix: str, home: str = "") -> str | None:
    """The `dir` for a folder made with `prefix` that holds a GnuPG home at `home` below it (#1134): TMPDIR when it leaves
    room for the agent's socket path, else /tmp. None (TMPDIR, as before) where neither leaves room or is usable():
    then gpg says why, a failure and not a skip."""
    for base in short_bases(socket_tail(prefix, home)):
        if usable(base):
            return base
    return None


def short_tempdir(prefix: str, home: str = "") -> contextlib.AbstractContextManager:
    """For code under test that makes its own GnuPG home through `tempfile` (a folder with `prefix`, the home at `home`
    below it): the tempfile module's folder, while it is entered, is the one gnupg_base() chooses (#1134)."""
    base = gnupg_base(prefix, home)
    return mock.patch.object(tempfile, "tempdir", base) if base else contextlib.nullcontext()
