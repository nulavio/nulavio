"""The package manager's own words reach the step's log when a release step's apt or dnf fails, and every call that
fetches from the network retries a passing network error (#1094, after #1090).

On 2026-11-30 the runners could not reach the Ubuntu archive for about half an hour, and the rehearsal stopped with a
log that said only `make_deb: apt failed`. #1090 fixed make_deb.sh, sign_apt_repo.sh and check_published.sh; this file
covers the other release steps: check_deb.sh (apt), and the dnf calls of sign_repo.sh (both signers),
test_kms_signing.sh and build_nulavio.sh (branding).

Each script that can run here runs for real, with a stand-in `podman` first on PATH. It runs the container's own
script on this machine, with a PATH that holds only a stand-in `apt-get` or `dnf` (failing the way the real one does
when the archive or the mirrors cannot be reached) and the few tools the failure path needs, so a script that carried
on past the failure would stop at its next command instead of touching this machine. build_nulavio.sh fetches the
Firefox source before its container runs, and check_deb.sh's second install (apparmor) comes after the package is
installed, so a text test covers those calls.

Mutations each test below must catch (rerun them after a change to the scripts):

  1. a package manager's output sent to /dev/null again, or the `tail`/`apt_said` of its log dropped from the failure
  2. `"${net[@]}"` (apt's Acquire::Retries and timeouts, dnf's retries= and timeout=) dropped from a call that fetches
  3. dnf's `retries=` set to 0 (which makes dnf try forever) or above 20, or a timeout above 60 s
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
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
    """\
    import json, os, subprocess, sys
    args = sys.argv[1:]
    with open(os.environ["STUB_LOG"], "a") as log:
        log.write(json.dumps(["podman", *args]) + "\\n")
    if args[:1] != ["run"] or "-euc" not in args:
        sys.exit(3)
    body = args[args.index("-euc") + 1]
    jail = os.environ["STUB_JAIL"]
    env = {"PATH": jail, "HOME": jail, "TMPDIR": jail, "LANG": "C.UTF-8",
           "STUB_LOG": os.environ["STUB_LOG"], "STUB_FAILS": os.environ.get("STUB_FAILS", "")}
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
)

# apt-get in a container that cannot reach the Ubuntu archive (#1090), the way apt behaves:
# "archive": update cannot fetch the indexes, warns and exits 0, then the install cannot resolve the package's
# dependencies; "download": the indexes come, and a dependency's download times out after dpkg's progress lines.
APT = textwrap.dedent(
    """\
    import json, os, sys
    args = sys.argv[1:]
    with open(os.environ["STUB_LOG"], "a") as log:
        log.write(json.dumps(["apt-get", *args]) + "\\n")
    fails = os.environ.get("STUB_FAILS") or "archive"
    timed_out = "Could not connect to archive.ubuntu.com:80 (185.125.190.83), connection timed out"
    if "update" in args:
        if fails == "archive":
            for suite in ("devel", "devel-updates", "devel-backports"):
                print(f"W: Failed to fetch http://archive.ubuntu.com/ubuntu/dists/{suite}/InRelease  {timed_out}",
                      file=sys.stderr)
            print("W: Some index files failed to download. They have been ignored, or old ones used instead.",
                  file=sys.stderr)
        sys.exit(0)
    if "install" in args:
        if fails == "archive":
            print(" nulavio : Depends: libgtk-3-0t64 but it is not installable")
            print("E: Unable to correct problems, you have held broken packages.", file=sys.stderr)
            sys.exit(100)
        for n in range(40):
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
    print({NO_MIRRORS!r}, file=sys.stderr)
    sys.exit(1)
    """
)


def script(path: Path, body: str) -> None:
    path.write_text(body if body.startswith("#!") else f"#!{PYTHON} -I\n{body}")
    path.chmod(0o755)


class Stubs:
    """`podman` first on PATH, and the container's PATH: a stand-in apt-get and dnf, and the tools a failure needs."""

    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="nulavio-pm-logs-"))
        self.bin = self.tmp / "bin"
        self.jail = self.tmp / "jail"
        self.bin.mkdir()
        self.jail.mkdir()
        script(self.bin / "podman", PODMAN)
        script(self.jail / "apt-get", APT)
        script(self.jail / "dnf", DNF)
        for tool in ("mktemp", "grep", "tail"):
            (self.jail / tool).symlink_to(shutil.which(tool))
        self.log = self.tmp / "calls.log"

    def env(self, **extra: str) -> dict[str, str]:
        self.log.write_text("")
        return {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "STUB_LOG": str(self.log),
                "STUB_JAIL": str(self.jail), **extra}  # fmt: skip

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
        cls.deb = cls.stubs.tmp / "nulavio_160.0-0.4_amd64.deb"
        cls.deb.write_bytes(b"a .deb, as far as this check goes")

    @classmethod
    def tearDownClass(cls):
        cls.stubs.close()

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
                self.assertNotIn("installed:", run.stdout)  # stopped at the failure
                calls = self.stubs.calls("apt-get")
                self.assertEqual([next(a for a in call if a in ("update", "install")) for call in calls], ["update", "install"])
                for call in calls:
                    self.assert_apt_retried(call)


@unittest.skipUnless(shutil.which("gpg"), "needs gpg")
class SignRepoTest(Retried):
    """sign_repo.sh, both signers: dnf's own lines in the step's log when the tools cannot be installed."""

    @classmethod
    def setUpClass(cls):
        cls.stubs = Stubs()
        tmp = cls.stubs.tmp
        cls.home = tmp / "gnupg"
        cls.home.mkdir(mode=0o700)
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
    def tearDownClass(cls):
        subprocess.run(["gpgconf", "--homedir", str(cls.home), "--kill", "gpg-agent"], capture_output=True, check=False)
        cls.stubs.close()

    def test_dnf_failing_in_the_container_fails_the_step_with_its_own_lines(self):  # mutations 1, 2 and 3
        signers = {
            "KMS": {"NULAVIO_KMS_KEY_ID": "alias/test", "NULAVIO_PUBLIC_KEY": str(self.stubs.tmp / "key.asc"),
                    "NULAVIO_TEST_AWS_DIR": str(self.stubs.tmp)},
            "gpg-agent": {"GNUPGHOME": str(self.home)},
        }  # fmt: skip
        for signer, extra in signers.items():
            with self.subTest(signer=signer):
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


@unittest.skipUnless(shutil.which("gpg") and shutil.which("gpgconf"), "needs gpg")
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


if __name__ == "__main__":
    unittest.main()
