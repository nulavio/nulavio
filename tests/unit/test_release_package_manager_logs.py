"""The package manager's own words reach the step's log when a release step's apt or dnf fails, and every call that
fetches from the network retries a passing network error (#1094, after #1090).

On 2026-11-30 the runners could not reach the Ubuntu archive for about half an hour, and the rehearsal stopped with a
log that said only `make_deb: apt failed`. #1090 fixed make_deb.sh, sign_apt_repo.sh and check_published.sh; this file
covers the other release steps: check_deb.sh (apt), and the dnf calls of sign_repo.sh (both signers),
test_kms_signing.sh and build_nulavio.sh (branding).

Each script that can run here runs for real, with a stand-in `podman` first on PATH. It runs the container's own
script on this machine, with a PATH that holds only a stand-in `apt-get` or `dnf` (failing the way the real one does
when the archive or the mirrors cannot be reached) and the few tools the failure path needs, so a script that carried
on past the failure would stop at its next command instead of touching this machine. A mount (`-v src:dst`) whose
source is in the test's own temporary folder is applied by rewriting `dst` to `src` in the script, quoted for where it
stands (the folder may hold a space); any other stays out of reach. check_deb.sh's second install (apparmor) runs
with the checks between the two installs cut out (they need the installed package), and build_nulavio.sh fetches the
Firefox source before its container runs, so a text test covers its call.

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
from gpg_tool import require, requires_gpg  # noqa: E402

RELEASE = ROOT / "scripts" / "release"
PYTHON = sys.executable
UBUNTU = "registry.example.invalid/ubuntu:26.10@sha256:" + "0" * 64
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
    mounts = [args[i + 1].split(":")[:2] for i, arg in enumerate(args[:-1]) if arg == "-v"]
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
DNF = textwrap.dedent(
    f"""\
    import json, os, sys
    with open(os.environ["STUB_LOG"], "a") as log:
        log.write(json.dumps(["dnf", *sys.argv[1:]]) + "\\n")
        log.write(json.dumps(["dnf-path", os.environ["PATH"]]) + "\\n")
    print({NO_MIRRORS!r}, file=sys.stderr)
    sys.exit(1)
    """
)


PREFIX = "nv-pm-"
# Below the spaced rerun's folder: its "t mp", the KMS test's Stubs folder, then test_kms_signing.sh's work folder
# and its GNUPGHOME, which holds the agent's sockets when there is no /run/user/<uid> (a container, a CI runner).
SOCKET_TAIL = len(f"/{PREFIX}12345678/t mp/{PREFIX}12345678/nulavio-kmstest-123456/gnupg/S.gpg-agent.browser")
UNIX_PATH_MAX = 107  # bytes in a Unix socket path on Linux, without the final NUL


def short_temporary_folder() -> Path | None:
    """A new folder under TMPDIR if it leaves room for SOCKET_TAIL and can be written, else under /tmp."""
    for base in (tempfile.gettempdir(), "/tmp"):
        if len(os.fsencode(base)) + SOCKET_TAIL <= UNIX_PATH_MAX:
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


class Stubs:
    """`podman` first on PATH, and the container's PATH: a stand-in apt-get and dnf, and the tools a failure needs."""

    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix=PREFIX))  # short: gpg-agent's socket lies below it (SOCKET_TAIL)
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
        return {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "STUB_LOG": str(self.log),
                "STUB_JAIL": str(self.jail), "STUB_ROOT": str(self.tmp), "STUB_LIB": str(ROOT / "tests" / "lib"),
                **extra}  # fmt: skip

    def calls(self, tool: str) -> list[list[str]]:
        calls = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        return [call[1:] for call in calls if call[0] == tool]

    def close(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)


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
        cls.stubs = Stubs()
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
        stubs = Stubs()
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


class EveryCallTest(Retried):
    """Also the calls the tests above cannot reach here: build_nulavio.sh's branding tools (after the Firefox source is
    fetched) and check_deb.sh's install of apparmor (after the package is installed)."""

    FILES = ("scripts/release/check_deb.sh", "scripts/release/sign_repo.sh", "scripts/release/test_kms_signing.sh",
             "scripts/build/build_nulavio.sh")  # fmt: skip
    # Out of scope (#1094): the install whose refusal is what the test checks, and a removal from the local database.
    EXPECTED_REFUSAL = "--enablerepo=kms-test install nulavio-kms-test >/dev/null 2>&1 || { echo refused; exit 3; }"

    def calls(self, path: str) -> list[tuple[str, str]]:
        """Each apt-get or dnf call that fetches, with the rest of its statement (its failure branch)."""
        lines = (ROOT / path).read_text(encoding="utf-8").splitlines()
        found = []
        for i, line in enumerate(lines):
            if line.lstrip().startswith("#") or self.EXPECTED_REFUSAL in line or "apt-get -qq remove" in line:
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
        for path in self.FILES:
            with self.subTest(path=path):
                text = (ROOT / path).read_text(encoding="utf-8")
                calls = self.calls(path)
                self.assertGreaterEqual(len(calls), 1 if path != "scripts/release/check_deb.sh" else 3, path)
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
                    self.assertIn(f'"${tool}_log" 2>&1', statement, statement)
                    said = re.search(r'apt_said \d+|tail -n \d+ "\$dnf_log"', statement)
                    self.assertTrue(said, statement)


class StandInsTest(unittest.TestCase):
    """The stand-ins above work on any developer's machine, and leave nothing behind (mutation 6)."""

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
            for knob in ({}, {gpg_tool.KNOB: "1"}):
                with self.subTest(hidden=hidden, knob=knob):
                    result = unittest.TestResult()
                    with (
                        mock.patch.dict(os.environ, outside | knob, clear=True),
                        mock.patch.object(shutil, "which", lambda name, hidden=hidden: None if name == hidden else real(name)),
                    ):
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
        self.assertLessEqual(len(os.fsencode(str(folder.parent))) + SOCKET_TAIL, UNIX_PATH_MAX, folder)
        deepest = f"{folder}/t mp/{PREFIX}12345678/nulavio-kmstest-123456/gnupg/S.gpg-agent.browser"
        self.assertLessEqual(len(os.fsencode(deepest)), UNIX_PATH_MAX, deepest)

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
