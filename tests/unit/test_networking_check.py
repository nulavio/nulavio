"""The engine's networking check, read from a build's Rust library (scripts/build/networking_check.py, #430)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "build"))
sys.path.insert(0, str(ROOT / "tests" / "lib"))

import networking_check as nc  # noqa: E402
import networking_fixture  # noqa: E402

VERSION = "199.0"
DIGEST = "ab" * 32
ENGINE = {"firefox": VERSION, "source_sha256": DIGEST}
# The engine's own file, as far as this reads it.
CHECK_BINARY = """
def check_networking(binary):
    retcode = 0
    networking_functions = set([
        # socketpair is not concerning; it is restricted to AF_UNIX
        "recv",
        "send",
        "gethostbyname",
        "gethostbyaddr",
        "gethostent",
        "sethostent",
        "endhostent",
        "getservbyname",
        "getprotobyname",
        "getprotoent",
    ])
    socket_functions = set(["connect", "accept", "listen"])
    return retcode
"""
CONFIG = """#!/usr/bin/python
from mozbuild.configure.constants import *
defines = {   'ACCESSIBILITY': '1'}
substs = {   'ACCESSIBILITY': '1',
    'OS_ARCH': 'Linux',
    'OS_TARGET': OS('GNU'),
    'RUSTC': '/usr/bin/rustc',
    'RUSTC_COMMIT': 'b940084d7eb6a299eb4bfeb8e34901bc051e7ac4',
    'RUSTC_VERSION': '1.99.0',
    'RUST_LTO_CFLAGS': [],
    'RUST_LTO_ELIGIBLE': '1',%s
    'top_srcdir': '/src'}
"""


# The compiler the fixture's config.status names.
COMPILER = {"rustc_version": "1.99.0", "rustc_commit": "b940084d7eb6a299eb4bfeb8e34901bc051e7ac4"}


def readelf_text(*imports: str, undefined: int = 1500, defined_at_zero: tuple[str, ...] = ()) -> str:
    """`readelf --wide --syms` of an archive: a header, defined symbols, and undefined ones (Ndx UND, value 0)."""
    lines = ["", "File: libgkrust.a(gkrust.o)", "", "Symbol table '.symtab' contains 9 entries:",
             "   Num:    Value          Size Type    Bind   Vis      Ndx Name"]  # fmt: skip
    lines.append("     0: 0000000000000000     0 NOTYPE  LOCAL  DEFAULT  UND ")
    lines.append("     1: 0000000000001040   312 FUNC    GLOBAL DEFAULT    4 _ZN6gkrust4mainE")
    for index, name in enumerate(defined_at_zero):
        lines.append(f"     {index + 2}: 0000000000000000    24 FUNC    GLOBAL DEFAULT    7 {name}")
    names = ["read", "write", "memcpy", *(f"extern_{n}" for n in range(undefined)), *imports]
    for index, name in enumerate(names):
        lines.append(f"  {index + 20}: 0000000000000000     0 NOTYPE  GLOBAL DEFAULT  UND {name}@GLIBC_2.2.5")
    return "\n".join(lines) + "\n"


class TreeCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nv-netcheck-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.tree = self.tmp / f"firefox-{VERSION}"
        # The checkout the build was made from, and the mozconfig build_nulavio.sh writes into the tree from it:
        # the release mozconfig, the variant, then the machine's own lines.
        self.repo = self.tmp / "repo"
        networking_fixture.write_inputs(self.repo)
        build = self.repo / "browser" / "build"
        self.tree.mkdir()
        (self.tree / "mozconfig").write_bytes(
            (build / "mozconfig").read_bytes()
            + (build / "mozconfig.no-lto").read_bytes()
            + b"\nmk_add_options MOZ_PARALLEL_BUILD=2\n"
        )
        patched = self.tree / networking_fixture.PATCHED_FILE  # the tree has the checkout's one patch applied
        patched.parent.mkdir(parents=True)
        patched.write_text(networking_fixture.PATCHED)
        check = self.tree / nc.CHECK_SOURCE
        check.parent.mkdir(parents=True)
        check.write_text(CHECK_BINARY)
        (self.tree / ".nulavio-source-sha256").write_text(DIGEST + "\n")
        objdir = self.tree / "obj-nulavio"
        (objdir / "x86_64-unknown-linux-gnu" / "release").mkdir(parents=True)
        self.config = objdir / "config.status"
        self.config.write_text(CONFIG % "")
        self.library = objdir / "x86_64-unknown-linux-gnu" / "release" / "libgkrust.a"
        self.library.write_bytes(b"!<arch>\n")
        now = time.time()
        os.utime(self.config, (now - 60, now - 60))
        self.output = readelf_text()
        self.calls: list[list[str]] = []

    def run_tool(self, argv, **_kwargs):
        self.calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=self.output, stderr="")

    def check(self, **more) -> dict:
        return nc.check(VERSION, self.tmp, engine=ENGINE, run=self.run_tool, which=lambda name: f"/usr/bin/{name}",
                        today="2026-11-16", repo=self.repo, **more)  # fmt: skip

    def refused(self) -> str:
        with self.assertRaises(nc.CannotCheck) as ctx:
            self.check()
        return str(ctx.exception)


class CheckTest(TreeCase):
    def test_a_library_that_imports_none_of_the_functions_passes(self):
        record = self.check()
        self.assertEqual((record["result"], record["firefox"], record["source_sha256"]), ("passed", VERSION, DIGEST))
        self.assertEqual(record["checked"], "2026-11-16")
        self.assertIn("networking_check.py", record["how"])
        self.assertIn("none of the engine's 10 networking functions", record["how"])
        self.assertEqual(self.calls, [["/usr/bin/readelf", "--wide", "--syms", str(self.library)]])  # an argument list
        # What was read, and what decided the build: the checkout's mozconfig, variant and patch stack.
        self.assertEqual(record["library_sha256"], nc.sha256(self.library))
        self.assertEqual(record["built_with"], nc.repository_inputs(self.repo))
        self.assertEqual(sorted(record["built_with"]), ["mozconfig_sha256", "patch_stack_sha256", "variant_sha256"])

    def test_a_build_made_from_another_mozconfig_is_refused(self):
        build = self.repo / "browser" / "build"
        for used in (
            b"ac_add_options --enable-release\n",  # the release mozconfig alone: no variant
            (build / "mozconfig.no-lto").read_bytes() + (build / "mozconfig").read_bytes(),  # the other way round
            b"ac_add_options --enable-debug\n" + (build / "mozconfig.no-lto").read_bytes(),  # another mozconfig
        ):
            (self.tree / "mozconfig").write_bytes(used)
            self.assertIn("is not this checkout's release mozconfig followed by mozconfig.no-lto", self.refused())
        (self.tree / "mozconfig").unlink()
        self.assertIn("cannot be compared", self.refused())
        self.assertEqual(self.calls, [])

    def test_a_tree_without_the_checkouts_whole_patch_stack_is_refused(self):
        patched = self.tree / networking_fixture.PATCHED_FILE
        patched.write_text(networking_fixture.UNPATCHED)  # built before the patch, or with another stack
        self.assertIn("has 0 of this checkout's 1 patches applied", self.refused())
        self.assertEqual(self.calls, [])
        self.assertEqual(patched.read_text(), networking_fixture.UNPATCHED)  # the check does not touch the tree
        patched.write_text(networking_fixture.PATCHED)
        self.assertEqual(self.check()["result"], "passed")
        self.assertEqual(patched.read_text(), networking_fixture.PATCHED)
        patched.unlink()
        self.assertIn("has 0 of this checkout's 1 patches applied", self.refused())

    def test_only_the_machines_own_lines_may_follow_the_variant(self):
        build = self.repo / "browser" / "build"
        base = (build / "mozconfig").read_bytes() + (build / "mozconfig.no-lto").read_bytes()
        machine = b"\nmk_add_options MOZ_PARALLEL_BUILD=16\nac_add_options CARGO=/nulavio-build/cargo_serial.sh\n"
        machine += b"ac_add_options CARGOFLAGS=--jobs=1\n"
        (self.tree / "mozconfig").write_bytes(base + machine)  # every line build_nulavio.sh adds
        self.assertEqual(self.check()["result"], "passed")
        others = (
            b"ac_add_options --enable-lto=cross\n",
            b"ac_add_options --enable-address-sanitizer\n",
            b'mk_add_options "export CARGO_RUSTCFLAGS=-Cpasses=x"\n',
            b"ac_add_options CARGO=/tmp/other.sh\n",
        )
        for extra in others:
            self.calls.clear()
            (self.tree / "mozconfig").write_bytes(base + machine + extra)
            self.assertIn("an option this does not know after the variant", self.refused())
            self.assertEqual(self.calls, [])

    def test_the_inputs_change_with_a_patch_the_series_or_a_mozconfig(self):
        first = nc.repository_inputs(self.repo)
        patches = self.repo / "browser" / "patches"
        (patches / "0001-example.patch").write_text("--- a/dom/y.cpp\n+++ b/dom/y.cpp\n")
        second = nc.repository_inputs(self.repo)
        self.assertNotEqual(first["patch_stack_sha256"], second["patch_stack_sha256"])
        (patches / "0002-more.patch").write_text("--- a/z\n+++ b/z\n")
        self.assertEqual(nc.repository_inputs(self.repo), second)  # not in the series: not in the stack
        (patches / "series").write_text("0001-example.patch\n0002-more.patch\n")
        self.assertNotEqual(nc.repository_inputs(self.repo)["patch_stack_sha256"], second["patch_stack_sha256"])
        (self.repo / "browser" / "build" / "mozconfig").write_text("ac_add_options --enable-lto=cross\n")
        self.assertNotEqual(nc.repository_inputs(self.repo)["mozconfig_sha256"], first["mozconfig_sha256"])
        (patches / "0002-more.patch").unlink()
        with self.assertRaises(OSError):
            nc.repository_inputs(self.repo)

    def test_a_library_that_imports_recv_fails(self):
        self.output = readelf_text("recv", "gethostbyname")
        record = self.check()
        self.assertEqual(record["result"], "failed")
        self.assertEqual(record["imported"], ["gethostbyname", "recv"])
        self.assertIn("it imports gethostbyname, recv", record["how"])

    def test_the_engines_rule_is_address_zero_also_for_a_defined_symbol(self):
        self.output = readelf_text(defined_at_zero=("send",))
        self.assertEqual(self.check()["imported"], ["send"])

    def test_the_names_come_from_the_tree_that_was_built(self):
        self.assertEqual(len(nc.listed_functions(self.tree)), 10)
        self.assertNotIn("connect", nc.listed_functions(self.tree))  # the engine keeps those for the crash monitor
        (self.tree / nc.CHECK_SOURCE).write_text("def check_networking(binary):\n    return main(binary)\n")
        self.assertIn("is not where it was", self.refused())
        (self.tree / nc.CHECK_SOURCE).unlink()
        self.assertIn("cannot be read", self.refused())

    def test_a_tree_that_is_not_the_pinned_release_is_refused(self):
        (self.tree / ".nulavio-source-sha256").write_text("cd" * 32)
        self.assertIn("not the release engine.json pins", self.refused())
        with self.assertRaises(nc.CannotCheck) as ctx:
            nc.check("198.0", self.tmp, engine=ENGINE, run=self.run_tool, which=lambda name: name, repo=self.repo)
        self.assertIn("engine.json pins Firefox 199.0, not 198.0", str(ctx.exception))
        (self.tree / ".nulavio-source-sha256").unlink()
        self.assertIn("not a source tree this project extracted", self.refused())

    def test_a_build_whose_library_says_nothing_is_refused(self):
        for extra, said in (
            ("\n    'MOZ_LTO_RUST_CROSS': '1',", "MOZ_LTO_RUST_CROSS"),  # the release build from #364 on
            ("\n    'MOZ_ASAN': '1',", "MOZ_ASAN"),
            ("\n    'MOZ_TSAN': '1',", "MOZ_TSAN"),
            ("\n    'RUST_SANCOV_FLAGS': ['-Cpasses=sancov'],", "RUST_SANCOV_FLAGS"),
            ("\n    'MOZ_PROFILE_GENERATE': '1',", "MOZ_PROFILE_GENERATE"),
        ):
            self.config.write_text(CONFIG % extra)
            os.utime(self.config, (time.time() - 60,) * 2)
            self.assertIn(said, self.refused(), extra)
        self.config.write_text((CONFIG % "").replace("    'RUST_LTO_ELIGIBLE': '1',", ""))
        os.utime(self.config, (time.time() - 60,) * 2)
        self.assertIn("without its own link-time optimisation", self.refused())
        self.config.write_text((CONFIG % "").replace("'OS_ARCH': 'Linux'", "'OS_ARCH': 'Darwin'"))
        os.utime(self.config, (time.time() - 60,) * 2)
        self.assertIn("'Darwin'", self.refused())
        self.assertEqual(self.calls, [])  # nothing was read

    def test_a_library_older_than_its_source_tree_is_refused(self):
        os.utime(self.library, (time.time() - 3600,) * 2)
        self.assertIn("older than the source tree", self.refused())

    def test_an_incremental_build_that_left_the_library_alone_is_read(self):
        # A build of a tree that is already there writes config.status again and links no new Rust library when
        # nothing asks for one: the first real pre-check was refused for exactly that.
        marker = self.tree / ".nulavio-source-sha256"
        os.utime(marker, (time.time() - 7200,) * 2)
        os.utime(self.library, (time.time() - 3600,) * 2)
        os.utime(self.config, None)  # now
        self.assertEqual(self.check()["result"], "passed")

    def test_a_reading_that_looks_empty_is_refused_not_passed(self):
        for output in (
            "",
            readelf_text(undefined=20),
            readelf_text().replace(" read@", " r3ad@").replace(" write@", " wr1te@").replace(" memcpy@", " m3mcpy@"),
        ):
            self.output = output
            self.assertIn("looks empty", self.refused())

    def test_no_library_two_libraries_or_no_readelf_is_refused(self):
        other = self.library.parents[2] / "aarch64-unknown-linux-gnu" / "release"
        other.mkdir(parents=True)
        (other / "libgkrust.a").write_bytes(b"!<arch>\n")
        self.assertIn("found 2", self.refused())
        shutil.rmtree(other.parent)
        with self.assertRaises(nc.CannotCheck) as ctx:
            nc.check(VERSION, self.tmp, engine=ENGINE, run=self.run_tool, which=lambda _name: None, repo=self.repo)
        self.assertIn("no readelf", str(ctx.exception))
        self.library.unlink()
        self.assertIn("found 0", self.refused())

    def test_config_status_is_read_and_never_run(self):
        # The path goes in as a Python literal of a shell-quoted command, so any TMPDIR keeps config.status valid Python
        # whose run would make the marker (#1004).
        touch = f"touch {shlex.quote(str(self.tmp / 'ran'))}"
        self.config.write_text(f"import os\nos.system({touch!r})\n" + CONFIG % "")
        os.utime(self.config, (time.time() - 60,) * 2)
        self.assertEqual(self.check()["result"], "passed")
        self.assertFalse((self.tmp / "ran").exists())


class MainTest(TreeCase):
    def main(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        record = self.tmp / "networking-check.json"
        engine = self.tmp / "engine.json"
        engine.write_text(json.dumps(ENGINE))
        for path in nc.READ_WITH:  # what makes the reading, where main() looks for it (ROOT is this directory here)
            (self.tmp / path).parent.mkdir(parents=True, exist_ok=True)
            (self.tmp / path).write_text(f"# {path}\n")
        real_check = nc.check
        with (
            mock.patch.object(nc, "RECORD", record),
            mock.patch.object(nc, "ENGINE", engine),
            mock.patch.object(nc, "ROOT", self.tmp),
            mock.patch.object(nc, "check", lambda *a, **k: real_check(*a, repo=self.repo, **k)),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = nc.main([VERSION, "--work", str(self.tmp), *args], run=self.run_tool, which=lambda name: f"/usr/bin/{name}")
        return code, out.getvalue(), err.getvalue()

    def test_a_pass_is_printed_and_written_only_when_asked(self):
        code, out, _ = self.main()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["result"], "passed")
        self.assertNotIn("imported", json.loads(out))
        self.assertFalse((self.tmp / "networking-check.json").exists())
        code, out, _ = self.main("--write")
        self.assertEqual(code, 0)
        written = json.loads((self.tmp / "networking-check.json").read_text())
        self.assertEqual((written["firefox"], written["source_sha256"], written["result"]), (VERSION, DIGEST, "passed"))

    def test_a_finding_exits_1_names_the_functions_and_writes_nothing(self):
        self.output = readelf_text("recv")
        code, out, err = self.main("--write")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("FAILED: the Rust library imports recv", err)
        self.assertFalse((self.tmp / "networking-check.json").exists())

    def test_the_claim_is_the_same_bytes_from_a_reading_and_from_the_checkout(self):
        claim_file = self.tmp / "out" / "claim.json"
        code, _out, _err = self.main("--claim-out", str(claim_file))
        self.assertEqual(code, 0)
        from_reading = claim_file.read_bytes()
        read_with = nc.repository_reader(self.tmp)  # the reader, the build script and the workflow main() saw
        expected = nc.claim(VERSION, DIGEST, nc.repository_inputs(self.repo), read_with, COMPILER)
        self.assertEqual(from_reading, expected)
        self.assertTrue(from_reading.endswith(b"\n"))
        statement = json.loads(from_reading)
        self.assertEqual(
            sorted(statement), ["built_with", "claim", "compiled_with", "firefox", "read_with", "result", "source_sha256"]
        )
        self.assertEqual(sorted(statement["read_with"]), sorted(nc.READ_WITH))
        self.assertEqual(statement["compiled_with"], COMPILER)  # the compiler the build's own configuration names
        self.assertEqual((statement["claim"], statement["result"]), ("nulavio-rust-networking-check/v2", "passed"))
        # Nothing a second build of the same inputs would change: no date, no library digest, no counts.
        for word in (b"checked", b"library_sha256", b"how", b"symbols"):
            self.assertNotIn(word, from_reading)
        # Any other release, source or input is another claim.
        inputs = nc.repository_inputs(self.repo)
        self.assertNotEqual(nc.claim("200.0", DIGEST, inputs, read_with, COMPILER), expected)
        self.assertNotEqual(nc.claim(VERSION, "cd" * 32, inputs, read_with, COMPILER), expected)
        self.assertNotEqual(nc.claim(VERSION, DIGEST, {**inputs, "patch_stack_sha256": "0" * 64}, read_with, COMPILER), expected)
        # A reader, a build script or a workflow that changed is another claim: an older attestation does not fit.
        for path in nc.READ_WITH:
            self.assertNotEqual(nc.claim(VERSION, DIGEST, inputs, {**read_with, path: "0" * 64}, COMPILER), expected, path)
        # Another Rust compiler is another claim (#472): the next version, or the same version from another commit.
        for other in ({**COMPILER, "rustc_version": "1.99.1"}, {**COMPILER, "rustc_commit": "0" * 40}):
            self.assertNotEqual(nc.claim(VERSION, DIGEST, inputs, read_with, other), expected, other)
        # The record the reading prints or writes says nothing of the compiler: it belongs to a machine and a day.
        self.assertNotIn("compiled_with", json.loads(self.main()[1]))

    def test_the_expected_claim_takes_only_the_compiler_from_the_file_it_is_given(self):
        claim_file = self.tmp / "out" / "claim.json"
        self.assertEqual(self.main("--claim-out", str(claim_file))[0], 0)
        made = claim_file.read_bytes()
        # Without a build: everything from the checkout, the compiler from a claim or a manifest.
        code, _out, err = self.main("--expected-claim")
        self.assertEqual(code, 2)
        self.assertIn("--compiler-from", err)
        handed = self.tmp / "handed.json"
        # A file that says more than the compiler: another release, another result. None of it is taken.
        handed.write_text(json.dumps({"compiled_with": COMPILER, "firefox": "1.0", "result": "failed", "read_with": {}}))
        out = io.BytesIO()
        with (
            mock.patch.object(nc, "ENGINE", self.tmp / "engine.json"),
            mock.patch.object(nc, "ROOT", self.tmp),
            mock.patch.object(nc, "repository_inputs", lambda _root: nc.inputs(lambda path: (self.repo / path).read_bytes())),
            mock.patch.object(sys, "stdout", SimpleNamespace(buffer=out)),
        ):
            self.assertEqual(nc.main([VERSION, "--expected-claim", "--compiler-from", str(handed)]), 0)
        self.assertEqual(out.getvalue(), made)
        self.assertEqual(self.calls[1:], [])  # one reading, for --claim-out; none for the expected claim
        # A compiler in a form rustc does not report is refused, whatever else the file says.
        for bad in (
            {"rustc_version": "1.99.0; rm -rf /", "rustc_commit": COMPILER["rustc_commit"]},
            {"rustc_version": "1.99.0", "rustc_commit": "b940084"},
            {"rustc_version": "1.99.0"},
            {"rustc_version": 1.99, "rustc_commit": COMPILER["rustc_commit"]},
            "rustc 1.99.0",
            None,
        ):
            with self.subTest(compiled_with=bad):
                handed.write_text(json.dumps({"compiled_with": bad}))
                code, out_text, err = self.main("--expected-claim", "--compiler-from", str(handed))
                self.assertEqual((code, out_text), (2, ""))
                self.assertIn("Rust compiler", err)
        handed.write_text("not json")
        self.assertEqual(self.main("--expected-claim", "--compiler-from", str(handed))[0], 2)

    def test_a_build_that_does_not_name_its_compiler_is_not_read(self):
        # The engine's configure writes both values; a tree without them is not a build this can vouch for.
        for line in ("    'RUSTC_VERSION': '1.99.0',\n", "    'RUSTC_COMMIT': 'b940084d7eb6a299eb4bfeb8e34901bc051e7ac4',\n"):
            with self.subTest(missing=line.strip()):
                self.config.write_text((CONFIG % "").replace(line, ""))
                code, out, err = self.main("--write")
                self.assertEqual((code, out), (2, ""))
                self.assertIn("Rust compiler", err)
                self.assertFalse((self.tmp / "networking-check.json").exists())
        # A distribution's rustc that reports no commit: the engine's configure writes "unknown", and that is kept.
        self.config.write_text((CONFIG % "").replace("b940084d7eb6a299eb4bfeb8e34901bc051e7ac4", "unknown"))
        claim_file = self.tmp / "out" / "claim.json"
        self.assertEqual(self.main("--claim-out", str(claim_file))[0], 0)
        self.assertEqual(
            json.loads(claim_file.read_text())["compiled_with"], {"rustc_version": "1.99.0", "rustc_commit": "unknown"}
        )

    def test_a_reading_that_fails_or_cannot_be_made_writes_no_claim(self):
        claim_file = self.tmp / "out" / "claim.json"
        self.output = readelf_text("recv")
        self.assertEqual(self.main("--claim-out", str(claim_file))[0], 1)
        self.assertFalse(claim_file.exists())
        self.output = readelf_text()
        self.library.unlink()
        self.assertEqual(self.main("--claim-out", str(claim_file))[0], 2)
        self.assertFalse(claim_file.exists())

    def test_inputs_prints_what_an_accepted_record_must_carry_without_a_build(self):
        out = io.StringIO()
        with mock.patch.object(nc, "ROOT", self.repo), contextlib.redirect_stdout(out):
            self.assertEqual(nc.main([VERSION, "--inputs"], run=self.run_tool, which=lambda name: name), 0)
        self.assertEqual(json.loads(out.getvalue()), nc.repository_inputs(self.repo))
        self.assertEqual(self.calls, [])  # nothing was read

    def test_what_cannot_be_checked_exits_2_and_writes_nothing(self):
        self.library.unlink()
        code, out, err = self.main("--write")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("not checked", err)
        self.assertFalse((self.tmp / "networking-check.json").exists())


class RealArchiveTest(unittest.TestCase):
    """The reading against real object files: one archive that calls recv, one that does not.

    Not skipped where a tool is missing: it is the one test that reads what readelf really prints, and a skip
    would let the suite pass without it. It needs readelf and ar (binutils) and a C compiler."""

    def setUp(self):
        missing = [tool for tool in ("readelf", "ar", "cc") if not shutil.which(tool)]
        self.assertEqual(missing, [], "install binutils and a C compiler: this test is not optional")

    def archive(self, tmp: Path, name: str, body: str) -> Path:
        source = tmp / f"{name}.c"
        source.write_text(body)
        subprocess.run(["cc", "-c", "-o", str(tmp / f"{name}.o"), str(source)], check=True, capture_output=True)
        subprocess.run(["ar", "rcs", str(tmp / f"lib{name}.a"), str(tmp / f"{name}.o")], check=True, capture_output=True)
        return tmp / f"lib{name}.a"

    def test_recv_is_seen_in_a_real_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            includes = "#include <sys/socket.h>\n#include <unistd.h>\n"
            calls = includes + "long f(int s, void *b) { return recv(s, b, 1, 0) + write(s, b, 1); }\n"
            quiet = "#include <unistd.h>\nlong f(int s, void *b) { return write(s, b, 1); }\n"
            _, at_zero, undefined = nc.symbols(nc.read_library(self.archive(Path(tmp), "calls", calls)))
            self.assertIn("recv", at_zero)
            self.assertLessEqual({"recv", "write"}, undefined)
            _, at_zero, undefined = nc.symbols(nc.read_library(self.archive(Path(tmp), "quiet", quiet)))
            self.assertNotIn("recv", at_zero)
            self.assertIn("write", undefined)


if __name__ == "__main__":
    unittest.main()
