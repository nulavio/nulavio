"""The package manager's own words reach the step's log when a release step's apt or dnf fails, and every call that
fetches from the network retries a passing network error (#1094 and #1102, after #1090).

On 2026-11-30 the runners could not reach the Ubuntu archive for about half an hour, and the rehearsal stopped with a
log that said only `make_deb: apt failed`. #1090 fixed make_deb.sh, sign_apt_repo.sh and check_published.sh's APT
check; this file covers the other release steps: check_deb.sh (apt), and the dnf calls of sign_repo.sh (both signers),
test_kms_signing.sh and build_nulavio.sh (branding) (#1094), then make_rpm.sh, check_rpm.sh (the package and what it
recommends), test_update_key.sh (its tools) and check_published.sh's dnf check (#1102), and last the install whose
refusal test_signed_repo.sh and test_kms_signing.sh check, which says why on stderr and adds no retry (#1102, (a)).

Each script that can run here runs for real, with a stand-in `podman` first on PATH. It runs the container's own
script on this machine, with a PATH that holds only a stand-in `apt-get` or `dnf` (failing the way the real one does
when the archive or the mirrors cannot be reached) and the few tools the failure path needs, so a script that carried
on past the failure would stop at its next command instead of touching this machine. A mount (`-v src:dst`) whose
source is in the test's own temporary folder is applied by rewriting `dst` to `src` in the script, quoted for where it
stands (the folder may hold a space); any other stays out of reach. check_deb.sh's second install (apparmor) runs
with the checks between the two installs cut out (they need the installed package), as does check_rpm.sh's install of
what the package recommends; check_published.sh's dnf check runs with its copy of the repository file into
/etc/yum.repos.d cut out, and stand-in `curl` and `sleep`. build_nulavio.sh fetches the Firefox source before its
container runs, so a text test covers its call. The two signing tests' `install_from` runs by itself, with its
repository file's setup cut out.

Mutations each test below must catch (rerun them after a change to the scripts):

  1. a package manager's output sent to /dev/null again, or the `tail`/`apt_said` of its log dropped from the failure
  2. `"${net[@]}"` (apt's Acquire::Retries and timeouts, dnf's retries= and timeout=) dropped from a call that fetches
  3. dnf's `retries=` set to 0 (which makes dnf try forever) or above 20, or a timeout above 60 s
  4. `(Reading database` dropped from `apt_said`'s filter (dpkg's database progress back in the failure output)
  5. the update's warnings (`update_warned`) dropped from check_deb.sh's apparmor failure, or taken after the
     package's install has added its own (ten of those leave no room for the update's)
  6. in this file's stand-ins: a mount not applied (the container PATH reaches the host's /opt/aws/bin), a mount's
     path inserted unquoted or quoted for the wrong context (a TMPDIR with a space splits it), a shebang that holds
     the interpreter's path, a tool linked by a relative path, a class fixture removed only by tearDownClass, the
     gpg-agent signer run without gpg-connect-agent or without gpgconf
  7. in this file's stand-ins (round 3): a stand-in `podman` that cannot run (a noexec TMPDIR) not turned into a
     failure, so the host's podman would run instead; the loader's variables (LD_LIBRARY_PATH) dropped from the container's
     environment; the spaced rerun's folder not kept short enough for gpg-agent's socket path
  8. (#1102) check_published.sh's dnf check: its excerpt of dnf's log dropped from the attempt's line, or dnf's output
     printed on success, where it would no longer be only the version
  9. (#1102, round 1) check_rpm.sh: what dnf said about the package it installed no longer replayed into the log
 10. (#1102, round 2) check_rpm.sh: dnf's stdout from the package's install replayed into the log when it worked, or
     left out of the failure's excerpt
 11. (#1102, round 2) in this file's stand-ins: a STUB_FAILS or STUB_CUT exported in the shell reaching the cases
 12. (#1102, round 3) EveryCallTest: dnf's stdout kept apart (`>"$dnf_out" 2>"$dnf_log"`) in a script other than
     check_rpm.sh, such as sign_repo.sh or make_rpm.sh; or check_rpm.sh's failure excerpt reduced to
     `tail -n 25 "$dnf_log"`, without its stdout
 13. (#1102, round 4) in this file's stand-ins: an exported shell function (`curl`, `sleep`), BASH_ENV, ENV or
     TAR_OPTIONS from the shell reaching the scripts the cases run; (#1134) a `podman` function, or a BASH_ENV that
     puts another podman first on PATH, running ahead of the stand-in
 14. (#1102, option (a)) test_signed_repo.sh or test_kms_signing.sh: the refusal's dnf output sent to /dev/null again,
     its tail dropped or printed on stdout (where it changes the "refused" result), its output printed when the
     install works, or a retry added to the install whose refusal is the check
 15. (#1102, option (a), round 1) the same two scripts: a log that cannot be made or opened counted as dnf's
     refusal (status 3 or "refused" without dnf running), a failed excerpt changing the refusal's status 3, or a
     caller taking any failure of the tampered install as the refusal
 16. (#1134) in this file's stand-ins: SignRepoTest's or TestKmsSigningTest's folder taken under a long TMPDIR that
     leaves no room for gpg-agent's socket path (the case fails before dnf where the sockets are in GNUPGHOME)
 17. (#1271) in this file's stand-ins: Stubs.env() no longer checking that PATH finds each stand-in first (a ':' in
     TMPDIR splits the stand-ins' entry, and the host's podman, curl and sleep would run), or no longer checking the
     jail's; or its message blaming a ':' in TMPDIR for a stand-in that cannot run
 18. (#1271) the stand-in podman splitting a mount at its first ':' instead of reading its target from the right
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "lib"))

import gpg_tool  # noqa: E402
from gpg_tool import AGENT_SOCKET, SOCKET_PATH_MAX, require, requires_gpg, short_bases  # noqa: E402

RELEASE = ROOT / "scripts" / "release"
PYTHON = sys.executable
UBUNTU = "registry.example.invalid/ubuntu:26.10@sha256:" + "0" * 64
FEDORA = "registry.example.invalid/fedora:44@sha256:" + "0" * 64
TIMED_OUT = "Could not connect to archive.ubuntu.com:80 (185.125.190.83), connection timed out"
# What dnf 5.4 says in the pinned Fedora 44 image with no network (podman run --network none, 2026-11-30).
NO_MIRRORS = (
    'Failed to download metadata (metalink: "https://mirrors.fedoraproject.org/metalink?repo=updates-released-f44'
    '&arch=x86_64") for repository "updates": Download failed: Curl error (6): Could not resolve hostname for '
    "https://mirrors.fedoraproject.org/metalink?repo=updates-released-f44&arch=x86_64 "
    "[Could not resolve host: mirrors.fedoraproject.org]"
)

# Runs the container's script (`bash -euc '<script>'`) here, with only the stand-ins and a few tools on PATH.
PODMAN = textwrap.dedent(
    r"""
    import json, os, re, shlex, subprocess, sys
    args = sys.argv[1:]
    with open(os.environ["STUB_LOG"], "a") as log:
        log.write(json.dumps(["podman", *args]) + "\n")
    if args[:1] != ["run"] or "-euc" not in args:
        sys.exit(3)
    body = args[args.index("-euc") + 1]

    def quoting(body):
        # The quotes around each character of the script: "" (none, also in a `$(...)`), "'" or '"'. A comment is
        # read as unquoted text; backquotes and `(` nested in a `$(...)` are not followed (the scripts have none).
        stack, marks, i = [""], [], 0
        while i < len(body):
            c, top, step = body[i], stack[-1], 1
            if top == "'":
                if c == "'":
                    stack.pop()
            elif c == "\\":
                step = 2
            elif body.startswith("$(", i):
                stack.append("$(")
                step = 2
            elif top == '"':
                if c == '"':
                    stack.pop()
            elif c in "'\"":
                stack.append(c)
            elif c == ")" and top == "$(":
                stack.pop()
            elif c == "#" and (i == 0 or body[i - 1] in " \t\n;"):
                step = (body.find("\n", i) + 1 or len(body) + 1) - i
            marks += ["" if top == "$(" else top] * step
            i += step
        return marks

    def quoted(path, state):
        # The path as the shell reads it where it stands: the test's folder may hold a space (TMPDIR="/a b").
        if state == '"':
            return re.sub(r'[\\$`"]', lambda m: "\\" + m.group(), path)
        return ("'" + shlex.quote(path) + "'") if state == "'" else shlex.quote(path)

    # A mount from the test's own folder is applied by rewriting its destination in the script, longest first.
    root = os.path.realpath(os.environ["STUB_ROOT"]) + os.sep
    # The host path may hold a ':' (#1271): the target is after the last one, once an optional :ro is dropped.
    mounts = [args[i + 1].removesuffix(":ro").rsplit(":", 1) for i, arg in enumerate(args[:-1]) if arg == "-v"]
    for src, dst in sorted(mounts, key=lambda mount: -len(mount[1])):
        if os.path.realpath(src).startswith(root):
            marks = quoting(body)
            body = re.sub(r"(?<![\w./-])" + re.escape(dst) + r"(?![\w.-])", lambda m: quoted(src, marks[m.start()]),
                          body)
    # STUB_CUT="<first line>|<last line>": the lines from the first up to, not including, the last are left out.
    if os.environ.get("STUB_CUT"):
        first, last = os.environ["STUB_CUT"].split("|")
        lines = body.split("\n")
        start = next((i for i, line in enumerate(lines) if first in line), None)
        end = next((i for i, line in enumerate(lines) if last in line and start is not None and i > start), None)
        if start is None or end is None:
            sys.exit("podman stub: STUB_CUT matches nothing in the script")
        body = "\n".join(lines[:start] + lines[end:])
    jail = os.environ["STUB_JAIL"]
    # The stand-ins run this Python, which may need the loader's variables to start (tests/lib/child_env.py, #833).
    sys.path.insert(0, os.environ["STUB_LIB"])
    from child_env import child_env
    env = child_env({"PATH": jail, "HOME": jail, "TMPDIR": jail, "LANG": "C.UTF-8",
                     "STUB_LOG": os.environ["STUB_LOG"], "STUB_FAILS": os.environ.get("STUB_FAILS", "")})
    for i, arg in enumerate(args[:-1]):  # podman -e NAME=value, or -e NAME (inherited)
        if arg == "-e":
            name, _, value = args[i + 1].partition("=")
            if value or args[i + 1].endswith("="):
                env[name] = value
            elif name in os.environ:
                env[name] = os.environ[name]
    done = subprocess.run(["/bin/bash", "-euc", body], env=env, cwd=jail, stdin=subprocess.DEVNULL, timeout=60,
                          check=False)
    sys.exit(done.returncode)
    """
).lstrip()

# apt-get in a container that cannot reach the Ubuntu archive (#1090), the way apt behaves:
# "archive": update cannot fetch the indexes, warns and exits 0, then the install cannot resolve the package's
# dependencies; "download": the indexes come, and a dependency's download times out after dpkg's progress lines;
# "apparmor": update warns as in "archive", the package installs from the indexes it has, apparmor cannot be found;
# "apparmor-warns": as "apparmor", and the package's install adds twelve warnings of its own.
APT = textwrap.dedent(
    """\
    import json, os, sys
    args = sys.argv[1:]
    with open(os.environ["STUB_LOG"], "a") as log:
        log.write(json.dumps(["apt-get", *args]) + "\\n")
    fails = os.environ.get("STUB_FAILS") or "archive"
    timed_out = "Could not connect to archive.ubuntu.com:80 (185.125.190.83), connection timed out"
    if "update" in args:
        if fails in ("archive", "apparmor", "apparmor-warns"):
            for suite in ("devel", "devel-updates", "devel-backports"):
                print(f"W: Failed to fetch http://archive.ubuntu.com/ubuntu/dists/{suite}/InRelease  {timed_out}",
                      file=sys.stderr)
            print("W: Some index files failed to download. They have been ignored, or old ones used instead.",
                  file=sys.stderr)
        sys.exit(0)
    if "install" in args:
        if fails in ("apparmor", "apparmor-warns"):
            if "apparmor" not in args:
                for n in range(12 if fails == "apparmor-warns" else 0):
                    print(f"W: Possible missing firmware /lib/firmware/module-{n}.bin for module nulavio", file=sys.stderr)
                print("Setting up nulavio (160.0-0.4) ...")
                sys.exit(0)
            print("E: Unable to locate package apparmor", file=sys.stderr)
            sys.exit(100)
        if fails == "archive":
            print(" nulavio : Depends: libgtk-3-0t64 but it is not installable")
            print("E: Unable to correct problems, you have held broken packages.", file=sys.stderr)
            sys.exit(100)
        for n in range(40):
            print(f"(Reading database ... {n * 2}%")
            print(f"(Reading database ... {4300 + n} files and directories currently installed.)")
            print(f"Setting up package-{n} (1.0-1) ...")
        print(f"E: Failed to fetch http://archive.ubuntu.com/ubuntu/pool/universe/f/ffmpeg/libavcodec61_7.1-1_amd64.deb"
              f"  {timed_out}", file=sys.stderr)
        sys.exit(100)
    sys.exit(3)
    """
)

# dnf in a container that cannot reach the Fedora mirrors: what dnf 5.4 prints, and its exit code.
# STUB_FAILS="after-local": the install of a local package (an argument ending in .rpm) succeeds, as it did before
# the mirrors went away, and any other fails; "nothing": every call succeeds, after a line of its own on each stream;
# "stdout-too": every call fails, after a line on stdout.
DNF = textwrap.dedent(
    f"""\
    import json, os, sys
    args = sys.argv[1:]
    with open(os.environ["STUB_LOG"], "a") as log:
        log.write(json.dumps(["dnf", *args]) + "\\n")
        log.write(json.dumps(["dnf-path", os.environ["PATH"]]) + "\\n")
    fails = os.environ.get("STUB_FAILS", "")
    if fails == "nothing" or (fails == "after-local" and any(arg.endswith(".rpm") for arg in args)):
        print("Installing: nulavio")
        print("warning: a line dnf prints on success", file=sys.stderr)
        sys.exit(0)
    if fails == "stdout-too":
        print("Problem: a line dnf prints on stdout when it fails")
    print({NO_MIRRORS!r}, file=sys.stderr)
    sys.exit(1)
    """
)

# rpm in the Fedora container, for what the scripts ask of it after a successful install.
RPM = textwrap.dedent(
    """\
    import json, os, sys
    args = sys.argv[1:]
    with open(os.environ["STUB_LOG"], "a") as log:
        log.write(json.dumps(["rpm", *args]) + "\\n")
    if "--recommends" in args:
        print("libavcodec-free\\nlibsodium\\ngocryptfs\\nfuse3")
        sys.exit(0)
    if "--qf" in args:
        print("160.0-0.4.fc44")
        sys.exit(0)
    sys.exit(3)
    """
)


PREFIX = "nv-pm-"
# Below a GnuPG fixture's Stubs folder: test_kms_signing.sh's work folder and its GNUPGHOME, the deepest of the homes
# (SignRepoTest's is the Stubs folder's gnupg).
GNUPG_TAIL = len(f"/{PREFIX}12345678/nulavio-kmstest-123456/gnupg/{AGENT_SOCKET}")
# Below the spaced rerun's folder: its "t mp", then a GnuPG fixture's.
SOCKET_TAIL = len(f"/{PREFIX}12345678/t mp") + GNUPG_TAIL


def short_temporary_folder() -> Path | None:
    """A new folder under TMPDIR if it leaves room for SOCKET_TAIL and can be written, else under /tmp."""
    for base in short_bases(SOCKET_TAIL):
        try:
            return Path(tempfile.mkdtemp(prefix=PREFIX, dir=base))
        except OSError:
            continue
    return None


def script(path: Path, body: str) -> None:
    """The stand-in at `path`: a shell script that runs `body`, kept beside it, with this Python (whose path can
    hold a space, which a `#!` line cannot)."""
    code = path.with_name(f"{path.name}.py")
    code.write_text(body)
    path.write_text(f'#!/bin/sh\nexec {shlex.quote(PYTHON)} -I {shlex.quote(str(code))} "$@"\n')
    path.chmod(0o755)


# What the host shell exports and would change the scripts under test (mutation 13): an exported function (`curl`,
# `sleep`, `podman`) runs ahead of the stand-ins on PATH, BASH_ENV and ENV run code before the script, and TAR_OPTIONS
# (--verbose) prints to stdout.
HOST_KNOBS = ("BASH_ENV", "ENV", "TAR_OPTIONS")


def host_environment() -> dict[str, str]:
    return {name: value for name, value in os.environ.items()
            if not name.startswith("BASH_FUNC_") and name not in HOST_KNOBS}  # fmt: skip


class Stubs:
    """`podman` first on PATH, and the container's PATH: a stand-in apt-get and dnf, and the tools a failure needs."""

    def __init__(self, base: str | None = None) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix=PREFIX, dir=base))  # short: gpg-agent's socket may lie below it
        try:
            self.bin = self.tmp / "bin"
            self.jail = self.tmp / "jail"
            self.bin.mkdir()
            self.jail.mkdir()
            script(self.bin / "podman", PODMAN)
            if not os.access(self.bin / "podman", os.X_OK):
                # A shell skips a file it cannot run and goes on along PATH: the scripts would reach the host's podman.
                # A failure, not a skip (I12): set TMPDIR to a folder that can run programs.
                raise RuntimeError("the temporary folder cannot run the stand-ins (mounted noexec?): set TMPDIR")
            script(self.jail / "apt-get", APT)
            script(self.jail / "dnf", DNF)
            for tool in ("mktemp", "grep", "tail"):
                # Absolute: a relative PATH entry gives a relative path, which the link would read from the jail.
                (self.jail / tool).symlink_to(os.path.abspath(shutil.which(tool)))
            self.log = self.tmp / "calls.log"
        except BaseException:
            self.close()
            raise

    def env(self, **extra: str) -> dict[str, str]:
        self.log.write_text("")
        env = {**host_environment(), "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "STUB_LOG": str(self.log),
               "STUB_JAIL": str(self.jail), "STUB_ROOT": str(self.tmp), "STUB_LIB": str(ROOT / "tests" / "lib"),
               "STUB_FAILS": "", "STUB_CUT": "",  # a mode exported in this shell is not the case's (mutation 11)
               **extra}  # fmt: skip
        self.check_found_first(env["PATH"])
        return env

    def check_found_first(self, path: str) -> None:
        """Each stand-in is what its PATH finds, before any script runs with it (#1271, as #1113 in
        test_release_script_protections.py): a TMPDIR holding ':' splits the folder's entry, and the scripts would reach
        the host's podman, curl and sleep instead. A failure, not a skip (I12). The jail's stand-ins are checked on the
        PATH the stand-in podman gives the container's script, the jail alone. Only stand-ins are checked (a script
        beside its .py, or a link to a tool): the jail is also the container's HOME and TMPDIR, and keeps what the
        scripts leave there."""
        for folder, search in ((self.bin, path), (self.jail, str(self.jail))):
            for tool in sorted(p.name for p in folder.iterdir() if p.is_symlink() or p.with_name(f"{p.name}.py").exists()):
                found = shutil.which(tool, path=search)
                if found == str(folder / tool):
                    continue
                if os.pathsep in str(folder):
                    why = f"TMPDIR holds a {os.pathsep!r}: set it to a folder without one"
                else:  # shutil.which passes over a file it cannot run
                    why = "the stand-in cannot run (no x bit, or TMPDIR on a noexec mount?)"
                raise RuntimeError(f"PATH does not find the stand-in {folder / tool} first (it finds {found}): {why}")

    def calls(self, tool: str) -> list[list[str]]:
        calls = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        return [call[1:] for call in calls if call[0] == tool]

    def close(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)


def gnupg_stubs() -> Stubs:
    """Stubs for a case whose gpg-agent keeps its sockets below their folder (#1134): under TMPDIR when it leaves room
    for GNUPG_TAIL, else under /tmp (a long TMPDIR gave a socket path gpg-agent cannot start with, where there is no
    /run/user/<uid>). Where neither can be written or run the stand-ins, under TMPDIR as before: then gpg says why."""
    for base in short_bases(GNUPG_TAIL):
        with contextlib.suppress(OSError, RuntimeError):  # not writable, or mounted noexec (Stubs refuses it)
            return Stubs(base)
    return Stubs()


def apt_options(args: list[str]) -> dict[str, str]:
    return dict(args[i + 1].split("=", 1) for i, arg in enumerate(args[:-1]) if arg == "-o")


def dnf_options(args: list[str]) -> dict[str, str]:
    return dict(arg.removeprefix("--setopt=").split("=", 1) for arg in args if arg.startswith("--setopt="))


class Retried(unittest.TestCase):
    def assert_apt_retried(self, args: list[str]) -> None:
        """apt retries a passing network error a few times, and each try gives up within a minute (#1090)."""
        options = apt_options(args)
        self.assertIn(options.get("Acquire::Retries"), ("2", "3", "4", "5"), args)
        for method in ("http", "https"):
            self.assertTrue(0 < int(options.get(f"Acquire::{method}::Timeout", "0")) <= 60, args)

    def assert_dnf_retried(self, args: list[str]) -> None:
        """dnf retries a bounded number of times (0 would be for ever), each try bounded by a timeout (#1094)."""
        options = dnf_options(args)
        self.assertTrue(0 < int(options.get("retries", "0")) <= 20, args)
        self.assertTrue(0 < int(options.get("timeout", "0")) <= 60, args)


class CheckDebTest(Retried):
    """check_deb.sh (the rehearsal's check-deb step): apt's own lines in check-deb.log when the install fails."""

    @classmethod
    def setUpClass(cls):
        cls.stubs = Stubs()
        cls.addClassCleanup(cls.stubs.close)  # also when the rest of this setup fails
        cls.deb = cls.stubs.tmp / "nulavio_160.0-0.4_amd64.deb"
        cls.deb.write_bytes(b"a .deb, as far as this check goes")

    def test_apt_failing_in_the_container_fails_the_check_with_its_own_lines(self):  # mutations 1 and 2
        cases = {
            "archive": [f"dists/devel/InRelease  {TIMED_OUT}", "E: Unable to correct problems, you have held broken",
                        "nulavio : Depends: libgtk-3-0t64 but it is not installable"],
            "download": [f"libavcodec61_7.1-1_amd64.deb  {TIMED_OUT}"],
        }  # fmt: skip
        for fails, said in cases.items():
            with self.subTest(fails=fails):
                env = self.stubs.env(NULAVIO_CHECK_DEB_IMAGE=UBUNTU, STUB_FAILS=fails)
                run = subprocess.run(["bash", str(RELEASE / "check_deb.sh"), str(self.deb)], env=env, capture_output=True,
                                     text=True, stdin=subprocess.DEVNULL, timeout=120, check=False)  # fmt: skip
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                # The step's log is stdout and stderr together (rehearse_release.sh's step); check_deb.sh writes stdout.
                self.assertIn("apt install failed:", run.stdout)
                for line in said:
                    self.assertIn(line, run.stdout)
                self.assertNotIn("Setting up package-", run.stdout)  # dpkg's progress, left out
                self.assertNotIn("(Reading database", run.stdout)  # mutation 4
                self.assertNotIn("installed:", run.stdout)  # stopped at the failure
                calls = self.stubs.calls("apt-get")
                self.assertEqual([next(a for a in call if a in ("update", "install")) for call in calls], ["update", "install"])
                for call in calls:
                    self.assert_apt_retried(call)

    def test_apparmor_failing_says_which_index_update_could_not_fetch(self):  # mutations 1, 2 and 5
        """apt-get update warns and exits 0; the package installs from the indexes it has; apparmor then cannot be
        found. The checks between the two installs need the installed package, so they are cut out here. In
        "apparmor-warns" the package's install adds twelve warnings of its own, which must not push out the update's."""
        for fails in ("apparmor", "apparmor-warns"):
            with self.subTest(fails=fails):
                env = self.stubs.env(NULAVIO_CHECK_DEB_IMAGE=UBUNTU, STUB_FAILS=fails,
                                     STUB_CUT='echo "installed: |install -y apparmor')  # fmt: skip
                run = subprocess.run(["bash", str(RELEASE / "check_deb.sh"), str(self.deb)], env=env,
                                     capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120,
                                     check=False)  # fmt: skip
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn("apt install apparmor failed:", run.stdout)
                self.assertIn(f"dists/devel/InRelease  {TIMED_OUT}", run.stdout)  # the update's warning, kept
                self.assertIn("E: Unable to locate package apparmor", run.stdout)
                self.assertNotIn("Setting up nulavio", run.stdout)
                calls = self.stubs.calls("apt-get")
                self.assertEqual([call[-1] for call in calls][1:], [str(self.deb.resolve()), "apparmor"])
                for call in calls:
                    self.assert_apt_retried(call)


# gpg-agent mode of sign_repo.sh also runs these (tests/lib/gpg_tool.py's require() skips or fails that case).
AGENT_TOOLS = ("gpg-connect-agent", "gpgconf")


@requires_gpg
class SignRepoTest(Retried):
    """sign_repo.sh, both signers: dnf's own lines in the step's log when the tools cannot be installed."""

    @classmethod
    def setUpClass(cls):
        cls.stubs = gnupg_stubs()  # its gnupg home holds the agent's sockets where there is no /run/user/<uid>
        cls.addClassCleanup(cls.stubs.close)  # also when the rest of this setup fails; runs last
        tmp = cls.stubs.tmp
        cls.home = tmp / "gnupg"
        cls.home.mkdir(mode=0o700)
        cls.addClassCleanup(cls.stop_agent)  # before the folder goes
        cls.aws = tmp / "aws"  # what sign_repo.sh mounts at /opt/aws (NULAVIO_TEST_AWS_DIR): no dnf in it
        (cls.aws / "bin").mkdir(parents=True)
        gpg = ["gpg", "--homedir", str(cls.home), "--batch", "--pinentry-mode", "loopback", "--passphrase", ""]
        subprocess.run([*gpg, "--quick-gen-key", "Throwaway <dnf@example.invalid>", "rsa2048", "sign", "never"],
                       capture_output=True, check=True)  # fmt: skip
        listing = subprocess.run([*gpg, "--with-colons", "--list-keys"], capture_output=True, text=True, check=True).stdout
        cls.fpr = next(line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:"))
        (tmp / "key.asc").write_bytes(subprocess.run([*gpg, "--armor", "--export"], capture_output=True, check=True).stdout)
        cls.packages = tmp / "packages"
        cls.packages.mkdir()
        (cls.packages / "nulavio-160.0-0.4.fc44.x86_64.rpm").write_bytes(b"an rpm, as far as this check goes")

    @classmethod
    def stop_agent(cls):
        # Run by name, not looked up with shutil.which: a test that hides gpgconf from it still stops the agent its key
        # generation started.
        # Missing, or there but not executable (then shutil.which skips it too). Any other failure to start it (the
        # host's process limit, say) leaves the agent running and reaches unittest, as on main (#1138, round 3).
        with contextlib.suppress(FileNotFoundError, PermissionError):
            subprocess.run(["gpgconf", "--homedir", str(cls.home), "--kill", "gpg-agent"], capture_output=True,
                           check=False)  # fmt: skip

    def test_dnf_failing_in_the_container_fails_the_step_with_its_own_lines(self):  # mutations 1, 2 and 3
        signers = {
            "KMS": {"NULAVIO_KMS_KEY_ID": "alias/test", "NULAVIO_PUBLIC_KEY": str(self.stubs.tmp / "key.asc"),
                    "NULAVIO_TEST_AWS_DIR": str(self.aws)},
            "gpg-agent": {"GNUPGHOME": str(self.home)},
        }  # fmt: skip
        for signer, extra in signers.items():
            with self.subTest(signer=signer):
                if signer == "gpg-agent":
                    require(self, *AGENT_TOOLS)
                env = self.stubs.env(**extra)
                for name in ("NULAVIO_RELEASE_MANIFEST", *(() if signer == "KMS" else ("NULAVIO_KMS_KEY_ID",))):
                    env.pop(name, None)
                out = self.stubs.tmp / f"repo-{signer}"
                command = ["bash", str(RELEASE / "sign_repo.sh"), str(self.packages), str(out), self.fpr]
                run = subprocess.run(command, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120,
                                     check=False)  # fmt: skip
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn("sign_repo: dnf failed:", run.stderr)
                self.assertIn(NO_MIRRORS, run.stderr)
                self.assertNotIn("signed repository", run.stdout)
                self.assertEqual(list(out.iterdir()), [])
                calls = self.stubs.calls("dnf")
                self.assertEqual(len(calls), 1, calls)
                self.assertIn("install", calls[0])
                self.assert_dnf_retried(calls[0])
                # The stand-in dnf ran, and nothing else could have: the container PATH is the test's own folders.
                [[path]] = self.stubs.calls("dnf-path")
                root = self.stubs.tmp.resolve()
                for entry in path.split(":"):
                    self.assertTrue(Path(entry).resolve().is_relative_to(root), path)


@requires_gpg("gpgconf")
class TestKmsSigningTest(Retried):
    """test_kms_signing.sh (the rehearsal's kms-signing step): dnf's own lines when rpm-build cannot be installed."""

    def test_dnf_failing_in_the_container_fails_the_step_with_its_own_lines(self):  # mutations 1, 2 and 3
        stubs = gnupg_stubs()  # test_kms_signing.sh's GNUPGHOME lies below it (GNUPG_TAIL)
        self.addCleanup(stubs.close)
        env = stubs.env(TMPDIR=str(stubs.tmp))
        env.pop("GNUPGHOME", None)
        run = subprocess.run(["bash", str(RELEASE / "test_kms_signing.sh")], env=env, capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=300, check=False)  # fmt: skip
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("test_kms_signing: dnf failed:", run.stderr)
        self.assertIn(NO_MIRRORS, run.stderr)
        calls = stubs.calls("dnf")
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("rpm-build", calls[0])
        self.assert_dnf_retried(calls[0])
        self.assertEqual(len(stubs.calls("podman")), 1)  # sign_repo.sh never ran
        self.assertEqual(list(stubs.tmp.glob("nulavio-kmstest-*")), [])  # its trap cleaned up


# rpm -K and rpmkeys --checksig in the Fedora container, for a package dnf installed: its signatures are good.
CHECKSIG = textwrap.dedent(
    """\
    import json, os, sys
    with open(os.environ["STUB_LOG"], "a") as log:
        log.write(json.dumps(["checksig", *sys.argv[1:]]) + "\\n")
    print("/repo/x86_64/nulavio-160.0-0.4.fc44.x86_64.rpm: digests signatures OK")
    """
)


class RefusalReasonTest(Retried):
    """test_signed_repo.sh and test_kms_signing.sh: the install whose refusal each one checks says why on stderr, and
    its result stays the same (#1102, option (a)). `install_from` runs by itself, with its copy or write of the
    repository file into /etc/yum.repos.d cut out (it would write to this machine's)."""

    # Each script: what it says before dnf's lines, the line of its install that names the repository file, and what
    # its install prints when dnf installs the package and its signatures check.
    SCRIPTS = (
        ("test_signed_repo.sh", "test_signed_repo: dnf refused:", "/etc/yum.repos.d/", "installed with verified signatures"),
        ("test_kms_signing.sh", "test_kms_signing: dnf refused:", '"[kms-test]"', "installed"),
    )  # fmt: skip

    @classmethod
    def setUpClass(cls):
        cls.stubs = Stubs()
        cls.addClassCleanup(cls.stubs.close)  # also when the rest of this setup fails
        script(cls.stubs.jail / "rpm", CHECKSIG)
        (cls.stubs.jail / "rpmkeys").symlink_to(cls.stubs.jail / "rpm")
        (cls.stubs.tmp / "repo").mkdir()
        (cls.stubs.tmp / "nulavio.repo").write_text("[nulavio]\n")

    def install_from(self, name: str, repo_line: str, **extra: str) -> subprocess.CompletedProcess:
        text = (RELEASE / name).read_text(encoding="utf-8")
        function = re.search(r"^install_from\(\) \{\n.*?^\}$", text, re.MULTILINE | re.DOTALL)
        self.assertTrue(function, name)
        env = self.stubs.env(STUB_CUT=f"{repo_line}|dnf", **extra)
        # The function in a script file of its own, run by path with its arguments: no eval (I4).
        driver = self.stubs.tmp / f"drive-{name}"
        driver.write_text(f'set -euo pipefail\nimage=$1\nwork=$2\n{function.group()}\ninstall_from "$work/repo"\n')
        return subprocess.run(["bash", str(driver), FEDORA, str(self.stubs.tmp)], env=env, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=60, check=False)  # fmt: skip

    def broken(self, tool: str, body: str = "import sys\nsys.exit(1)\n") -> None:
        """The jail's `tool` replaced by `body` until the test ends; by default it fails (a full disk, a read error)."""
        link = self.stubs.jail / tool
        real = os.readlink(link)

        def restore() -> None:  # registered first: a failure while replacing it still puts the real tool back
            link.unlink(missing_ok=True)
            link.symlink_to(real)

        self.addCleanup(restore)
        link.unlink()
        script(link, body)

    def test_a_refusal_says_why_on_stderr_and_stays_refused(self):  # mutation 14
        for name, said, repo_line, _ in self.SCRIPTS:
            with self.subTest(script=name):
                run = self.install_from(name, repo_line)
                self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
                self.assertEqual(run.stdout, "refused\n")  # what the scripts compare, unchanged
                self.assertIn(f"{said}\n{NO_MIRRORS}\n", run.stderr)
                calls = self.stubs.calls("dnf")
                self.assertEqual(len(calls), 1, calls)
                self.assertIn("install", calls[0])
                self.assertEqual(dnf_options(calls[0]), {})  # no retry: the refusal is what the test checks
                self.assertEqual(self.stubs.calls("checksig"), [])  # nothing past the refusal ran
                assert_only_stand_ins(self, self.stubs)

    def test_a_log_that_cannot_be_made_or_opened_is_no_refusal(self):  # mutation 15
        for case, body in (("mktemp fails", "import sys\nsys.exit(1)\n"),
                           ("the log cannot be opened", f"print({str(self.stubs.tmp / 'missing' / 'log')!r})\n")):  # fmt: skip
            self.broken("mktemp", body)
            for name, said, repo_line, _ in self.SCRIPTS:
                with self.subTest(case, script=name):
                    run = self.install_from(name, repo_line)
                    self.assertNotIn(run.returncode, (0, 3), run.stdout + run.stderr)
                    self.assertEqual(run.stdout, "")  # never "refused"
                    self.assertNotIn(said, run.stderr)
                    self.assertEqual(self.stubs.calls("dnf"), [])
            self.doCleanups()

    def test_a_refusal_whose_excerpt_fails_stays_refused(self):  # mutation 15
        self.broken("tail")
        for name, said, repo_line, _ in self.SCRIPTS:
            with self.subTest(script=name):
                run = self.install_from(name, repo_line)
                self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
                self.assertEqual(run.stdout, "refused\n")
                self.assertIn(said, run.stderr)

    def test_the_callers_take_only_status_3_as_dnf_refusing(self):  # mutation 15
        signed = (RELEASE / "test_signed_repo.sh").read_text(encoding="utf-8")
        self.assertIn('install_from "$work/tampered" || status=$?', signed)
        self.assertIn("elif ((status != 3)); then", signed)
        kms = (RELEASE / "test_kms_signing.sh").read_text(encoding="utf-8")
        self.assertIn('result=$(install_from "$work/tampered") || status=$?', kms)
        self.assertIn("[[ $result == refused && $status == 3 ]]", kms)

    def test_an_install_prints_only_its_result(self):  # mutation 14
        for name, said, repo_line, installed in self.SCRIPTS:
            with self.subTest(script=name):
                run = self.install_from(name, repo_line, STUB_FAILS="nothing")
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertEqual(run.stdout, f"{installed}\n")
                self.assertNotIn(said, run.stderr)
                self.assertNotIn("a line dnf prints on success", run.stderr)
                self.assertEqual(len(self.stubs.calls("dnf")), 1)
                self.assertEqual(len(self.stubs.calls("checksig")), 1)


def assert_only_stand_ins(test: unittest.TestCase, stubs: Stubs) -> None:
    """The stand-in dnf ran, and nothing else could have: the container PATH is the test's own folders."""
    paths = stubs.calls("dnf-path")
    test.assertTrue(paths)
    root = stubs.tmp.resolve()
    for [path] in paths:
        for entry in path.split(":"):
            test.assertTrue(Path(entry).resolve().is_relative_to(root), path)


class MakeRpmTest(Retried):
    """make_rpm.sh (the rehearsal's rpm step): dnf's own lines in the step's log when rpm-build cannot be installed."""

    def test_dnf_failing_in_the_container_fails_the_step_with_its_own_lines(self):  # mutations 1, 2 and 3
        stubs = Stubs()
        self.addCleanup(stubs.close)
        tree = stubs.tmp / "install" / "nulavio"  # a tree as complete as make_rpm.sh asks
        (tree / "nulavio-tools").mkdir(parents=True)
        (tree / "distribution").mkdir()
        (tree / "distribution" / "policies.json").write_text("{}")
        (tree / "application.ini").write_text("[App]\nVersion=160.0\n")
        (tree / "nulavio").write_text("#!/bin/sh\n")
        (tree / "nulavio").chmod(0o755)
        out = stubs.tmp / "packages"
        env = stubs.env(TMPDIR=str(stubs.tmp), NULAVIO_INSTALL_DIR=str(tree), NULAVIO_RELEASE="0.4")
        run = subprocess.run(["bash", str(RELEASE / "make_rpm.sh"), str(out)], env=env, capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=120, check=False)  # fmt: skip
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("make_rpm: dnf failed:", run.stderr)
        self.assertIn(NO_MIRRORS, run.stderr)
        self.assertEqual(run.stdout, "")  # no package listed
        calls = stubs.calls("dnf")
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("rpm-build", calls[0])
        self.assert_dnf_retried(calls[0])
        assert_only_stand_ins(self, stubs)
        self.assertEqual(list(stubs.tmp.glob("nulavio-rpm-*")), [])  # its trap cleaned up


class CheckRpmTest(Retried):
    """check_rpm.sh (the rehearsal's check-rpm step): dnf's own lines in check-rpm.log when the package, or what it
    recommends, cannot be installed."""

    @classmethod
    def setUpClass(cls):
        cls.stubs = Stubs()
        cls.addClassCleanup(cls.stubs.close)  # also when the rest of this setup fails
        script(cls.stubs.jail / "rpm", RPM)  # this class's own jail: the recommends install reads them
        for tool in ("xargs", "cat"):  # the recommends install; the replay of what an install that worked said
            (cls.stubs.jail / tool).symlink_to(os.path.abspath(shutil.which(tool)))
        cls.rpm = cls.stubs.tmp / "nulavio-160.0-0.4.fc44.x86_64.rpm"
        cls.rpm.write_bytes(b"an rpm, as far as this check goes")

    def check(self, **extra: str) -> subprocess.CompletedProcess:
        env = self.stubs.env(NULAVIO_CHECK_IMAGE=FEDORA, **extra)
        return subprocess.run(["bash", str(RELEASE / "check_rpm.sh"), str(self.rpm)], env=env, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=120, check=False)  # fmt: skip

    def test_the_package_failing_to_install_fails_the_check_with_dnfs_own_lines(self):  # mutations 1, 2, 3 and 10
        run = self.check(STUB_FAILS="stdout-too")
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        # The step's log is stdout and stderr together (rehearse_release.sh's step); check_rpm.sh writes stdout.
        self.assertIn("the package could not be installed with dnf:", run.stdout)
        self.assertIn("Problem: a line dnf prints on stdout when it fails", run.stdout)  # both of dnf's streams
        self.assertIn(NO_MIRRORS, run.stdout)
        self.assertNotIn("installed:", run.stdout)  # stopped at the failure
        calls = self.stubs.calls("dnf")
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(calls[0][-1], str(self.rpm.resolve()))
        self.assert_dnf_retried(calls[0])
        assert_only_stand_ins(self, self.stubs)

    def test_what_the_package_recommends_failing_to_install_fails_with_dnfs_own_lines(self):  # mutations 1, 2 and 3
        """The package installs; then the mirrors cannot be reached for what it recommends. The line between the two
        installs needs the installed package, so it is cut out here."""
        run = self.check(STUB_FAILS="after-local", STUB_CUT='echo "installed: |rpm -q --recommends')
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("a package nulavio recommends could not be installed:", run.stdout)
        self.assertIn(NO_MIRRORS, run.stdout)
        self.assertNotIn("codec library:", run.stdout)  # stopped at the failure
        calls = self.stubs.calls("dnf")
        self.assertEqual(len(calls), 2, calls)
        self.assertEqual(calls[0][-1], str(self.rpm.resolve()))
        for name in ("libavcodec-free", "libsodium", "gocryptfs", "fuse3", "--setopt=install_weak_deps=False"):
            self.assertIn(name, calls[1])
        for call in calls:
            self.assert_dnf_retried(call)
        assert_only_stand_ins(self, self.stubs)

    def test_what_dnf_says_about_a_package_it_installed_stays_in_the_log(self):  # mutations 9 and 10
        """A warning from an install that worked reaches the step's log, as before #1102, before the next install
        (which here fails, and reuses dnf's log file)."""
        run = self.check(STUB_FAILS="after-local", STUB_CUT='echo "installed: |rpm -q --recommends')
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(run.stderr.count("warning: a line dnf prints on success"), 1, run.stdout + run.stderr)
        self.assertNotIn("Installing: nulavio", run.stdout + run.stderr)  # its stdout stays out, as before #1102
        self.assertIn("a package nulavio recommends could not be installed:", run.stdout)

    def test_a_stub_mode_exported_in_this_shell_changes_nothing(self):  # mutation 11
        """STUB_FAILS or STUB_CUT exported by whoever runs the tests: the cases still see dnf fail as they ask."""
        with mock.patch.dict(os.environ, {"STUB_FAILS": "nothing", "STUB_CUT": "no such line|nor this one"}):
            run = self.check()
        self.assertIn("the package could not be installed with dnf:", run.stdout, run.stdout + run.stderr)
        self.assertIn(NO_MIRRORS, run.stdout)


class TestUpdateKeyTest(Retried):
    """test_update_key.sh: dnf's own lines when the tools cannot be installed (the later installs are its subject)."""

    def test_dnf_failing_in_the_container_fails_the_test_with_its_own_lines(self):  # mutations 1, 2 and 3
        stubs = Stubs()
        self.addCleanup(stubs.close)
        run = subprocess.run(["bash", str(RELEASE / "test_update_key.sh")], env=stubs.env(), capture_output=True,
                             text=True, stdin=subprocess.DEVNULL, timeout=120, check=False)  # fmt: skip
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("FAIL: the tools could not be installed with dnf:", run.stderr)
        self.assertIn(NO_MIRRORS, run.stderr)
        self.assertNotIn("1. installed", run.stdout)
        calls = stubs.calls("dnf")
        self.assertEqual(len(calls), 1, calls)
        for name in ("rpm-build", "rpm-sign", "createrepo_c", "gnupg2"):
            self.assertIn(name, calls[0])
        self.assert_dnf_retried(calls[0])
        assert_only_stand_ins(self, stubs)


# check_published.sh fetches the published repository file (here the reviewed one; the APT source file cannot be
# fetched, so the APT check fails without a container) and waits a minute between attempts (here not at all).
CURL = textwrap.dedent(
    f"""\
    import json, os, shutil, sys
    with open(os.environ["STUB_LOG"], "a") as log:
        log.write(json.dumps(["curl", *sys.argv[1:]]) + "\\n")
    if not any(arg.endswith("/rpm/nulavio.repo") for arg in sys.argv):
        sys.exit(22)
    shutil.copy({str(ROOT / "site" / "rpm" / "nulavio.repo")!r}, sys.argv[sys.argv.index("-o") + 1])
    """
)
SLEEP = textwrap.dedent(
    """\
    import json, os, sys
    with open(os.environ["STUB_LOG"], "a") as log:
        log.write(json.dumps(["sleep", *sys.argv[1:]]) + "\\n")
    """
)


class CheckPublishedDnfTest(Retried):
    """check_published.sh's dnf check (the release's publish job): each attempt's line carries dnf's last lines."""

    VERSION = "160.0-0.4"
    REPO_URL = "https://nulavio.net/rpm/nulavio.repo"
    SOURCES_URL = "https://nulavio.net/apt/nulavio.sources"
    REPO = f"dnf ({REPO_URL})"

    @classmethod
    def setUpClass(cls):
        cls.stubs = Stubs()
        cls.addClassCleanup(cls.stubs.close)  # also when the rest of this setup fails
        script(cls.stubs.bin / "curl", CURL)
        script(cls.stubs.bin / "sleep", SLEEP)
        script(cls.stubs.jail / "rpm", RPM)

    def check(self, **extra: str) -> subprocess.CompletedProcess:
        # The copy into /etc/yum.repos.d is cut out: it would write to this machine's.
        # The published files' addresses are this test's, whatever this shell exports (the stand-in curl serves one).
        env = self.stubs.env(TMPDIR=str(self.stubs.tmp), STUB_CUT="/etc/yum.repos.d/nulavio.repo|install nulavio",
                             NULAVIO_REPO_FILE=self.REPO_URL, NULAVIO_SOURCES_FILE=self.SOURCES_URL, **extra)  # fmt: skip
        return subprocess.run(["bash", str(RELEASE / "check_published.sh"), self.VERSION], env=env, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=120, check=False)  # fmt: skip

    def test_unreachable_mirrors_fail_each_attempt_with_dnfs_own_lines(self):  # mutations 1, 2, 3 and 8
        run = self.check()
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        for attempt in (1, 10):
            self.assertIn(f"{self.REPO}, attempt {attempt}: dnf refused or failed: {NO_MIRRORS}", run.stderr)
        self.assertIn(f"the published {self.REPO} repository does not install {self.VERSION}", run.stderr)
        self.assertNotIn("installed nulavio", run.stdout)
        calls = self.stubs.calls("dnf")
        self.assertEqual(len(calls), 10, calls)
        for call in calls:
            self.assertEqual(call[-2:], ["install", "nulavio"])
            self.assertIn("--refresh", call)
            self.assert_dnf_retried(call)
        self.assertEqual(self.stubs.calls("sleep"), [["60"]] * 10)
        self.assertEqual(len(self.stubs.calls("podman")), 10)  # the APT check never ran
        assert_only_stand_ins(self, self.stubs)
        self.assertEqual(list(self.stubs.tmp.glob("tmp.*")), [])  # each copy of the repository file removed

    def test_an_install_prints_only_the_version(self):  # mutation 8
        """dnf's own lines stay in its log when it succeeds: the version is the whole answer the check compares."""
        run = self.check(STUB_FAILS="nothing")
        self.assertIn(f"check_published: {self.REPO} installed nulavio {self.VERSION}.fc44 with the signature checks on",
                      run.stdout)  # fmt: skip
        self.assertNotIn(f"{self.REPO}, attempt", run.stderr)
        self.assertNotIn("a line dnf prints on success", run.stdout + run.stderr)
        self.assertNotIn("Installing: nulavio", run.stdout + run.stderr)
        self.assertEqual(len(self.stubs.calls("dnf")), 1)
        # The APT source file is not fetched here, so the APT check, after the dnf one, fails.
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("the published APT", run.stderr)

    def test_a_staging_address_in_this_shell_changes_nothing(self):
        """A developer's shell may export a staging repository (NULAVIO_REPO_FILE): the check still reads the
        production one, which the stand-in curl serves and the expected lines name."""
        staging = {"NULAVIO_REPO_FILE": "https://staging.example.invalid/rpm/nulavio.repo",
                   "NULAVIO_SOURCES_FILE": "https://staging.example.invalid/apt/nulavio.sources"}  # fmt: skip
        with mock.patch.dict(os.environ, staging):
            run = self.check(STUB_FAILS="nothing")
        self.assertIn(f"check_published: {self.REPO} installed nulavio {self.VERSION}.fc44", run.stdout,
                      run.stdout + run.stderr)  # fmt: skip
        fetched = {call[-3] for call in self.stubs.calls("curl")}
        self.assertEqual(fetched, {self.REPO_URL, self.SOURCES_URL}, self.stubs.calls("curl"))


class EveryCallTest(Retried):
    """Also the calls the tests above cannot reach here: build_nulavio.sh's branding tools (after the Firefox source is
    fetched) and check_deb.sh's install of apparmor (after the package is installed)."""

    # Each file, with the fewest calls that fetch it holds.
    FILES = (("scripts/release/check_deb.sh", 3), ("scripts/release/sign_repo.sh", 2),
             ("scripts/release/test_kms_signing.sh", 1), ("scripts/build/build_nulavio.sh", 1),
             ("scripts/release/make_rpm.sh", 1), ("scripts/release/check_rpm.sh", 2),
             ("scripts/release/test_update_key.sh", 1), ("scripts/release/check_published.sh", 4))  # fmt: skip
    # Out of scope (#1094): the install whose refusal is what the test checks (it says why with no retry, which
    # RefusalReasonTest covers), and a removal from the local database.
    EXPECTED_REFUSAL = "--enablerepo=kms-test install nulavio-kms-test >&3 2>&3 || status=$?"
    # Out of scope (#1102): test_update_key.sh's installs after its tools, which are what it checks, and a line of its
    # output that names a manual dnf upgrade.
    NOT_CALLS = (
        ("scripts/release/test_update_key.sh", 'dnf -y -q install nulavio >/dev/null 2>&1 || fail "the first install failed"'),
        ("scripts/release/test_update_key.sh",
         'dnf -y -q --refresh upgrade nulavio >/dev/null 2>&1 || fail "the manual upgrade to key C failed"'),
        ("scripts/release/test_update_key.sh", 'echo "6. the administrator accepted key C in a manual dnf upgrade, then'),
    )  # fmt: skip

    def not_calls(self, path: str) -> list[str]:
        return [line for where, line in self.NOT_CALLS if where == path]

    def calls(self, path: str) -> list[tuple[str, str]]:
        """Each apt-get or dnf call that fetches, with the rest of its statement (its failure branch)."""
        lines = (ROOT / path).read_text(encoding="utf-8").splitlines()
        not_calls = self.not_calls(path)
        found = []
        for i, line in enumerate(lines):
            if line.lstrip().startswith("#") or self.EXPECTED_REFUSAL in line or "apt-get -qq remove" in line:
                continue
            if any(not_call in line for not_call in not_calls):
                continue
            for part in re.split(r"&&|\|\||;|\{\s", line):
                if re.search(r"\b(apt-get|dnf)\b", part) and re.search(r"\b(update|install|download|upgrade)\b", part):
                    statement = line
                    j = i
                    while statement.rstrip().endswith(("\\", "||")) and j + 1 < len(lines):
                        j += 1
                        statement += "\n" + lines[j]
                    found.append((part, statement))
        return found

    def test_every_call_that_fetches_is_retried_and_says_why_it_failed(self):  # mutations 1, 2 and 3
        for path, fewest in self.FILES:
            with self.subTest(path=path):
                text = (ROOT / path).read_text(encoding="utf-8")
                for not_call in self.not_calls(path):
                    self.assertEqual(text.count(not_call), 1, not_call)  # left out by name, and only that line
                calls = self.calls(path)
                self.assertGreaterEqual(len(calls), fewest, path)
                nets = re.findall(r"^\s*net=\(([^)]*)\)$", text, re.MULTILINE)
                self.assertTrue(nets, path)
                for net in nets:
                    words = net.split()
                    if "--setopt" in net:
                        self.assert_dnf_retried(words)
                    else:
                        self.assert_apt_retried(words)
                for part, statement in calls:
                    self.assertIn('"${net[@]}"', part, statement)
                    self.assertNotIn("/dev/null", statement, statement)
                    tool = "apt" if "apt-get" in part else "dnf"
                    if re.search(rf'>"\${tool}_out" 2>"\${tool}_log"', statement):
                        # Only check_rpm.sh's install of the package keeps dnf's stdout apart (#1102, round 2), and
                        # only with both files in the failure's excerpt.
                        self.assertEqual(path, "scripts/release/check_rpm.sh", statement)
                        self.assertRegex(statement, r'cat "\$dnf_out" "\$dnf_log" \| tail -n \d+', statement)
                        continue
                    self.assertIn(f'"${tool}_log" 2>&1', statement, statement)  # both streams in the log
                    said = re.search(r'apt_said \d+|tail -n \d+ "\$dnf_log"', statement)
                    self.assertTrue(said, statement)


class StandInsTest(unittest.TestCase):
    """The stand-ins above work on any developer's machine, and leave nothing behind (mutation 6)."""

    def test_the_host_shells_functions_and_knobs_do_not_reach_the_scripts(self):  # mutation 13
        """Review of #1139, round 3: an exported `curl` or `sleep` function would run ahead of the stand-ins (a real
        download, or a real wait), BASH_ENV runs code first, and TAR_OPTIONS=--verbose prints make_rpm.sh's archive."""
        tmp = Path(tempfile.mkdtemp(prefix=PREFIX))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "bash_env").write_text("echo 'BASH_ENV ran'\n", encoding="ascii")
        shell = {
            "BASH_FUNC_curl%%": "() {  echo 'the host curl ran' >&2; return 7\n}",
            "BASH_FUNC_sleep%%": "() {  echo 'the host sleep ran' >&2\n}",
            "BASH_ENV": str(tmp / "bash_env"),
            "TAR_OPTIONS": "--verbose",
        }
        cases = [
            MakeRpmTest("test_dnf_failing_in_the_container_fails_the_step_with_its_own_lines"),
            CheckPublishedDnfTest("test_unreachable_mirrors_fail_each_attempt_with_dnfs_own_lines"),
            CheckPublishedDnfTest("test_an_install_prints_only_the_version"),
        ]
        result = unittest.TestResult()
        with mock.patch.dict(os.environ, shell):
            unittest.TestSuite(cases).run(result)
        self.assertEqual((result.failures, result.errors), ([], []))
        self.assertEqual(result.testsRun, len(cases))

    def test_a_podman_of_the_host_shell_does_not_run_ahead_of_the_stand_in(self):  # mutation 13
        """#1134: `bash script.sh` reads BASH_ENV and imports the exported functions before the script runs, so a
        startup file that puts the host's folder first on PATH, or a `podman` function, would run the host's podman.
        ENV (read by an interactive sh only) is left out as well."""
        stubs = Stubs()
        self.addCleanup(stubs.close)
        host = stubs.tmp / "host"
        host.mkdir()
        script(host / "podman", "print('the host podman ran')\n")
        (stubs.tmp / "startup").write_text(f"PATH={shlex.quote(str(host))}:/usr/bin:/bin\n", encoding="utf-8")
        shell = {"BASH_ENV": str(stubs.tmp / "startup"), "ENV": str(stubs.tmp / "startup"),
                 "BASH_FUNC_podman%%": "() {  echo 'the host podman ran'\n}"}  # fmt: skip
        for name, value in shell.items():
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: value}):
                env = stubs.env()
                run = subprocess.run(["bash", "-c", "podman"], env=env, capture_output=True, text=True, timeout=30,
                                     check=False)  # fmt: skip
                self.assertNotIn("the host podman ran", run.stdout)
                self.assertFalse(name in env, f"{name} reaches the scripts")
                self.assertEqual(stubs.calls("podman"), [[]], run.stderr)  # the stand-in ran

    @requires_gpg("gpgconf")
    def test_the_gnupg_fixtures_leave_room_for_the_agent_socket_under_a_long_tmpdir(self):  # mutation 16
        """#1134: where gpg-agent keeps its sockets in its home (no /run/user/<uid>: a container, some CI runners), a
        longer socket path stops it, and the case fails before dnf is reached. Under a long TMPDIR, SignRepoTest's home
        and the TMPDIR TestKmsSigningTest gives test_kms_signing.sh (whose GnuPG home lies a level deeper) leave room."""
        long_base = Path(tempfile.mkdtemp(prefix=PREFIX)) / ("x" * 60)
        self.addCleanup(shutil.rmtree, long_base.parent, ignore_errors=True)
        long_base.mkdir()

        class SignRepo(SignRepoTest):
            pass

        self.addCleanup(SignRepo.doClassCleanups)  # also when an assertion below fails; a second call does nothing
        given = []
        real = subprocess.run

        def run(command, *args, **kwargs):
            if command[:2] == ["bash", str(RELEASE / "test_kms_signing.sh")]:
                given.append(kwargs["env"]["TMPDIR"])
            return real(command, *args, **kwargs)

        result = unittest.TestResult()
        with mock.patch.object(tempfile, "tempdir", str(long_base)), mock.patch.object(subprocess, "run", run):
            SignRepo.setUpClass()
            TestKmsSigningTest("test_dnf_failing_in_the_container_fails_the_step_with_its_own_lines").run(result)
        self.assertEqual((result.failures, result.errors), ([], []))
        for deepest in (f"{SignRepo.home}/{AGENT_SOCKET}", f"{given[0]}/nulavio-kmstest-123456/gnupg/{AGENT_SOCKET}"):
            self.assertLessEqual(len(os.fsencode(deepest)), SOCKET_PATH_MAX, deepest)

    def test_a_python_whose_path_holds_a_space_runs_the_stand_ins(self):
        tmp = Path(tempfile.mkdtemp(prefix=PREFIX))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        python = tmp / "a venv" / "python3"
        python.parent.mkdir()
        python.symlink_to(sys.executable)
        with mock.patch(f"{__name__}.PYTHON", str(python)):
            script(tmp / "stand-in", "import sys; print('ran', *sys.argv[1:])")
        run = subprocess.run([str(tmp / "stand-in"), "a b"], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual((run.returncode, run.stdout), (0, "ran a b\n"), run.stderr)

    def test_a_relative_path_entry_still_links_the_tools(self):
        """PATH=tools:...: shutil.which gives tools/tail, which the link must not read from the jail."""
        tmp = Path(tempfile.mkdtemp(prefix=PREFIX))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "tools").mkdir()
        real = shutil.which
        for tool in ("mktemp", "grep", "tail"):
            (tmp / "tools" / tool).symlink_to(os.path.abspath(real(tool)))  # before the chdir below
        here = os.getcwd()
        os.chdir(tmp)  # only while the stand-ins are made
        try:
            with mock.patch.object(shutil, "which", lambda name: f"tools/{name}"):
                stubs = Stubs()
        finally:
            os.chdir(here)
        self.addCleanup(stubs.close)
        for tool in ("mktemp", "grep", "tail"):
            self.assertTrue((stubs.jail / tool).exists(), tool)

    def test_a_class_setup_that_fails_leaves_no_fixture(self):
        class CheckDeb(CheckDebTest):
            pass

        self.addCleanup(CheckDeb.doClassCleanups)  # also when an assertion below fails; a second call does nothing
        with mock.patch.object(Path, "write_bytes", side_effect=OSError("disk full")), self.assertRaises(OSError):
            CheckDeb.setUpClass()
        CheckDeb.doClassCleanups()
        self.assertFalse(CheckDeb.stubs.tmp.exists())

    @requires_gpg("gpgconf")
    def test_a_signing_setup_that_fails_after_the_key_leaves_no_fixture_or_agent(self):
        class SignRepo(SignRepoTest):
            pass

        self.addCleanup(SignRepo.doClassCleanups)  # also when an assertion below fails; a second call does nothing
        real = subprocess.run

        def run(command, *args, **kwargs):
            if "--list-keys" in command:  # the key is made, its agent started: then the listing fails
                raise subprocess.CalledProcessError(2, command)
            return real(command, *args, **kwargs)

        with mock.patch.object(subprocess, "run", run), self.assertRaises(subprocess.CalledProcessError):
            SignRepo.setUpClass()
        socket = real(["gpgconf", "--homedir", str(SignRepo.home), "--list-dirs", "agent-socket"], capture_output=True,
                      text=True, check=True).stdout.strip()  # fmt: skip
        self.assertTrue(os.path.exists(socket), socket)  # the agent the key generation started
        SignRepo.doClassCleanups()
        self.assertFalse(SignRepo.stubs.tmp.exists())
        self.assertFalse(os.path.exists(socket), socket)

    def test_the_agent_cleanup_passes_over_a_gpgconf_that_cannot_run(self):
        """Review of #1138: shutil.which passes over a gpgconf without its execute bit, so require() skips the gpg-agent
        case; the class cleanup must not then fail on that file (PermissionError), as main's which-guarded one did not."""
        with tempfile.TemporaryDirectory() as tools:
            gpgconf = Path(tools) / "gpgconf"
            gpgconf.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
            gpgconf.chmod(0o644)

            class SignRepo(SignRepoTest):
                home = Path(tools)

            with mock.patch.dict(os.environ, {"PATH": tools}):
                self.assertIn("gpgconf", gpg_tool.missing("gpgconf"))  # the gate counts it as missing
                SignRepo.stop_agent()

    def test_the_agent_cleanup_still_reports_a_gpgconf_that_could_not_start(self):
        """Review of #1138, round 3: only a gpgconf that is missing or cannot run is passed over. Any other failure to
        start it (here the host's process limit, EAGAIN) leaves the agent running and reaches unittest, as on main."""

        class SignRepo(SignRepoTest):
            home = Path("/nonexistent")

        busy = BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
        with mock.patch.object(subprocess, "run", side_effect=busy), self.assertRaises(BlockingIOError):
            SignRepo.stop_agent()

    @requires_gpg
    def test_the_gpg_agent_signer_is_skipped_without_its_tools_or_fails_under_the_knob(self):
        """Each of the two hidden in turn; the reason also names the other when this machine lacks it. Under
        NULAVIO_REQUIRE_GPG=1 (CI) the same case is an error instead (#1126)."""
        real = shutil.which
        outside = {name: value for name, value in os.environ.items() if name != gpg_tool.KNOB}
        for hidden in ("gpg-connect-agent", "gpgconf"):  # not AGENT_TOOLS: a tool dropped from it must still be hidden
            lacking = [tool for tool in ("gpg-connect-agent", "gpgconf") if tool == hidden or not real(tool)]

            def which(name, path=None, hidden=hidden):  # Stubs.env() looks up its stand-ins on a PATH of its own
                return None if name == hidden else real(name, path=path)

            for knob in ({}, {gpg_tool.KNOB: "1"}):
                with self.subTest(hidden=hidden, knob=knob):
                    result = unittest.TestResult()
                    with mock.patch.dict(os.environ, outside | knob, clear=True), mock.patch.object(shutil, "which", which):
                        test = SignRepoTest("test_dnf_failing_in_the_container_fails_the_step_with_its_own_lines")
                        unittest.TestSuite([test]).run(result)
                    self.assertEqual(result.failures, [])
                    if knob:
                        self.assertEqual(result.skipped, [])
                        self.assertEqual(len(result.errors), 1, result.errors)
                        self.assertIn(f"{gpg_tool.KNOB}=1 but {', '.join(lacking)} not on PATH", result.errors[0][1])
                    else:
                        self.assertEqual(result.errors, [])
                        self.assertEqual([reason for _, reason in result.skipped], [gpg_tool.reason(lacking)])

    def test_a_folder_that_cannot_run_the_stand_ins_fails_rather_than_reach_the_host_podman(self):
        """A noexec TMPDIR, modelled by a stand-in left without its execute bit: a shell would skip it and run the
        next `podman` on PATH (here a sentinel), so the stand-ins are not made and the case fails, saying why."""
        tmp = Path(tempfile.mkdtemp(prefix=PREFIX))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        with mock.patch.object(Path, "chmod", lambda path, mode: None), mock.patch.object(tempfile, "tempdir", str(tmp)):
            try:
                stubs = Stubs()
            except RuntimeError as error:
                self.assertIn("cannot run the stand-ins", str(error))
                self.assertEqual(list(tmp.iterdir()), [])  # nothing left behind
                return
        self.addCleanup(stubs.close)
        host = tmp / "host"  # what the host's podman would be, later on PATH
        host.mkdir()
        (host / "podman").write_text(f"#!/bin/sh\ntouch {shlex.quote(str(tmp / 'host podman ran'))}\n")
        (host / "podman").chmod(0o755)
        env = {**stubs.env(), "PATH": f"{stubs.bin}:{host}:{os.environ['PATH']}"}
        subprocess.run(["bash", "-c", "podman run x bash -euc true"], env=env, capture_output=True, timeout=30,
                       check=False)  # fmt: skip
        self.assertFalse((tmp / "host podman ran").exists(), "the host's podman ran")
        self.fail("the stand-ins were made in a folder that cannot run them")

    @unittest.skipUnless(sys.platform.startswith("linux"), "models the Linux dynamic loader")
    def test_the_container_keeps_what_the_interpreter_needs_to_start(self):
        """A Python that starts only when LD_LIBRARY_PATH names its library folder (relocated or self-built): the
        stand-in apt-get, run inside the container's small environment, still starts (#833)."""
        tmp = Path(tempfile.mkdtemp(prefix=PREFIX))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        libs = tmp / "lib dir"
        libs.mkdir()
        python = tmp / "python"
        libs_q, python_q = shlex.quote(str(libs)), shlex.quote(PYTHON)
        python.write_text(
            f'#!/bin/sh\ncase ":${{LD_LIBRARY_PATH-}}:" in *:{libs_q}:*) exec {python_q} "$@" ;; esac\n'
            "echo 'error while loading shared libraries: libpython3.so' >&2\nexit 127\n"
        )
        python.chmod(0o755)
        with mock.patch(f"{__name__}.PYTHON", str(python)):
            stubs = Stubs()
        self.addCleanup(stubs.close)
        here = os.environ.get("LD_LIBRARY_PATH")
        env = stubs.env(LD_LIBRARY_PATH=f"{here}:{libs}" if here else str(libs))
        run = subprocess.run([str(stubs.bin / "podman"), "run", UBUNTU, "bash", "-euc", "apt-get update"], env=env,
                             capture_output=True, text=True, timeout=30, check=False)  # fmt: skip
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual([call[-1] for call in stubs.calls("apt-get")], ["update"])

    def test_the_spaced_rerun_leaves_room_for_the_agent_socket(self):
        """A long TMPDIR (/home/dev/work/tmp and longer): the rerun's folder moves to /tmp rather than give gpg-agent
        a socket path longer than a Unix socket can hold."""
        long_base = Path(tempfile.mkdtemp(prefix=PREFIX)) / ("x" * 60)
        self.addCleanup(shutil.rmtree, long_base.parent, ignore_errors=True)
        long_base.mkdir()
        with mock.patch.object(tempfile, "gettempdir", return_value=str(long_base)):
            folder = short_temporary_folder()
        self.assertIsNotNone(folder)
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.assertLessEqual(len(os.fsencode(str(folder.parent))) + SOCKET_TAIL, SOCKET_PATH_MAX, folder)
        deepest = f"{folder}/t mp/{PREFIX}12345678/nulavio-kmstest-123456/gnupg/S.gpg-agent.browser"
        self.assertLessEqual(len(os.fsencode(deepest)), SOCKET_PATH_MAX, deepest)

    def test_a_mount_is_applied_wherever_the_script_quotes_it(self):
        """The test's folder may hold a space, a quote or a `$` (TMPDIR="/a b"): the rewritten path stays one word."""
        stubs = Stubs()
        self.addCleanup(stubs.close)
        src = stubs.tmp / "a b'c$d\"e"
        src.mkdir()
        body = "# it's a comment over /m\nprintf '%s\\n' /m/1 \"/m/2\" '/m/3' \"$(printf %s /m/4)\"\n"
        run = subprocess.run([str(stubs.bin / "podman"), "run", "-v", f"{src}:/m:ro", UBUNTU, "bash", "-euc", body],
                             env=stubs.env(), capture_output=True, text=True, timeout=30, check=False)  # fmt: skip
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(), [f"{src}/{n}" for n in (1, 2, 3, 4)])

    def test_the_stand_in_podman_reads_a_mount_from_the_right(self):  # mutation 18
        # A host path may hold a ':' (#1271): the target is after the last one, once an optional :ro is dropped. Split at
        # the first, `cd /work` would stay the host's /work.
        stubs = Stubs()
        self.addCleanup(stubs.close)
        work, repo = stubs.tmp / "a:work", stubs.tmp / "b:c.repo"
        work.mkdir()
        repo.write_text("[nulavio]\n")
        body = 'cd /work; printf "[%s]\\n" "$PWD" "$(< /nulavio.repo)"'
        args = ["run", "--rm", "-v", f"{work}:/work", "-v", f"{repo}:/nulavio.repo:ro", FEDORA, "bash", "-euc", body]
        run = subprocess.run([str(stubs.bin / "podman"), *args], env=stubs.env(), capture_output=True, text=True,
                             timeout=30, check=False)  # fmt: skip
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(), [f"[{work}]", "[[nulavio]]"])

    def test_a_stand_in_path_does_not_find_stops_the_case_before_any_script(self):  # mutation 17
        """#1271, as #1113 in test_release_script_protections.py: a TMPDIR holding ':' splits the stand-ins' PATH entry,
        and the scripts would run the host's podman, curl and sleep (the network, a real minute's wait). No script runs
        here: env() refuses."""
        base = Path(tempfile.mkdtemp(prefix=PREFIX))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        colon = base / "tmp:colon"
        colon.mkdir()
        stubs = Stubs(str(colon))
        self.addCleanup(stubs.close)
        script(stubs.bin / "curl", CURL)  # added after the others, as CheckPublishedDnfTest does
        with self.assertRaisesRegex(RuntimeError, r"PATH does not find the stand-in .*/bin/\w+ first .*TMPDIR holds a ':'"):
            stubs.env()
        # A stand-in its PATH would pass over (it cannot run): on the host's PATH, the host's would run instead.
        stubs = Stubs(str(base))
        self.addCleanup(stubs.close)
        script(stubs.bin / "curl", CURL)
        env = stubs.env()
        for tool in ("podman", "curl"):
            self.assertEqual(shutil.which(tool, path=env["PATH"]), str(stubs.bin / tool))
        (stubs.bin / "curl").chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, r"the stand-in .*/bin/curl first .*: the stand-in cannot run") as caught:
            stubs.env()
        self.assertNotIn("TMPDIR holds", str(caught.exception))  # no ':' in this TMPDIR to blame
        # The jail's, on the container's PATH; not what a script left in the jail (its HOME and TMPDIR).
        (stubs.bin / "curl").chmod(0o755)
        (stubs.jail / "tmp.dnf-log").write_text("")
        stubs.env()
        (stubs.jail / "dnf").chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, r"the stand-in .*/jail/dnf first .*: the stand-in cannot run"):
            stubs.env()

    def test_the_cases_pass_where_the_temporary_folder_holds_a_space(self):
        if os.environ.get("NULAVIO_TEST_SPACED_TMPDIR"):
            self.skipTest("already the run in a spaced folder")
        tmp = short_temporary_folder()
        self.assertIsNotNone(tmp, "no writable temporary folder short enough for gpg-agent's socket path")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        spaced = tmp / "t mp"
        spaced.mkdir()
        env = {**os.environ, "TMPDIR": str(spaced), "NULAVIO_TEST_SPACED_TMPDIR": "1"}
        run = subprocess.run([PYTHON, "-I", __file__], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                             timeout=600, check=False)  # fmt: skip
        self.assertEqual(run.returncode, 0, run.stderr[-4000:])
        self.assertRegex(run.stderr, r"\nOK")
        self.assertEqual(list(spaced.iterdir()), [])  # and every case cleaned up after itself


if __name__ == "__main__":
    unittest.main()
