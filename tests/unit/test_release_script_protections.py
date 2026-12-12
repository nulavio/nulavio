"""The release scripts' own protections, checked by running the scripts (#223).

The independent review of #214 removed these protections one at a time and every unit
test still passed, because the tests read the scripts' text. Here each script runs for
real, with stand-ins first on PATH where the real thing needs a container, the network
or a key: a `podman` that writes the APT indexes a container would (or replays an apt
answer, or runs the container's own script here with a stand-in apt that fails the way apt
does when the Ubuntu archive cannot be reached), a `curl` and a `sleep` for check_published.sh, the stand-in `aws` of
test_openpgp_sign (the role KMS plays, with a throwaway gpg key), and, beside it, a
`python3` that runs the real openpgp_sign.py and then spoils what it wrote. That
`python3` is on the signer's PATH only (sign_apt_repo.sh puts NULAVIO_TEST_AWS_DIR/bin
first for the signer alone), so every check the script makes after signing runs with
the real tools.

Mutations each test below must catch (rerun them after a change to the scripts):

sign_apt_repo.sh
  1. `gpgv ... "$dists/InRelease" ... || { ...; exit 1; }` -> `|| true`
  2. the `cmp -s "$tmp/signed" "$dists/Release" || ...` line deleted
  3. the `[[ -z $(ls -A "$out") ]] || ...` line deleted
  4. the host-side check of pool and index (`python3 -I - ... <<'PY' || ...`) -> `|| true`,
     or its `assert pool == given` line deleted
  5. the apt check before upload (`podman run ... :/repo:ro ... || { ...; exit 1; }`) -> `|| true`
  6. `gpgv ... "$dists/Release.gpg" "$dists/Release" ... || ...` -> `|| true`
publish_release.sh
  7. `[[ -n $(field debs) ]] || { ...; exit 2; }` deleted
publish_release.sh
  10. the refusal of a build that offers phone pairing without NULAVIO_COMPANION_APK deleted
sign_repo.sh and sign_apt_repo.sh, each (#292)
  11. the `release_manifest.py verify` line deleted, or `|| true` added to it
  12. the refusal to sign with the release key, or with a real KMS key, without a manifest deleted
  14. the refusal of a manifest not named manifest.json deleted
sign_repo.sh's gpg-agent mode (#292)
  13. its `checked "$fpr"` replaced by `:`
  15. the refusal of anything but a full 40-character fingerprint deleted
  16. `released=$(fingerprint …)` made `|| true`, or folded back into the `[[ ]]` comparison
check_published.sh
  8. `if matches "$name" "$got"; then` -> `if [[ -n $got ]]; then` (any output accepted)
  9. in matches(), the dnf case loosened to `[[ $2 == "$expected"* ]]` or `"$expected".*`, or the
     APT case to `"$expected".[0-9]*` (a sub-release such as 160.0-0.4.1 passing for 160.0-0.4)
make_deb.sh, sign_apt_repo.sh and check_published.sh, each (#1090)
  17. apt's output sent to /dev/null again, or the `tail` of its log dropped from the failure message
  18. `"${net[@]}"` (Acquire::Retries and the timeouts) dropped from an apt call that fetches from the network
  19. the `exit 1` after apt's failure dropped (make_deb.sh, sign_apt_repo.sh): the stand-in podman runs the rest
      of the container's script in the test's folders, so it shows
  20. the `(Reading database` alternative dropped from apt_said's filter: dpkg's record fills the excerpt
make_deb.sh (#1090)
  21. apt's `W:`/`E:` lines no longer printed when no package provides a library (apt-file update warns and
      exits 0 when a Contents index cannot be fetched)
tests (#1090)
  22. the stand-in podman putting a host path into the container's script as text, or as a variable that is not
      one word in each of its contexts: the make_deb tests run in a folder whose name has a space
tests (#1113)
  23. Stubs.env() no longer checking that PATH finds each stand-in first (a ':' in TMPDIR splits the stand-ins' entry,
      and the host's podman, curl, sleep and aws would run), or no longer checking the apt stand-ins; or its message
      blaming a ':' in TMPDIR for a stand-in that cannot run
  24. the stand-in podman splitting a mount at its first ':' instead of reading its target from the right
tests (#1134)
  25. Stubs.env() passing on BASH_ENV, ENV or an exported function (BASH_FUNC_*) from the shell that runs the tests:
      a startup file or a `podman` function would run ahead of the stand-in
"""

from __future__ import annotations

import base64
import hashlib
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
RELEASE = ROOT / "scripts" / "release"
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(RELEASE))
sys.path.insert(0, str(ROOT / "scripts" / "upstream"))

from test_openpgp_sign import FAKE_AWS, secret_numbers, spki  # noqa: E402

sys.path.insert(0, str(ROOT / "tests" / "lib"))

import networking_fixture  # noqa: E402
from child_env import child_env  # noqa: E402
from gpg_tool import gnupg_base, require, requires_gpg  # noqa: E402
from verify_firefox_release import SIGNING_SUBKEYS  # noqa: E402

PYTHON = sys.executable
IMAGE = "registry.example.invalid/ubuntu:26.10@sha256:" + "0" * 64
VERSION = "160.0-0.4"
DEB_NAME = f"nulavio_{VERSION}_amd64.deb"

# Writes what the container steps of the release scripts would, or answers for them.
PODMAN = textwrap.dedent(
    """\
    import hashlib, json, os, re, subprocess, sys
    from pathlib import Path
    args = sys.argv[1:]
    mode = os.environ.get("STUB_PODMAN", "")
    with open(os.environ["STUB_LOG"], "a") as log:
        log.write(json.dumps(["podman", *args]) + "\\n")
    mounts = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "-v"]
    if any(m.endswith(":/repo:ro") for m in mounts):  # sign_apt_repo.sh: apt update and download
        sys.exit(1 if mode == "apt-refuses" else 0)
    # make_deb.sh, sign_apt_repo.sh (apt-ftparchive) and check_published.sh (APT): the container's own script, run
    # here with the stand-in apt first on PATH. Never the :/repo:ro one above, which empties /etc/apt/sources.list.d.
    if mode == "run-apt" and any(m.endswith((":/work", ":/repo", ":/nulavio.sources:ro")) for m in mounts):
        body = args[args.index("-euc") + 1]
        apt_bin = os.environ["STUB_APT_BIN"]
        tmp = os.path.dirname(apt_bin)
        # The container's paths are the test's here: each mount's target becomes its source, and /tmp/ the test's
        # folder, so a script that goes on past a failed apt writes nowhere else on this machine. Whole paths only:
        # /etc/apt/sources.list.d/nulavio.sources is not the mount /nulavio.sources. The host paths reach bash as
        # data, each ${P+"$P"}: one word whether the script names the path bare, in double quotes or in a "$(...)",
        # so a folder with a space in its name stays one path.
        paths = {"STUB_PATH_TMP": tmp}
        body = re.sub(r"(?<![\\w./-])/tmp/", lambda _: '${STUB_PATH_TMP+"$STUB_PATH_TMP"}/', body)
        for n, mount in enumerate(mounts):
            source, target = mount.removesuffix(":ro").rsplit(":", 1)  # the host path may hold a ':' (#1113)
            paths[f"STUB_PATH_{n}"] = source
            body = re.sub(rf"(?<![\\w./-]){re.escape(target)}(?![\\w.-])",
                          lambda _, v=f"STUB_PATH_{n}": f'${{{v}+"${v}"}}', body)
        env = {**os.environ, **paths, "PATH": apt_bin + os.pathsep + os.environ["PATH"], "TMPDIR": tmp}
        sys.exit(subprocess.run(["bash", "-euc", body], env=env, check=False).returncode)
    repo = next((m.rsplit(":", 1)[0] for m in mounts if m.endswith(":/repo")), None)
    if repo:  # sign_apt_repo.sh: apt-ftparchive
        out = Path(repo)
        if mode in ("extra-package", "unlisted-file"):
            (out / "pool/main/n/nulavio/nulavio_160.0-0.3_amd64.deb").write_bytes(b"an older one")
        entries = []
        for deb in sorted((out / "pool").rglob("*.deb")):
            if mode == "unlisted-file" and "0.3" in deb.name:
                continue  # in the pool, not in the index
            _, version, arch = deb.name[: -len(".deb")].split("_")
            sha = "0" * 64 if mode == "wrong-hash" else hashlib.sha256(deb.read_bytes()).hexdigest()
            entries.append(f"Package: nulavio\\nVersion: {version}\\nArchitecture: {arch}\\n"
                           f"Filename: pool/main/n/nulavio/{deb.name}\\nSHA256: {sha}\\n")
        index = out / "dists/stable/main/binary-amd64"
        index.mkdir(parents=True)
        (index / "Packages").write_text("\\n".join(entries))
        (out / "dists/stable/Release").write_text("Origin: Nulavio\\nLabel: Nulavio\\nSuite: stable\\n"
                                                  "Codename: stable\\nArchitectures: amd64\\nComponents: main\\n")
        sys.exit(0)
    if any(m.endswith(":/nulavio.repo:ro") for m in mounts):  # check_published.sh: dnf install
        print(os.environ.get("STUB_DNF", ""))
        sys.exit(0)
    if any(m.endswith(":/nulavio.sources:ro") for m in mounts):  # check_published.sh: apt install
        print(os.environ.get("STUB_APT", ""))
        sys.exit(0)
    sys.exit(3)
    """
)

# apt-get and apt-file in a container whose network cannot reach the Ubuntu archive (#1090), the way apt behaves:
# "archive": update cannot fetch the indexes, warns and exits 0, then install finds no package;
# "download": the indexes come, a package download times out; "contents": all installs, apt-file update times out;
# "contents-warn": apt-file update cannot fetch a Contents index, warns and exits 0, and apt-file search finds nothing.
# What dpkg prints while installing comes first, as it does: "Setting up" lines and its "(Reading database" record,
# one line with carriage returns between its steps (seen in the pinned Ubuntu 26.10 image).
APT = textwrap.dedent(
    """\
    import json, os, sys
    from pathlib import Path
    tool, args = Path(sys.argv[0]).stem, sys.argv[1:]
    with open(os.environ["STUB_LOG"], "a") as log:
        log.write(json.dumps([tool, *args]) + "\\n")
    fails = os.environ.get("STUB_APT_FAILS", "archive")
    action = next((a for a in args if a in ("update", "install", "search")), "")
    timed_out = "Could not connect to archive.ubuntu.com:80 (185.125.190.83), connection timed out"
    if (tool, action) == ("apt-get", "update"):
        if fails == "archive":
            for suite in ("devel", "devel-updates", "devel-backports"):
                print(f"W: Failed to fetch http://archive.ubuntu.com/ubuntu/dists/{suite}/InRelease  {timed_out}",
                      file=sys.stderr)
            print("W: Some index files failed to download. They have been ignored, or old ones used instead.",
                  file=sys.stderr)
        sys.exit(0)
    if (tool, action) == ("apt-get", "install"):
        if fails == "archive":
            print(f"E: Unable to locate package {args[-1]}", file=sys.stderr)
            sys.exit(100)
        for n in range(40):
            if n % 10 == 0:
                steps = "\\r".join(f"(Reading database ... {p}%" for p in range(0, 100, 5))
                print(f"{steps}\\r(Reading database ... 4523 files and directories currently installed.)", flush=True)
            print(f"Setting up package-{n} (1.0-1) ...", flush=True)
        if fails == "download":
            print(f"E: Failed to fetch http://archive.ubuntu.com/ubuntu/pool/main/x/xz-utils/xz-utils_5.8.1-1_amd64.deb"
                  f"  {timed_out}", file=sys.stderr)
            sys.exit(100)
        sys.exit(0)
    contents = f"http://archive.ubuntu.com/ubuntu/dists/devel/main/Contents-amd64.lz4  {timed_out}"
    if (tool, action) == ("apt-file", "update"):
        if fails == "contents-warn":
            print(f"W: Failed to fetch {contents}", file=sys.stderr)
            print("W: Some index files failed to download. They have been ignored, or old ones used instead.",
                  file=sys.stderr)
            sys.exit(0)
        print(f"E: Failed to fetch {contents}", file=sys.stderr)
        sys.exit(100)
    if (tool, action) == ("apt-file", "search"):
        print('E: The cache is empty. You need to run "apt-file update" first.', file=sys.stderr)
        sys.exit(255)
    sys.exit(3)
    """
)
TIMED_OUT = "Could not connect to archive.ubuntu.com:80 (185.125.190.83), connection timed out"
DPKG_NOISE = ("(Reading database", "Setting up")
# readelf in the container: every engine file needs one library the tree does not ship.
READELF = '#!/bin/sh\nfor f in "$@"; do echo " 0x0000000000000001 (NEEDED)  Shared library: [libgtk-3.so.0]"; done\n'

# On the signer's PATH only: runs the real openpgp_sign.py, then spoils what STUB_SIGNER says.
SIGNER = textwrap.dedent(
    """\
    import os, subprocess, sys, tempfile
    args = sys.argv[1:]
    mode = os.environ.get("STUB_SIGNER", "")
    clearsign = "--clearsign" in args
    output = args[args.index("-o") + 1]
    if (mode == "inrelease-other-text" and clearsign) or (mode == "release-gpg-other-text" and not clearsign):
        other = tempfile.NamedTemporaryFile(delete=False, suffix=".Release")
        other.write(open(args[-1], "rb").read() + b"Date: a different day\\n")
        other.close()
        args[-1] = other.name
    done = subprocess.run([sys.executable, *args])
    if done.returncode == 0 and mode == "inrelease-bad-signature" and clearsign:
        text = open(output).read()
        open(output, "w").write(text.replace("Suite: stable", "Suite: stabla", 1))
    sys.exit(done.returncode)
    """
)


def script(path: Path, body: str) -> None:
    if not body.startswith("#!"):
        code = path.with_name(f"{path.name}.py")
        code.write_text(body)
        # The kernel splits a shebang at whitespace, so let the shell quote the Python path.
        body = f'#!/bin/sh\nexec {shlex.quote(PYTHON)} -I {shlex.quote(str(code))} "$@"\n'
    path.write_text(body)
    path.chmod(0o755)


class StandInScriptTest(unittest.TestCase):
    def test_apt_stand_in_runs_with_a_spaced_python_path(self):
        with tempfile.TemporaryDirectory(prefix="nulavio stubs-") as tmp:
            python = Path(tmp) / "python's path"
            python.symlink_to(sys.executable)
            log = Path(tmp) / "calls.log"
            apt = Path(tmp) / "apt-get"
            with mock.patch(f"{__name__}.PYTHON", str(python)):
                script(apt, APT)
            args = ["-o", "option with spaces", "update"]
            run = subprocess.run(
                [str(apt), *args],
                env=child_env({"STUB_LOG": str(log), "STUB_APT_FAILS": "archive"}),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("Failed to fetch", run.stderr)
            self.assertEqual(json.loads(log.read_text()), ["apt-get", *args])

    def test_a_stand_in_path_does_not_find_stops_the_case_before_any_script(self):  # mutation 23
        """#1113: a TMPDIR holding ':' splits the stand-ins' PATH entry, and the scripts would run the host's podman,
        curl, sleep and aws (the network, a real minute's wait, a real KMS). No script runs here: env() refuses."""
        base = Path(tempfile.mkdtemp(prefix="nulavio-stubs-path-"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        colon = base / "tmp:colon"
        colon.mkdir()
        with mock.patch.object(tempfile, "tempdir", str(colon)):
            stubs = Stubs("nulavio-colon-")
        self.addCleanup(stubs.close)
        script(stubs.bin / "curl", "#!/bin/sh\nexit 22\n")  # added after the others, as CheckPublishedTest does
        with self.assertRaisesRegex(RuntimeError, r"PATH does not find the stand-in .*/bin/\w+ first .*TMPDIR holds a ':'"):
            stubs.env()
        # A stand-in apt the stand-in podman's PATH would pass over (it cannot run): the host's would run instead.
        with mock.patch.object(tempfile, "tempdir", str(base)):
            stubs = Stubs("nulavio-plain-")
        self.addCleanup(stubs.close)
        env = stubs.env()
        for tool in ("podman", "sleep", "aws"):
            self.assertEqual(shutil.which(tool, path=env["PATH"]), str(stubs.bin / tool))
        (stubs.apt_bin / "apt-get").chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, r"the stand-in .*/apt-bin/apt-get first .*: the stand-in cannot run") as caught:
            stubs.env()
        self.assertNotIn("TMPDIR holds", str(caught.exception))  # no ':' in this TMPDIR to blame

    def test_the_host_shells_startup_file_and_functions_do_not_reach_the_scripts(self):  # mutation 25
        """#1134: `bash script.sh` reads BASH_ENV and imports the exported functions before the script runs, so either
        could put another podman ahead of the stand-in. ENV (read by an interactive sh only) is left out as well."""
        stubs = Stubs("nulavio-host-shell-")
        self.addCleanup(stubs.close)
        host = stubs.tmp / "host"
        host.mkdir()
        script(host / "podman", "#!/bin/sh\necho 'the host podman ran'\n")
        (stubs.tmp / "startup").write_text(f"PATH={shlex.quote(str(host))}:/usr/bin:/bin\n", encoding="utf-8")
        shell = {"BASH_ENV": str(stubs.tmp / "startup"), "ENV": str(stubs.tmp / "startup"),
                 "BASH_FUNC_podman%%": "() {  echo 'the host podman ran'\n}"}  # fmt: skip
        for name, value in shell.items():
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: value}):
                stubs.log.write_text("")
                env = stubs.env()
                run = subprocess.run(["bash", "-c", "podman"], env=env, capture_output=True, text=True, timeout=30,
                                     check=False)  # fmt: skip
                self.assertNotIn("the host podman ran", run.stdout)
                self.assertFalse(name in env, f"{name} reaches the scripts")
                self.assertEqual(stubs.log.read_text(), '["podman"]\n', run.stderr)  # the stand-in ran


class Stubs:
    """A temporary directory with stand-ins first on PATH and a log of the podman calls."""

    def __init__(self, prefix: str, base: str | None = None):
        self.tmp = Path(tempfile.mkdtemp(prefix=prefix, dir=base))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        script(self.bin / "podman", PODMAN)
        script(self.bin / "sleep", "#!/bin/sh\nexit 0\n")
        # On the PATH of a container script the stand-in podman runs here (STUB_PODMAN=run-apt) only.
        self.apt_bin = self.tmp / "apt-bin"
        self.apt_bin.mkdir()
        for tool in ("apt-get", "apt-file"):
            script(self.apt_bin / tool, APT)
        script(self.apt_bin / "readelf", READELF)
        # Never the real AWS CLI: a script that reaches for KMS outside the signer's stand-in stops here.
        script(self.bin / "aws", '#!/bin/sh\necho "aws $*" >>"$STUB_LOG"\necho "no AWS in these tests" >&2\nexit 1\n')
        self.log = self.tmp / "calls.log"
        self.log.touch()

    def env(self, **extra: str) -> dict[str, str]:
        # Not the shell's startup files or exported functions (#1134): `bash script.sh` reads BASH_ENV and imports each
        # BASH_FUNC_* before the script runs, so either could put another podman ahead of the stand-in.
        shell = {name: value for name, value in os.environ.items()
                 if not name.startswith("BASH_FUNC_") and name not in ("BASH_ENV", "ENV")}  # fmt: skip
        env = {**shell, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "STUB_LOG": str(self.log),
               "STUB_APT_BIN": str(self.apt_bin), **extra}  # fmt: skip
        self.check_found_first(env["PATH"])
        return env

    def check_found_first(self, path: str) -> None:
        """Each stand-in is what its PATH finds, before any script runs with it (#1113): a TMPDIR holding ':' splits
        the folder's entry, and the scripts would reach the host's podman, curl, sleep and aws instead. A failure, not
        a skip (I12). The apt stand-ins are checked on the PATH the stand-in podman gives the container's script."""
        for folder, search in ((self.bin, path), (self.apt_bin, f"{self.apt_bin}{os.pathsep}{path}")):
            for tool in sorted(p.name for p in folder.iterdir() if p.suffix != ".py"):
                found = shutil.which(tool, path=search)
                if found == str(folder / tool):
                    continue
                if os.pathsep in str(folder):
                    why = f"TMPDIR holds a {os.pathsep!r}: set it to a folder without one"
                else:  # shutil.which passes over a file it cannot run
                    why = "the stand-in cannot run (no x bit, or TMPDIR on a noexec mount?)"
                raise RuntimeError(f"PATH does not find the stand-in {folder / tool} first (it finds {found}): {why}")

    def close(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)


class AptCalls:
    """What the stand-in apt was asked, from a STUB_LOG of its own."""

    def apt_calls(self, log: Path) -> list[list[str]]:
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        return [call for call in calls if call[0] in ("apt-get", "apt-file")]

    def assert_retried(self, calls: list[list[str]]) -> None:
        """Each call retries a passing network error a few times, and each try gives up within a minute (#1090)."""
        self.assertTrue(calls)
        for call in calls:
            options = dict(call[i + 1].split("=", 1) for i, arg in enumerate(call[:-1]) if arg == "-o")
            self.assertIn(options.get("Acquire::Retries"), ("2", "3", "4", "5"), call)
            for method in ("http", "https"):
                self.assertLessEqual(int(options.get(f"Acquire::{method}::Timeout", "0")) or 999, 60, call)


@requires_gpg("gpgv", "gpgconf")
class SignAptRepoTest(AptCalls, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stubs = Stubs("nulavio-apt-protections-", gnupg_base("nulavio-apt-protections-", "gnupg"))  # #1134
        tmp = cls.stubs.tmp
        home = tmp / "gnupg"
        home.mkdir(mode=0o700)
        gpg = ["gpg", "--homedir", str(home), "--batch", "--pinentry-mode", "loopback", "--passphrase", ""]
        subprocess.run([*gpg, "--quick-gen-key", "Throwaway <release@example.invalid>", "rsa2048", "sign", "never"],
                       capture_output=True, check=True)  # fmt: skip
        listing = subprocess.run([*gpg, "--with-colons", "--list-keys"], capture_output=True, text=True, check=True).stdout
        cls.fpr = next(line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:"))
        (tmp / "key.asc").write_bytes(subprocess.run([*gpg, "--armor", "--export"], capture_output=True, check=True).stdout)
        n, e, d = secret_numbers(subprocess.run([*gpg, "--export-secret-keys"], capture_output=True, check=True).stdout)
        subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"], capture_output=True, check=False)
        (tmp / "kms.json").write_text(json.dumps({"n": n, "d": d, "spki": base64.b64encode(spki(n, e)).decode()}))
        aws = tmp / "aws" / "bin"
        aws.mkdir(parents=True)
        script(aws / "aws", FAKE_AWS.partition("\n")[2])
        script(aws / "python3", SIGNER)
        cls.packages = tmp / "packages"
        cls.packages.mkdir()
        (cls.packages / DEB_NAME).write_bytes(b"a .deb, as far as these checks go")

    @classmethod
    def tearDownClass(cls):
        cls.stubs.close()

    def run_script(self, name: str, *, empty: bool = True, **modes: str) -> tuple[subprocess.CompletedProcess, Path]:
        out = self.stubs.tmp / name
        out.mkdir()
        if not empty:
            (out / "left-from-before").write_text("x")
        env = self.stubs.env(
            NULAVIO_APT_IMAGE=IMAGE, NULAVIO_KMS_KEY_ID="alias/test", NULAVIO_PUBLIC_KEY=str(self.stubs.tmp / "key.asc"),
            NULAVIO_TEST_AWS_DIR=str(self.stubs.tmp / "aws"), FAKE_KMS_KEY=str(self.stubs.tmp / "kms.json"),
            FAKE_KMS_LOG=str(self.stubs.tmp / "kms.log"), **modes,
        )  # fmt: skip
        env.pop("NULAVIO_RELEASE_MANIFEST", None)
        run = subprocess.run(["bash", str(RELEASE / "sign_apt_repo.sh"), str(self.packages), str(out), self.fpr],
                             env=env, capture_output=True, text=True, check=False)  # fmt: skip
        return run, out

    def refused(self, run: subprocess.CompletedProcess, code: int, message: str) -> None:
        self.assertEqual(run.returncode, code, run.stdout + run.stderr)
        self.assertIn(f"sign_apt_repo: {message}", run.stderr)
        self.assertNotIn("signed APT repository in", run.stdout)

    def test_the_stand_ins_give_a_repository_that_verifies(self):
        # The control: with nothing spoilt, the same set-up signs and every check passes.
        run, out = self.run_script("good")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("signed APT repository in", run.stdout)
        dists = out / "dists" / "stable"
        self.assertTrue((dists / "InRelease").is_file() and (dists / "Release.gpg").is_file())

    def test_an_inrelease_that_does_not_verify_is_refused(self):  # mutation 1
        run, _ = self.run_script("bad-inrelease", STUB_SIGNER="inrelease-bad-signature")
        self.refused(run, 1, "InRelease does not verify")

    def test_an_inrelease_signed_over_other_text_is_refused(self):  # mutation 2
        run, _ = self.run_script("other-inrelease", STUB_SIGNER="inrelease-other-text")
        self.refused(run, 1, "InRelease does not carry Release as it is")

    def test_a_release_gpg_that_does_not_verify_is_refused(self):  # mutation 6
        run, _ = self.run_script("bad-release-gpg", STUB_SIGNER="release-gpg-other-text")
        self.refused(run, 1, "Release.gpg does not verify")

    def test_an_output_directory_that_is_not_empty_is_refused_and_left_alone(self):  # mutation 3
        run, out = self.run_script("not-empty", empty=False)
        self.refused(run, 2, f"{out} is not empty")
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["left-from-before"])

    def test_an_index_or_pool_that_is_not_exactly_the_packages_given_is_refused_before_signing(self):  # mutation 4
        for mode in ("wrong-hash", "extra-package", "unlisted-file"):
            with self.subTest(mode=mode):
                run, out = self.run_script(f"index-{mode}", STUB_PODMAN=mode)
                self.refused(run, 1, "the repository does not hold exactly the packages given")
                self.assertFalse((out / "dists" / "stable" / "InRelease").exists())

    def test_a_repository_apt_refuses_is_not_passed_on(self):  # mutation 5
        run, _ = self.run_script("apt-refuses", STUB_PODMAN="apt-refuses")
        self.refused(run, 1, "apt refuses the signed repository")

    def test_apt_failing_in_the_container_fails_the_step_with_its_own_lines(self):  # mutations 17 and 18
        # #1090: the Ubuntu archive out of reach, or a package download timing out. The step still fails, and its log
        # (the rehearsal's apt-repository.log, the release's sign step) says why, in apt's words.
        for fails, said in (("archive", f"dists/devel/InRelease  {TIMED_OUT}"),
                            ("download", f"xz-utils_5.8.1-1_amd64.deb  {TIMED_OUT}")):  # fmt: skip
            with self.subTest(fails=fails):
                log = self.stubs.tmp / f"apt-{fails}.log"
                log.touch()
                run, out = self.run_script(f"apt-{fails}", STUB_PODMAN="run-apt", STUB_APT_FAILS=fails, STUB_LOG=str(log))
                self.refused(run, 1, "apt failed")
                self.assertIn(said, run.stderr)
                for noise in DPKG_NOISE:  # mutation 20
                    self.assertNotIn(noise, run.stderr)
                self.assertFalse((out / "dists").exists())  # mutation 19
                calls = self.apt_calls(log)
                self.assertEqual([next(a for a in call if a in ("update", "install")) for call in calls], ["update", "install"])
                self.assert_retried(calls)


class MakeDebAptTest(AptCalls, unittest.TestCase):
    """make_deb.sh: when apt fails in the container, the step fails and deb.log carries apt's own lines (#1090)."""

    @classmethod
    def setUpClass(cls):
        # A space in the test's folder: the stand-in podman hands its host paths to the container's script as data,
        # so `cd /work` stays one argument (OpenCodeReview, round 2 of #1095).
        cls.stubs = Stubs("nulavio deb-protections-")
        cls.tree = cls.stubs.tmp / "install" / "nulavio"
        (cls.tree / "nulavio-tools").mkdir(parents=True)
        (cls.tree / "distribution").mkdir()
        (cls.tree / "distribution" / "policies.json").write_text("{}\n")
        (cls.tree / "application.ini").write_text("[App]\nVersion=160.0\n")
        script(cls.tree / "nulavio", "#!/bin/sh\nexit 0\n")
        script(cls.tree / "nulavio-bin", "#!/bin/sh\nexit 0\n")
        icons = cls.tree / "browser" / "chrome" / "icons" / "default"
        icons.mkdir(parents=True)
        for size in (16, 32, 48, 64, 128):
            (icons / f"default{size}.png").write_bytes(b"an icon")

    @classmethod
    def tearDownClass(cls):
        cls.stubs.close()

    def test_apt_failing_in_the_container_fails_the_step_with_its_own_lines(self):  # mutations 17 and 18
        # The night of #1090 (the Ubuntu archive out of reach), and a later fetch timing out after apt's install noise.
        cases = {
            "archive": ([f"dists/devel/InRelease  {TIMED_OUT}", "E: Unable to locate package apt-file"], ["update", "install"]),
            "contents": ([f"Contents-amd64.lz4  {TIMED_OUT}"], ["update", "install", "update"]),
        }
        for fails, (said, actions) in cases.items():
            with self.subTest(fails=fails):
                log = self.stubs.tmp / f"calls-{fails}.log"
                log.touch()
                out = self.stubs.tmp / f"out-{fails}"
                env = self.stubs.env(NULAVIO_INSTALL_DIR=str(self.tree), NULAVIO_DEB_IMAGE=IMAGE, TMPDIR=str(self.stubs.tmp),
                                     STUB_PODMAN="run-apt", STUB_APT_FAILS=fails, STUB_LOG=str(log))  # fmt: skip
                run = subprocess.run(["bash", str(RELEASE / "make_deb.sh"), str(out)], env=env, capture_output=True,
                                     text=True, check=False)  # fmt: skip
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn("make_deb: apt failed", run.stderr)
                for line in said:
                    self.assertIn(line, run.stderr)
                for noise in DPKG_NOISE:  # mutation 20
                    self.assertNotIn(noise, run.stderr)
                self.assertNotIn("no package provides", run.stderr)  # stopped at apt: mutation 19
                self.assertEqual(list(out.iterdir()), [])
                calls = self.apt_calls(log)
                self.assertEqual([next(a for a in call if a in ("update", "install")) for call in calls], actions)
                self.assertEqual(calls[-1][0], "apt-file" if fails == "contents" else "apt-get")
                self.assert_retried(calls)

    def test_the_stand_in_podman_keeps_a_host_path_with_a_space_one_word(self):  # mutation 22
        # make_deb.sh names /work bare and /out in double quotes; sign_apt_repo.sh names /repo in a "$(...)".
        work = self.stubs.tmp / "a work"
        work.mkdir()
        body = 'cd /work; printf "[%s]\\n" /work "/work/x" "$(echo /work)" >"/tmp/said"'
        args = ["run", "--rm", "-v", f"{work}:/work", IMAGE, "bash", "-euc", body]
        run = subprocess.run([str(self.stubs.bin / "podman"), *args], env=self.stubs.env(STUB_PODMAN="run-apt"),
                             capture_output=True, text=True, check=False)  # fmt: skip
        self.assertEqual(run.returncode, 0, run.stderr)
        said = (self.stubs.tmp / "said").read_text(encoding="utf-8").splitlines()
        self.assertEqual(said, [f"[{work}]", f"[{work}/x]", f"[{work}]"])

    def test_the_stand_in_podman_reads_a_mount_from_the_right(self):  # mutation 24
        # A host path may hold a ':' (#1113): the target is after the last one, once an optional :ro is dropped. Split at
        # the first, `cd /work` would stay the host's /work.
        work, sources = self.stubs.tmp / "a:work", self.stubs.tmp / "b:c.sources"
        work.mkdir()
        sources.write_text("Types: deb\n")
        body = 'cd /work; printf "[%s]\\n" "$PWD" "$(cat /nulavio.sources)" >"/tmp/said"'
        args = ["run", "--rm", "-v", f"{work}:/work", "-v", f"{sources}:/nulavio.sources:ro", IMAGE, "bash", "-euc", body]
        run = subprocess.run([str(self.stubs.bin / "podman"), *args], env=self.stubs.env(STUB_PODMAN="run-apt"),
                             capture_output=True, text=True, check=False)  # fmt: skip
        self.assertEqual(run.returncode, 0, run.stderr)
        said = (self.stubs.tmp / "said").read_text(encoding="utf-8").splitlines()
        self.assertEqual(said, [f"[{work}]", "[Types: deb]"])

    def test_a_contents_index_apt_file_could_not_fetch_is_named_when_no_package_is_found(self):  # mutation 21
        # apt-file update warns and exits 0 when a Contents index times out (seen in the pinned image, #1090). The
        # step then fails on the first library it cannot map to a package, and says which index could not be fetched.
        log = self.stubs.tmp / "calls-contents-warn.log"
        log.touch()
        out = self.stubs.tmp / "out-contents-warn"
        env = self.stubs.env(NULAVIO_INSTALL_DIR=str(self.tree), NULAVIO_DEB_IMAGE=IMAGE, TMPDIR=str(self.stubs.tmp),
                             STUB_PODMAN="run-apt", STUB_APT_FAILS="contents-warn", STUB_LOG=str(log))  # fmt: skip
        run = subprocess.run(["bash", str(RELEASE / "make_deb.sh"), str(out)], env=env, capture_output=True,
                             text=True, check=False)  # fmt: skip
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("make_deb: no package provides libgtk-3.so.0", run.stderr)
        self.assertIn("W: Failed to fetch http://archive.ubuntu.com/ubuntu/dists/devel/main/Contents-amd64.lz4", run.stderr)
        self.assertNotIn("make_deb: apt failed", run.stderr)
        for noise in DPKG_NOISE:
            self.assertNotIn(noise, run.stderr)
        self.assertEqual(list(out.iterdir()), [])


class AptCallsAreRetriedTest(unittest.TestCase):
    def test_every_apt_call_that_fetches_from_the_network_carries_the_retries(self):  # mutation 18
        """#1090: also the calls the tests above cannot reach on this machine, such as check_published.sh's install of
        nulavio from the published repository. Not sign_apt_repo.sh's second container, which reads file:///repo only."""
        for name in ("make_deb.sh", "sign_apt_repo.sh", "check_published.sh"):
            text = (RELEASE / name).read_text(encoding="utf-8")
            if name == "sign_apt_repo.sh":
                text = text.split(":/repo:ro", 1)[0]
            self.assertIn("net=(-o Acquire::Retries=3 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30)", text)
            calls = [part for line in text.splitlines() if not line.lstrip().startswith("#")
                     for part in re.split(r"&&|\|\||;", line)
                     if re.search(r"\bapt-(get|file)\b", part) and re.search(r"\b(update|install|download)\b", part)]  # fmt: skip
            self.assertGreaterEqual(len(calls), 2, name)
            for call in calls:
                self.assertIn('"${net[@]}"', call, name)


class RehearsalRepo:
    """A copy of the release scripts in a git repository of their own, with an origin, and rehearsals of it."""

    def setUp(self):
        # The GnuPG homes below it: gnupg, gpg_home_with()'s nulavio-gpgmode-XXXXXXXX (the deepest), and the folder itself as
        # PublishReleaseTest's GNUPGHOME. Room for the agent's socket in each (#1134).
        prefix = "nulavio-publish-protections-"
        self.tmp = Path(tempfile.mkdtemp(prefix=prefix, dir=gnupg_base(prefix, "nulavio-gpgmode-12345678")))
        self.repo = self.tmp / "repo"
        for part in ("scripts/release", "scripts/upstream", "scripts/build", "ci/containers"):
            shutil.copytree(ROOT / part, self.repo / part, ignore=shutil.ignore_patterns("__pycache__"))
        (self.repo / "site" / "keys").mkdir(parents=True)
        shutil.copy(ROOT / "site" / "keys" / "nulavio-packages.asc", self.repo / "site" / "keys")
        self.set_pairing("false")
        # The base commit says the release these rehearsals build passed the networking check (#430).
        networking_fixture.write_inputs(self.repo)
        networking_fixture.write_record(self.repo, VERSION.split("-")[0], "b" * 64)
        git = ["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "base"], check=True)
        subprocess.run(["git", "init", "-q", "--bare", str(self.tmp / "origin.git")], check=True)
        subprocess.run([*git, "remote", "add", "origin", str(self.tmp / "origin.git")], check=True)
        subprocess.run([*git, "push", "-q", "origin", "main"], check=True)
        self.base = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        self.stubs = Stubs("nulavio-publish-stubs-")

    def tearDown(self):
        self.stubs.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def rehearsal(self, name: str, with_deb: bool) -> Path:
        out = self.tmp / name
        files = [f"packages/x86_64/nulavio-{VERSION}.fc44.x86_64.rpm"] + ([f"packages/{DEB_NAME}"] if with_deb else [])
        for file in files:
            package = out / file
            package.parent.mkdir(parents=True, exist_ok=True)
            package.write_bytes(file.encode())
            hashes = [{"alg": "SHA-256", "content": hashlib.sha256(package.read_bytes()).hexdigest()}]
            Path(f"{package}.cdx.json").write_text(json.dumps({"metadata": {"component": {"hashes": hashes}}}))
        digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()  # noqa: E731
        source = "b" * 64
        manifest = {
            "firefox": VERSION.split("-")[0], "source_sha256": source, "signing_subkey": min(SIGNING_SUBKEYS),
            "engine_json": {"firefox": VERSION.split("-")[0], "source_sha256": source},
            "nulavio_base_commit": self.base, "worktree_diff_sha256": hashlib.sha256(b"").hexdigest(), "untracked": [],
            "packages": [{"file": f, "sha256": digest(out / f)} for f in files],
            "sboms": [{"file": f"{f}.cdx.json", "sha256": digest(out / f"{f}.cdx.json")} for f in files],
            "whats_new": VERSION, "rehearsal": "ok",
        }  # fmt: skip
        (out / "manifest.json").write_text(json.dumps(manifest))
        return out

    def set_pairing(self, value: str) -> None:
        prefs = self.repo / "browser/branding/nulavio/pref/firefox-branding.js"
        prefs.parent.mkdir(parents=True, exist_ok=True)
        prefs.write_text(f'// other prefs\npref("nulavio.vault.phone.pairing", {value});\n')

    def commit_base(self, message: str) -> None:
        git = ["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", message], check=True)
        subprocess.run([*git, "push", "-q", "origin", "main"], check=True)
        self.base = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()

    def release_fpr(self) -> str:
        public = self.repo / "site" / "keys" / "nulavio-packages.asc"
        key = subprocess.run(["gpg", "--quiet", "--with-colons", "--show-keys", str(public)],
                             capture_output=True, text=True, check=True).stdout  # fmt: skip
        return next(line.split(":")[9] for line in key.splitlines() if line.startswith("fpr:"))


class PublishReleaseTest(RehearsalRepo, unittest.TestCase):
    """publish_release.sh refuses a rehearsal without its .deb before it signs or stages anything."""

    def publish(self, out: Path, **env: str) -> subprocess.CompletedProcess:
        public = self.repo / "site" / "keys" / "nulavio-packages.asc"
        key = subprocess.run(["gpg", "--quiet", "--with-colons", "--show-keys", str(public)],
                             capture_output=True, text=True, check=True).stdout  # fmt: skip
        fpr = next(line.split(":")[9] for line in key.splitlines() if line.startswith("fpr:"))
        env = self.stubs.env(NULAVIO_KMS_KEY_ID="alias/test", NULAVIO_PUBLISH_REF="origin/main", GNUPGHOME=str(self.tmp), **env)
        command = [self.repo / "scripts/release/publish_release.sh", out, fpr, self.tmp / f"{out.name}-stage"]
        return subprocess.run(["bash", *map(str, command)], env=env, capture_output=True, text=True, check=False)

    @requires_gpg
    def test_a_rehearsal_without_its_deb_is_refused_before_anything_is_staged(self):  # mutation 7
        run = self.publish(self.rehearsal("no-deb", with_deb=False))
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("publish_release: the rehearsal has no .deb", run.stderr)
        self.assertFalse((self.tmp / "no-deb-stage").exists())
        self.assertEqual(self.stubs.log.read_text(), "", "nothing was signed or built")
        # The control: the same rehearsal with its .deb gets past that point, to the staging directory
        # (and stops later, at the stand-in aws, which signs nothing).
        run = self.publish(self.rehearsal("with-deb", with_deb=True))
        self.assertNotIn("has no .deb", run.stderr)
        self.assertTrue((self.tmp / "with-deb-stage" / "github").is_dir(), run.stderr)
        self.assertNotEqual(run.returncode, 0)

    @requires_gpg
    def test_a_build_that_offers_pairing_is_not_published_without_the_signed_companion(self):  # mutation 10
        # ADR 0005's release order and ADR 0014: the page that offers to pair a phone ships with the app.
        prefs = self.repo / "browser/branding/nulavio/pref/firefox-branding.js"
        prefs.write_text('pref("nulavio.vault.phone.pairing_moved", true);\n')  # the pref can no longer be read
        self.commit_base("pairing unreadable")
        run = self.publish(self.rehearsal("pairing-unknown", with_deb=True))
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("cannot tell whether", run.stderr)
        self.set_pairing("true")
        self.commit_base("pairing on")
        run = self.publish(self.rehearsal("pairing-no-apk", with_deb=True))
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("offers phone pairing but no signed Companion APK", run.stderr)
        self.assertFalse((self.tmp / "pairing-no-apk-stage").exists())
        wrong = self.tmp / "companion.apk"
        wrong.write_bytes(b"apk")
        Path(f"{wrong}.cdx.json").write_text("{}")  # so the name alone is what is refused
        run = self.publish(self.rehearsal("pairing-wrong-name", with_deb=True), NULAVIO_COMPANION_APK=str(wrong))
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("is not a Companion APK with its SBOM", run.stderr)
        apk = self.tmp / "nulavio-companion-0.1.0.apk"
        apk.write_bytes(b"apk")
        Path(f"{apk}.cdx.json").write_text("{}")
        run = self.publish(self.rehearsal("pairing-apk", with_deb=True), NULAVIO_COMPANION_APK=str(apk))
        self.assertNotIn("Companion", run.stderr)
        self.assertTrue((self.tmp / "pairing-apk-stage" / "github").is_dir(), run.stderr)  # past the check


class CheckPublishedTest(AptCalls, unittest.TestCase):
    """check_published.sh passes only when both repositories install exactly the released version."""

    @classmethod
    def setUpClass(cls):
        cls.stubs = Stubs("nulavio-published-protections-")
        script(cls.stubs.bin / "curl", textwrap.dedent(f"""\
            import os, shutil, sys
            target = sys.argv[sys.argv.index("-o") + 1]
            dnf = any(arg.endswith("/rpm/nulavio.repo") for arg in sys.argv)
            mode = os.environ.get("STUB_CURL", "")
            if mode == ("repo-fails" if dnf else "fails"):
                sys.exit(22)
            shutil.copy({str(ROOT / "site" / "rpm" / "nulavio.repo")!r} if dnf else
                        {str(ROOT / "site" / "apt" / "nulavio.sources")!r}, target)
            if mode == ("repo-changed" if dnf else "changed"):
                open(target, "a").write("gpgkey=https://example.invalid/other.asc\\n" if dnf else "Trusted: yes\\n")
            """))  # fmt: skip

    @classmethod
    def tearDownClass(cls):
        cls.stubs.close()

    def check(self, dnf: str, apt: str, curl: str = "") -> subprocess.CompletedProcess:
        env = self.stubs.env(STUB_DNF=dnf, STUB_APT=apt, STUB_CURL=curl)
        return subprocess.run(["bash", str(RELEASE / "check_published.sh"), VERSION], env=env, capture_output=True,
                              text=True, check=False)  # fmt: skip

    def test_both_repositories_installing_the_release_pass(self):
        plain = self.check(VERSION, VERSION)  # rpm without a distribution tag
        self.assertEqual(plain.returncode, 0, plain.stdout + plain.stderr)
        run = self.check(f"{VERSION}.fc44", VERSION)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn(f"dnf (https://nulavio.net/rpm/nulavio.repo) installed nulavio {VERSION}.fc44", run.stdout)
        self.assertIn(f"APT (https://nulavio.net/apt/nulavio.sources) installed nulavio {VERSION}", run.stdout)

    def test_anything_but_the_released_version_fails(self):  # mutations 8 and 9
        cases = {
            "dnf, an older release": ("160.0-0.3.fc44", VERSION, "dnf"),
            "dnf, a longer release": ("160.0-0.41.fc44", VERSION, "dnf"),
            "dnf, an error message": ("dnf refused or failed", VERSION, "dnf"),
            "dnf, a sub-release": ("160.0-0.4.1.fc44", VERSION, "dnf"),
            "APT, a sub-release": (f"{VERSION}.fc44", "160.0-0.4.1", "APT"),
            "dnf, nothing": ("", VERSION, "dnf"),
            "APT, an older release": (f"{VERSION}.fc44", "160.0-0.3", "APT"),
            "APT, the RPM's form": (f"{VERSION}.fc44", f"{VERSION}.fc44", "APT"),
            "APT, an error message": (f"{VERSION}.fc44", "apt install failed", "APT"),
        }
        for case, (dnf, apt, failing) in cases.items():
            with self.subTest(case):
                run = self.check(dnf, apt)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn(f"check_published: the published {failing} ", run.stderr)
                self.assertIn(f"does not install {VERSION}", run.stderr)

    def test_an_unreachable_ubuntu_archive_fails_with_apts_own_lines(self):  # mutations 17 and 18
        # #1090: apt's warnings say which host and why; before, every attempt said only "apt failed (Ubuntu archive)".
        log = self.stubs.tmp / "apt-archive.log"
        log.touch()
        env = self.stubs.env(STUB_DNF=VERSION, STUB_PODMAN="run-apt", STUB_APT_FAILS="archive", STUB_LOG=str(log))
        run = subprocess.run(["bash", str(RELEASE / "check_published.sh"), VERSION], env=env, capture_output=True,
                             text=True, check=False)  # fmt: skip
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("APT (https://nulavio.net/apt/nulavio.sources), attempt 1: apt failed (Ubuntu archive)", run.stderr)
        self.assertIn(f"dists/devel/InRelease  {TIMED_OUT}", run.stderr)
        self.assertIn("E: Unable to locate package ca-certificates", run.stderr)
        self.assertIn(f"the published APT (https://nulavio.net/apt/nulavio.sources) repository does not install {VERSION}",
                      run.stderr)  # fmt: skip
        calls = self.apt_calls(log)
        self.assertEqual(len(calls), 20)  # update and install, ten attempts
        self.assert_retried(calls)

    def test_a_download_that_times_out_is_named_without_dpkgs_lines(self):  # mutation 20
        # The short excerpt in each attempt's line is apt's error, not what dpkg printed before it.
        log = self.stubs.tmp / "apt-download.log"
        log.touch()
        env = self.stubs.env(STUB_DNF=VERSION, STUB_PODMAN="run-apt", STUB_APT_FAILS="download", STUB_LOG=str(log))
        run = subprocess.run(["bash", str(RELEASE / "check_published.sh"), VERSION], env=env, capture_output=True,
                             text=True, check=False)  # fmt: skip
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("attempt 1: apt failed (Ubuntu archive)", run.stderr)
        self.assertIn(f"xz-utils_5.8.1-1_amd64.deb  {TIMED_OUT}", run.stderr)
        for noise in DPKG_NOISE:
            self.assertNotIn(noise, run.stderr)

    def test_a_published_source_file_that_is_not_the_reviewed_one_fails(self):
        for mode in ("changed", "fails"):
            with self.subTest(mode=mode):
                run = self.check(f"{VERSION}.fc44", VERSION, curl=mode)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn("the published APT", run.stderr)

    def test_a_published_repository_file_that_is_not_the_reviewed_one_fails(self):
        # #327: a gpgkey= or baseurl= that is not the reviewed one fails as the APT source file does.
        for mode, why in (("repo-changed", "the published file is not site/rpm/nulavio.repo"),
                          ("repo-fails", "the file could not be fetched")):  # fmt: skip
            with self.subTest(mode=mode):
                run = self.check(f"{VERSION}.fc44", VERSION, curl=mode)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn(f"dnf (https://nulavio.net/rpm/nulavio.repo), attempt 1: {why}", run.stderr)
                self.assertIn("the published dnf", run.stderr)


@requires_gpg("gpgconf")
class SignScriptsNeedACheckedRehearsalTest(RehearsalRepo, unittest.TestCase):
    """sign_repo.sh and sign_apt_repo.sh, run by hand, sign only what publish_release.sh would (#292)."""

    SCRIPTS = (("sign_repo.sh", "sign_repo"), ("sign_apt_repo.sh", "sign_apt_repo"))

    def setUp(self):
        super().setUp()
        home = self.tmp / "gnupg"
        home.mkdir(mode=0o700)
        gpg = ["gpg", "--homedir", str(home), "--batch", "--pinentry-mode", "loopback", "--passphrase", ""]
        subprocess.run([*gpg, "--quick-gen-key", "Throwaway <other@example.invalid>", "rsa2048", "sign", "never"],
                       capture_output=True, check=True)  # fmt: skip
        listing = subprocess.run([*gpg, "--with-colons", "--list-keys"], capture_output=True, text=True, check=True).stdout
        self.other_fpr = next(line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:"))
        self.other_key = self.tmp / "other.asc"
        self.other_key.write_bytes(subprocess.run([*gpg, "--armor", "--export"], capture_output=True, check=True).stdout)
        subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"], capture_output=True, check=False)

    def sign(self, script: str, out_name: str, fpr: str, **env: str) -> subprocess.CompletedProcess:
        given = {"NULAVIO_PUBLIC_KEY": str(self.repo / "site/keys/nulavio-packages.asc"), **env}
        env = self.stubs.env(NULAVIO_KMS_KEY_ID="alias/test", NULAVIO_APT_IMAGE=IMAGE, NULAVIO_PUBLISH_REF="origin/main", **given)
        for name in ("NULAVIO_RELEASE_MANIFEST", "NULAVIO_TEST_AWS_DIR"):
            if name not in given:
                env.pop(name, None)
        command = [self.repo / "scripts/release" / script, self.tmp / "rehearsal" / "packages", self.tmp / out_name, fpr]
        return subprocess.run(["bash", *map(str, command)], env=env, capture_output=True, text=True, check=False)

    def assert_refused_before_signing(self, run: subprocess.CompletedProcess, words: str) -> None:
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn(words, run.stderr)
        self.assertEqual(self.stubs.log.read_text(), "", "a container or the signer ran before the refusal")

    def test_the_release_key_and_a_real_kms_key_are_refused_without_a_manifest(self):  # mutation 12
        self.rehearsal("rehearsal", with_deb=True)
        for script, name in self.SCRIPTS:
            with self.subTest(script=script, key="release key"):
                run = self.sign(script, f"{name}-release", self.release_fpr(), NULAVIO_TEST_AWS_DIR=str(self.tmp))
                self.assert_refused_before_signing(run, f"{name}: the release key signs only a checked rehearsal")
            with self.subTest(script=script, key="real KMS"):
                # Any key, even one that is not the release key: a real KMS (no stand-in) holds only release keys.
                run = self.sign(script, f"{name}-kms", self.other_fpr, NULAVIO_PUBLIC_KEY=str(self.other_key))
                self.assert_refused_before_signing(run, f"{name}: the release key signs only a checked rehearsal")

    def test_a_rehearsal_that_does_not_pass_verify_is_refused_before_signing(self):  # mutation 11
        cases = {
            "uncommitted": ("untracked", ["browser/left-out.js"], "untracked"),
            "no notes": ("whats_new", None, "carry no notes"),
            "not newer": ("tag", None, "already exists"),
        }
        for case, (field, value, words) in cases.items():
            out = self.rehearsal("rehearsal", with_deb=True)
            manifest = json.loads((out / "manifest.json").read_text())
            if field == "tag":
                git = ["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
                subprocess.run([*git, "tag", f"v{VERSION}"], check=True)
            else:
                manifest[field] = value
            (out / "manifest.json").write_text(json.dumps(manifest))
            for script, name in self.SCRIPTS:
                with self.subTest(case=case, script=script):
                    run = self.sign(script, f"{name}-{case}", self.release_fpr(), NULAVIO_TEST_AWS_DIR=str(self.tmp),
                                    NULAVIO_RELEASE_MANIFEST=str(out / "manifest.json"))  # fmt: skip
                    self.assert_refused_before_signing(run, words)
            if field == "tag":
                subprocess.run(["git", "-C", str(self.repo), "tag", "-d", f"v{VERSION}"], capture_output=True, check=True)
            shutil.rmtree(out)

    def test_a_checked_rehearsal_gets_past_the_check(self):
        # The control: the same rehearsal, untouched, reaches the container step (a stand-in here).
        out = self.rehearsal("rehearsal", with_deb=True)
        for script, name in self.SCRIPTS:
            with self.subTest(script=script):
                run = self.sign(script, f"{name}-ok", self.release_fpr(), NULAVIO_TEST_AWS_DIR=str(self.tmp),
                                NULAVIO_RELEASE_MANIFEST=str(out / "manifest.json"))  # fmt: skip
                self.assertNotIn("release_manifest", run.stderr)
                self.assertNotIn("checked rehearsal", run.stderr)
                self.assertIn('"podman"', self.stubs.log.read_text(), run.stderr)
                self.stubs.log.write_text("")

    def gpg_home_with(self, *keys: Path) -> Path:
        """A GnuPG home holding only these public keys, its agent started (the gpg-agent mode's set-up)."""
        # sign_repo.sh's gpg-agent mode starts the agent with gpg-connect-agent before it reads a key: without it each
        # case would stop there, and the unreadable-key one would pass for the wrong reason (#1138).
        require(self, "gpg-connect-agent")
        home = Path(tempfile.mkdtemp(prefix="nulavio-gpgmode-", dir=self.tmp))
        home.chmod(0o700)
        for key in keys:
            subprocess.run(
                ["gpg", "--homedir", str(home), "--batch", "--quiet", "--import", str(key)], capture_output=True, check=True
            )
        self.addCleanup(
            subprocess.run, ["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"], capture_output=True, check=False
        )
        return home

    def sign_gpg_mode(self, out_name: str, key: str, home: Path, **env: str) -> subprocess.CompletedProcess:
        env = self.stubs.env(GNUPGHOME=str(home), NULAVIO_PUBLISH_REF="origin/main", **env)
        for name in ("NULAVIO_KMS_KEY_ID", "NULAVIO_RELEASE_MANIFEST", "NULAVIO_TEST_AWS_DIR"):
            if name not in env or name == "NULAVIO_KMS_KEY_ID":
                env.pop(name, None)
        command = [self.repo / "scripts/release/sign_repo.sh", self.tmp / "rehearsal" / "packages", self.tmp / out_name, key]
        return subprocess.run(["bash", *map(str, command)], env=env, capture_output=True, text=True, check=False)

    def test_the_gpg_agent_mode_refuses_the_release_key_without_a_manifest(self):  # mutation 13
        self.rehearsal("rehearsal", with_deb=True)
        home = self.gpg_home_with(self.repo / "site/keys/nulavio-packages.asc")
        for given in (self.release_fpr(), self.release_fpr().lower()):
            with self.subTest(key=given):
                run = self.sign_gpg_mode(f"gpg-{given[:6]}", given, home)
                self.assert_refused_before_signing(run, "sign_repo: the release key signs only a checked rehearsal")

    def test_the_gpg_agent_mode_takes_only_a_full_fingerprint(self):  # mutation 15
        # An e-mail or a short id can name more than one key: what is exported need not be what signs.
        self.rehearsal("rehearsal", with_deb=True)
        home = self.gpg_home_with(self.other_key, self.repo / "site/keys/nulavio-packages.asc")
        for given in ("other@example.invalid", self.other_fpr[-16:]):
            with self.subTest(key=given):
                run = self.sign_gpg_mode(f"gpg-short-{given[:5]}", given, home)
                self.assert_refused_before_signing(run, "give the full 40-character fingerprint")

    def test_an_unreadable_release_key_stops_the_check_instead_of_passing_it(self):  # mutation 16
        self.rehearsal("rehearsal", with_deb=True)
        home = self.gpg_home_with(self.repo / "site/keys/nulavio-packages.asc")
        fpr = self.release_fpr()
        (self.repo / "site/keys/nulavio-packages.asc").unlink()
        run = self.sign_gpg_mode("gpg-unreadable", fpr, home)
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(self.stubs.log.read_text(), "", "a container ran though the release key could not be read")

    def test_a_manifest_that_is_not_the_rehearsals_is_refused(self):  # mutation 14
        out = self.rehearsal("rehearsal", with_deb=True)
        other = out / "other.json"
        other.write_text((out / "manifest.json").read_text())
        for script, name in self.SCRIPTS:
            with self.subTest(script=script):
                run = self.sign(script, f"{name}-other", self.release_fpr(), NULAVIO_TEST_AWS_DIR=str(self.tmp),
                                NULAVIO_RELEASE_MANIFEST=str(other))  # fmt: skip
                self.assert_refused_before_signing(run, "is not a rehearsal's manifest.json")


@requires_gpg("gpgconf")
class GpgAgentModeGateTest(unittest.TestCase):
    """Review of #1138: without gpg-connect-agent, sign_repo.sh's gpg-agent mode stops before it reads a key. Its three
    cases are then skipped (an error under NULAVIO_REQUIRE_GPG=1), not failed, and not passed for the wrong reason."""

    CASES = (
        "test_the_gpg_agent_mode_refuses_the_release_key_without_a_manifest",
        "test_the_gpg_agent_mode_takes_only_a_full_fingerprint",
        "test_an_unreadable_release_key_stops_the_check_instead_of_passing_it",
    )

    def test_the_gpg_agent_cases_need_gpg_connect_agent(self):
        real = shutil.which
        knob = "NULAVIO_REQUIRE_GPG"
        outside = {name: value for name, value in os.environ.items() if name != knob}
        for given in ({}, {knob: "1"}):
            with self.subTest(knob=given):
                result = unittest.TestResult()
                with (
                    mock.patch.dict(os.environ, outside | given, clear=True),
                    mock.patch.object(shutil, "which", lambda name: None if name == "gpg-connect-agent" else real(name)),
                ):
                    unittest.TestSuite(map(SignScriptsNeedACheckedRehearsalTest, self.CASES)).run(result)
                self.assertEqual(result.failures, [])
                if given:
                    self.assertEqual(result.skipped, [])
                    self.assertEqual(len(result.errors), len(self.CASES), result.errors)
                    for _, trace in result.errors:
                        self.assertIn(f"{knob}=1 but gpg-connect-agent not on PATH", trace)
                else:
                    self.assertEqual(result.errors, [])
                    self.assertEqual([why for _, why in result.skipped], [f"needs gpg-connect-agent (CI sets {knob}=1)"] * 3)


if __name__ == "__main__":
    unittest.main()
