"""#1126: the unit tests that drive the host's GnuPG fail, never skip, in CI.

`requires_gpg` and `require` (tests/lib/gpg_tool.py) skip such a test where `gpg` (or a tool it also needs) is
missing, and fail it under NULAVIO_REQUIRE_GPG=1, which CI's unit job sets. No unit test may look a GnuPG tool up on
its own: a `shutil.which("gpg")` of a module's own ignores the knob and would skip silently on a runner without GnuPG
(I12).

What this cannot see: a test that reaches gpg without looking it up first (a script it runs, a mixin's helper) and has
no gate at all. It would fail where gpg is missing, not skip, which is the safe side; the per-file counts below keep the
gates of #1126 from being dropped.

A GnuPG home's folder comes from gpg_tool.gnupg_base() or short_tempdir() (#1134), so that gpg-agent's socket path fits
under a long TMPDIR: GnupgFolderTest models one, and counts those calls in the files that make a home.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
from pathlib import Path
from typing import ClassVar
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "lib"))

import gpg_tool  # noqa: E402
from child_env import child_env  # noqa: E402
from gpg_tool import KNOB, TOOLS, require, requires_gpg  # noqa: E402

UNIT = ROOT / "tests" / "unit"
# Test classes that launch a GnuPG tool their gate does not name, and why that is right (#1138).
UNDECLARED = {
    # Its class cleanup runs gpgconf only to stop an agent, passing over a gpgconf that is missing or cannot run; the
    # gpg-agent case that needs gpgconf asks for it with require(self, *AGENT_TOOLS).
    ("test_release_package_manager_logs.py", "SignRepoTest"): {"gpgconf"},
    # Its trace tests write gpg's argument list into a sys.audit("subprocess.Popen", ...) event to check how the
    # trace reads it (#803); no GnuPG tool is started.
    ("test_site.py", "SiteWorkflowTest"): {"gpg"},
}


def own_gpg_lookup_calls(tree: ast.AST) -> Iterator[ast.Call]:
    """Each `which(<GnuPG tool>)` call (shutil.which, or a bare which)."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            (isinstance(func, ast.Attribute) and func.attr == "which") or (isinstance(func, ast.Name) and func.id == "which")
        ):
            continue
        first = node.args[:1] + [k.value for k in node.keywords if k.arg == "cmd"]
        if any(isinstance(a, ast.Constant) and a.value in TOOLS for a in first):
            yield node


def own_gpg_lookups(source: str) -> dict[str, str]:
    """Each lookup's location and context -> the call as written in the source."""
    tree = ast.parse(source)
    decorators = {
        call: f"{node.name} decorator"
        for node in ast.walk(tree)
        for decorator in getattr(node, "decorator_list", [])
        for call in own_gpg_lookup_calls(decorator)
    }
    return {
        f"{call.lineno}:{call.col_offset + 1} ({decorators.get(call, 'outside a decorator')})": (
            ast.get_source_segment(source, call) or ast.dump(call)
        )
        for call in own_gpg_lookup_calls(tree)
    }


def launched(node: ast.AST) -> set[str]:
    """The GnuPG tools a command list under `node` starts: a list literal whose first item is the tool's name."""
    return {
        item.elts[0].value
        for item in ast.walk(node)
        if isinstance(item, ast.List) and item.elts and isinstance(item.elts[0], ast.Constant) and item.elts[0].value in TOOLS
    }


def named(node: ast.AST) -> set[str]:
    """The GnuPG tools the gates under `node` ask for: `gpg` for any gate, plus each tool a gate names as a literal."""
    tools = set()
    for item in ast.walk(node):
        args = []
        for deco in getattr(item, "decorator_list", []):
            target = deco.func if isinstance(deco, ast.Call) else deco
            if isinstance(target, ast.Name) and target.id == "requires_gpg":
                args += [None, *(deco.args if isinstance(deco, ast.Call) else [])]
        if isinstance(item, ast.Call) and is_require(item):
            args += [None, *item.args[1:]]
        tools |= {"gpg"} if args else set()
        tools |= {a.value for a in args if isinstance(a, ast.Constant)}
    return tools


def undeclared(source: str) -> dict[str, set[str]]:
    """Test class -> the GnuPG tools it (its methods, its cleanups) starts that no gate in it names. A class with no base
    is a mixin: the classes that use it are checked, not it."""
    return {
        node.name: missing
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ClassDef) and node.bases and (missing := launched(node) - named(node))
    }


def is_require(call: ast.Call) -> bool:
    func = call.func
    return (isinstance(func, ast.Name) and func.id == "require") or (
        isinstance(func, ast.Attribute) and func.attr == "require" and getattr(func.value, "id", "") == "gpg_tool"
    )


def gated(source: str) -> int:
    """How many tests go through the helper: each `requires_gpg` decorator, bare or called, and each `require(` call."""
    count = 0
    for node in ast.walk(ast.parse(source)):
        for deco in getattr(node, "decorator_list", []):
            target = deco.func if isinstance(deco, ast.Call) else deco
            if isinstance(target, ast.Name) and target.id == "requires_gpg":
                count += 1
        if isinstance(node, ast.Call) and is_require(node):
            count += 1
    return count


class NoUnitTestGatesOnGpgByItselfTest(unittest.TestCase):
    def test_no_unit_test_looks_a_gnupg_tool_up_by_itself(self):
        found = {}
        for path in sorted(UNIT.glob("test*.py")):
            if path.name == "test_gpg_tool.py":  # its own examples below
                continue
            source = path.read_text(encoding="utf-8")
            lookups = own_gpg_lookups(source)
            if lookups:
                found[path.name] = lookups
        self.assertEqual(found, {})

    def test_each_test_class_names_the_gnupg_tools_it_runs(self):
        """Review of #1138: a class that runs gpgconf (to stop its agent) or gpgv on a gate that names only gpg passes
        the gate where gpg alone is there, then errors in its cleanup or a test instead of being skipped or refused."""
        found = {}
        for path in sorted(UNIT.glob("test*.py")):
            if path.name == "test_gpg_tool.py":
                continue
            for cls, missing in undeclared(path.read_text(encoding="utf-8")).items():
                if missing - UNDECLARED.get((path.name, cls), set()):
                    found[f"{path.name}:{cls}"] = sorted(missing)
        self.assertEqual(found, {})
        for (module, cls), tools in UNDECLARED.items():  # an exception that no longer applies goes
            with self.subTest(module=module, cls=cls):
                self.assertEqual(undeclared((UNIT / module).read_text(encoding="utf-8")).get(cls), tools)

    def test_the_gates_of_1126_go_through_the_helper(self):
        """Not vacuous: the classes and tests the issue lists, each still gated, through the helper."""
        known = {
            "test_signatures.py": 2,
            "test_openpgp_sign.py": 2,
            "test_release_script_protections.py": 5,
            "test_kms_import_key.py": 1,
            "test_release_manifest.py": 1,
            "test_ai_review.py": 1,
            "test_release_package_manager_logs.py": 5,
            "test_site.py": 1,
        }
        for module, count in known.items():
            with self.subTest(module):
                self.assertGreaterEqual(gated((UNIT / module).read_text(encoding="utf-8")), count)

    def test_the_detectors_flag_a_lookup_of_its_own_and_leave_the_rest(self):
        source = (
            "import shutil, unittest\n"
            "from shutil import which\n"
            "@unittest.skipUnless(shutil.which('gpg') and shutil.which('gpgv'), 'needs gpg')\n"
            "class Own(unittest.TestCase):\n    pass\n"
            "class Inside(unittest.TestCase):\n"
            "    def test(self):\n        if which(cmd='gpgconf'):\n            pass\n"
            "@requires_gpg\nclass Bare(unittest.TestCase):\n    pass\n"
            "@requires_gpg('gpgconf')\nclass Called(unittest.TestCase):\n"
            "    @requires_gpg('gpgv')\n    def test(self):\n        require(self, 'gpg-connect-agent')\n"
            "        gpg_tool.require(self)\n"
            "class Other(unittest.TestCase):\n    def test(self):\n        shutil.which('git'); shutil.which(tool)\n"
        )
        self.assertEqual(
            own_gpg_lookups(source),
            {
                "3:22 (Own decorator)": "shutil.which('gpg')",
                "3:46 (Own decorator)": "shutil.which('gpgv')",
                "8:12 (outside a decorator)": "which(cmd='gpgconf')",
            },
        )
        self.assertEqual(gated(source), 5)

        decorators = {
            "multiline": (
                "@(unittest.skip if shutil.which('gpg')\n"
                "  else unittest.expectedFailure)\n"
                "class Multiline(unittest.TestCase):\n    pass\n"
            ),
            "stacked": (
                "@unittest.skipUnless(shutil.which('gpg'), 'needs gpg')\n"
                "@unittest.skipUnless(shutil.which('gpgv'), 'needs gpgv')\n"
                "class Stacked(unittest.TestCase):\n    pass\n"
            ),
            "repeated method names": (
                "class First(unittest.TestCase):\n"
                "    @unittest.skipUnless(shutil.which('gpg'), 'needs gpg')\n"
                "    def test_it(self):\n        pass\n"
                "class Second(unittest.TestCase):\n"
                "    @unittest.skipUnless(shutil.which('gpgv'), 'needs gpgv')\n"
                "    def test_it(self):\n        pass\n"
            ),
        }
        with tempfile.TemporaryDirectory() as directory, mock.patch(__name__ + ".UNIT", Path(directory)):
            example = Path(directory) / "test_example.py"
            for case, source in decorators.items():
                with self.subTest(case=case):
                    example.write_text(source, encoding="utf-8")
                    with self.assertRaises(AssertionError) as error:
                        self.test_no_unit_test_looks_a_gnupg_tool_up_by_itself()
                    message = str(error.exception)
                    self.assertNotIn("(outside a decorator)", message)
                    self.assertIn("shutil.which('gpg')", message)
                    if case != "multiline":
                        self.assertIn("shutil.which('gpgv')", message)

    def test_the_tool_detector_flags_a_tool_no_gate_names(self):
        source = (
            "@requires_gpg\nclass Short(unittest.TestCase):\n"
            "    @classmethod\n    def tearDownClass(cls):\n        subprocess.run(['gpgconf', '--kill', 'all'])\n"
            "    def test(self):\n        gpg = ['gpg', '--batch']\n        subprocess.run(['gpgv', 'x'])\n"
            "@requires_gpg('gpgconf')\nclass Named(unittest.TestCase):\n"
            "    def test(self):\n        subprocess.run(['gpgconf', '--kill', 'all'])\n"
            "class Inside(unittest.TestCase):\n    def test(self):\n        require(self, 'gpgv')\n"
            "        subprocess.run(['gpgv', 'x'])\n"
            "class Ungated(unittest.TestCase):\n    def test(self):\n        subprocess.run(['gpg', '--version'])\n"
            "class Mixin:\n    def key(self):\n        subprocess.run(['gpg', '--show-keys'])\n"
            "class Other(unittest.TestCase):\n    def test(self):\n        subprocess.run(['git', 'gpgconf'])\n"
        )
        self.assertEqual(undeclared(source), {"Short": {"gpgconf", "gpgv"}, "Ungated": {"gpg"}})


# #1134: the unit test files that make a GnuPG home, or run code that makes one through `tempfile`, and how many of
# those folders each takes from gnupg_base() or short_tempdir().
GNUPG_FOLDERS = {
    "test_signatures.py": 3,
    "test_openpgp_sign.py": 1,
    "test_kms_import_key.py": 1,
    "test_release_manifest.py": 2,
    "test_site.py": 1,
    "test_release_script_protections.py": 2,
    "test_ai_review.py": 1,
}


class GnupgFolderTest(unittest.TestCase):
    """#1134: where there is no /run/user/<uid> (a container, some CI runners), gpg-agent keeps its sockets in its GnuPG
    home and does not start when the longest socket path passes gpg_tool.SOCKET_PATH_MAX bytes. A long TMPDIR gave such
    paths, and the GnuPG tests failed before reaching what they check."""

    def setUp(self) -> None:
        # These cases model where a folder goes, not the host's /tmp: /tmp (and any path in it) reads as a folder the
        # tests can write in and run programs from, also on a host where it is read-only or noexec, and nothing is made
        # there. Real folders go under the TMPDIR this runs in; the cases that need /tmp refused say so themselves.
        template = os.statvfs(tempfile.gettempdir())
        real_statvfs, real_access = os.statvfs, os.access

        def in_tmp(path) -> bool:
            return os.fspath(path) == "/tmp" or os.fspath(path).startswith("/tmp/")

        def statvfs(path):
            if not in_tmp(path):
                return real_statvfs(path)
            return os.statvfs_result((*template[:8], template.f_flag & ~getattr(os, "ST_NOEXEC", 0), *template[9:]))

        def access(path, mode, *args, **kwargs):
            return True if in_tmp(path) else real_access(path, mode, *args, **kwargs)

        for name, fake in (("statvfs", statvfs), ("access", access)):
            patcher = mock.patch.object(os, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def long_tmpdir(self, extra: int) -> str:
        base = Path(tempfile.mkdtemp(prefix="nv-gpgdir-"))
        self.addCleanup(base.rmdir)
        long = base / ("x" * extra)
        long.mkdir()
        self.addCleanup(long.rmdir)
        return str(long)

    def test_a_home_below_a_long_tmpdir_goes_where_its_socket_fits(self):
        prefix, home = "nulavio-example-", "check-a-long-case-name/gnupg"
        deepest = len(os.fsencode(f"/{prefix}12345678/{home}/{gpg_tool.AGENT_SOCKET}"))
        self.assertEqual(gpg_tool.socket_tail(prefix, home), deepest)
        self.assertEqual(gpg_tool.socket_tail(prefix), len(os.fsencode(f"/{prefix}12345678/{gpg_tool.AGENT_SOCKET}")))
        long = self.long_tmpdir(80)  # with the tail, past the budget for any TMPDIR this module could start under
        self.assertGreater(len(os.fsencode(long)) + deepest, gpg_tool.SOCKET_PATH_MAX)
        with mock.patch.object(tempfile, "tempdir", long):
            base = gpg_tool.gnupg_base(prefix, home)
            self.assertEqual(base, "/tmp")
            socket = f"{base}/{prefix}12345678/{home}/{gpg_tool.AGENT_SOCKET}"  # where mkdtemp would put it
            self.assertLessEqual(len(os.fsencode(socket)), gpg_tool.SOCKET_PATH_MAX, socket)
            with gpg_tool.short_tempdir(prefix, home):  # code under test that calls tempfile by itself
                self.assertEqual(tempfile.gettempdir(), "/tmp")
            self.assertEqual(tempfile.gettempdir(), long)

    def test_a_tmpdir_with_room_is_kept_and_none_is_as_before(self):
        short = "/tmp/nv-short"  # short whatever TMPDIR this runs under (modelled, not made)
        with mock.patch.object(tempfile, "tempdir", short):
            self.assertEqual(gpg_tool.gnupg_base("nv-", "gnupg"), short)
            with gpg_tool.short_tempdir("nv-", "gnupg"):
                self.assertEqual(tempfile.gettempdir(), short)
            # No folder leaves room: TMPDIR as before, where gpg then fails and says why (not a skip).
            self.assertIsNone(gpg_tool.gnupg_base("nv-", "x" * gpg_tool.SOCKET_PATH_MAX))
            with gpg_tool.short_tempdir("nv-", "x" * gpg_tool.SOCKET_PATH_MAX):
                self.assertEqual(tempfile.gettempdir(), short)

    def test_a_tmpdir_that_cannot_be_written_is_passed_over(self):
        short = "/tmp/nv-short"
        with mock.patch.object(tempfile, "tempdir", short), mock.patch.object(os, "access", lambda path, mode: path != short):
            self.assertEqual(gpg_tool.gnupg_base("nv-", "gnupg"), "/tmp")

    def test_a_tmp_mounted_noexec_is_not_where_a_long_tmpdir_moves_to(self):
        """The folder around a home holds stand-ins and shims the cases run: under a long TMPDIR that can run them, a
        /tmp mounted noexec would stop them where they passed before. Then the folder stays under TMPDIR, as before."""
        long = self.long_tmpdir(80)
        real = os.statvfs

        def statvfs(path):
            found = real(path)
            if path != "/tmp":
                return found
            return os.statvfs_result((*found[:8], found.f_flag | os.ST_NOEXEC, *found[9:]))

        with mock.patch.object(tempfile, "tempdir", long):
            self.assertEqual(gpg_tool.gnupg_base("nv-", "gnupg"), "/tmp")
            with mock.patch.object(os, "statvfs", statvfs):
                self.assertFalse(gpg_tool.usable("/tmp"))
                self.assertIsNone(gpg_tool.gnupg_base("nv-", "gnupg"))

    def test_the_gnupg_fixtures_take_their_folder_from_the_helper(self):
        """Not vacuous: each file #1134 lists still makes its GnuPG folders through the helper."""
        for module, count in GNUPG_FOLDERS.items():
            with self.subTest(module):
                tree = ast.parse((UNIT / module).read_text(encoding="utf-8"))
                calls = [
                    node
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Call)
                    and getattr(node.func, "id", getattr(node.func, "attr", "")) in ("gnupg_base", "short_tempdir")
                ]
                self.assertEqual(len(calls), count)


def _probe() -> type[unittest.TestCase]:
    # Built here so that discovery does not collect it.
    class Probe(unittest.TestCase):
        ran: ClassVar[list[str]] = []

        @classmethod
        def setUpClass(cls):
            cls.ran.append("setUpClass")

        def test_it(self):
            self.ran.append("test")

    return Probe


class RequiresGpgTest(unittest.TestCase):
    """The three forms, with GnuPG there or not, with the knob unset, empty, "0" or "1"."""

    def environment(self, knob: str | None):
        outside = {name: value for name, value in os.environ.items() if name != KNOB}
        return mock.patch.dict(os.environ, outside | ({} if knob is None else {KNOB: knob}), clear=True)

    def which(self, lacking: set[str]):
        return mock.patch.object(
            gpg_tool.shutil, "which", side_effect=lambda name: None if name in lacking else f"/usr/bin/{name}"
        )

    def run_class(self, lacking: set[str], knob: str | None, *tools: str) -> tuple[unittest.TestResult, list[str]]:
        with self.environment(knob), self.which(lacking):
            cls = requires_gpg(*tools)(_probe()) if tools else requires_gpg(_probe())
        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromTestCase(cls).run(result)
        return result, cls.ran

    def run_method(self, lacking: set[str], knob: str | None, *tools: str) -> tuple[unittest.TestResult, list[str]]:
        ran = []
        with self.environment(knob), self.which(lacking):

            class Probe(unittest.TestCase):
                @requires_gpg(*tools)
                def test_called(self):
                    ran.append("called")

                @requires_gpg
                def test_bare(self):
                    ran.append("bare")

                def test_untouched(self):
                    ran.append("untouched")

        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromTestCase(Probe).run(result)
        return result, sorted(ran)

    def run_require(self, lacking: set[str], knob: str | None, *tools: str) -> tuple[unittest.TestResult, list[str]]:
        ran = []

        class Probe(unittest.TestCase):
            def test_it(self):
                ran.append("before")
                with self.subTest("tools"):
                    require(self, *tools)
                    ran.append("inside")
                ran.append("after")

        result = unittest.TestResult()
        with self.environment(knob), self.which(lacking):  # require() decides when the test runs
            unittest.defaultTestLoader.loadTestsFromTestCase(Probe).run(result)
        return result, ran

    def test_with_gnupg_each_form_runs_as_written(self):
        for knob in (None, "1"):
            with self.subTest(knob=knob):
                result, ran = self.run_class(set(), knob)
                self.assertEqual((result.testsRun, result.skipped, result.errors), (1, [], []))
                self.assertEqual(ran, ["setUpClass", "test"])
                result, ran = self.run_method(set(), knob, "gpgconf")
                self.assertTrue(result.wasSuccessful())
                self.assertEqual((result.skipped, ran), ([], ["bare", "called", "untouched"]))
                result, ran = self.run_require(set(), knob, "gpgv")
                self.assertTrue(result.wasSuccessful())
                self.assertEqual((result.skipped, ran), ([], ["before", "inside", "after"]))

    def test_without_gnupg_and_without_the_knob_each_form_skips(self):
        for knob in (None, "", "0"):
            with self.subTest(knob=knob):
                result, ran = self.run_class({"gpg"}, knob)
                self.assertTrue(result.wasSuccessful())
                self.assertEqual(
                    ([reason for _, reason in result.skipped], ran), (["needs gpg (CI sets NULAVIO_REQUIRE_GPG=1)"], [])
                )
                result, ran = self.run_method({"gpgconf"}, knob, "gpgconf")
                self.assertTrue(result.wasSuccessful())
                self.assertEqual([reason for _, reason in result.skipped], [f"needs gpgconf (CI sets {KNOB}=1)"])
                self.assertEqual(ran, ["bare", "untouched"])  # only the method that needs gpgconf
                result, ran = self.run_require({"gpg", "gpgv"}, knob, "gpgv")
                self.assertTrue(result.wasSuccessful())
                self.assertEqual([reason for _, reason in result.skipped], [f"needs gpg, gpgv (CI sets {KNOB}=1)"])
                self.assertEqual(ran, ["before", "after"])  # only the subTest is skipped

    def test_without_gnupg_under_the_knob_each_form_fails(self):
        result, ran = self.run_class({"gpgconf"}, "1", "gpgconf")
        self.assertEqual((result.skipped, ran), ([], []))
        self.assertEqual(len(result.errors), 1)
        self.assertIn(f"{KNOB}=1 but gpgconf not on PATH: ", result.errors[0][1])
        self.assertIn("setUpClass", str(result.errors[0][0]))  # the class fails, not one of its tests
        result, ran = self.run_method({"gpg"}, "1", "gpgconf")
        self.assertEqual((result.skipped, ran), ([], ["untouched"]))
        self.assertEqual(len(result.errors), 2)
        for _, trace in result.errors:
            self.assertIn(f"{KNOB}=1 but gpg not on PATH: ", trace)
        result, ran = self.run_require({"gpg-connect-agent"}, "1", "gpg-connect-agent", "gpgconf")
        self.assertEqual((result.skipped, ran), ([], ["before", "after"]))
        self.assertEqual(len(result.errors), 1)
        self.assertIn(f"{KNOB}=1 but gpg-connect-agent not on PATH: ", result.errors[0][1])

    def test_under_the_knob_a_skip_stacked_under_the_gate_does_not_hide_the_refusal(self):
        """Review of #1138: `@requires_gpg` over `@unittest.skipIf(...)` (KmsImportKeyTest's cryptography skip): a skipped
        class never reaches setUpClass, and functools.wraps copies a method's skip marker; the refusal must still win.
        With GnuPG there, or without the knob, the inner skip stands."""
        for lacking, knob, outcome in (({"gpg"}, "1", "error"), (set(), "1", "skip"), ({"gpg"}, None, "skip")):
            with self.subTest(lacking=lacking, knob=knob), self.environment(knob), self.which(lacking):
                cls = requires_gpg(unittest.skip("needs something else")(_probe()))

                class Probe(unittest.TestCase):
                    @requires_gpg
                    @unittest.skip("needs something else")
                    def test_it(self):
                        pass

            for case in (cls, Probe):
                result = unittest.TestResult()
                unittest.defaultTestLoader.loadTestsFromTestCase(case).run(result)
                with self.subTest(lacking=lacking, knob=knob, case=case.__name__):
                    self.assertEqual(len(result.errors), outcome == "error", result.errors)
                    self.assertEqual(len(result.skipped), outcome == "skip", result.skipped)
                    if outcome == "error":
                        self.assertIn(f"{KNOB}=1 but gpg not on PATH: ", result.errors[0][1])
            self.assertEqual(cls.ran, [])

    def test_under_the_knob_an_expected_failure_under_the_gate_does_not_absorb_the_refusal(self):
        """Review of #1138, round 2: functools.wraps also copies `@unittest.expectedFailure`'s marker, and unittest
        would count the refusal as the expected failure, so the run would pass. With GnuPG there the marker stands, and
        without the knob the test is skipped."""
        for lacking, knob, outcome in (({"gpg"}, "1", "error"), (set(), "1", "expected"), ({"gpg"}, None, "skip")):
            with self.subTest(lacking=lacking, knob=knob), self.environment(knob), self.which(lacking):

                class Probe(unittest.TestCase):
                    @requires_gpg
                    @unittest.expectedFailure
                    def test_it(self):
                        self.fail("the known failure")

                result = unittest.TestResult()
                unittest.defaultTestLoader.loadTestsFromTestCase(Probe).run(result)
                self.assertEqual(len(result.errors), outcome == "error", result.errors)
                self.assertEqual(len(result.expectedFailures), outcome == "expected", result.expectedFailures)
                self.assertEqual(len(result.skipped), outcome == "skip", result.skipped)
                if outcome == "error":
                    self.assertIn(f"{KNOB}=1 but gpg not on PATH: ", result.errors[0][1])

    def test_a_tool_the_gate_does_not_know_fails_at_once(self):
        """A misspelt tool would otherwise never be found, and the test would skip for good."""
        with self.assertRaisesRegex(ValueError, "'gpg2'"):
            requires_gpg("gpg2")
        with self.assertRaisesRegex(ValueError, "'gpgv '"):
            gpg_tool.missing("gpgv ")
        self.assertEqual(TOOLS[0], "gpg")


class ImportsOnItsOwnTest(unittest.TestCase):
    def test_each_module_that_uses_the_helper_imports_without_the_runner(self):
        """With only tests/unit on the path (as `unittest discover -s tests/unit` gives) and an empty PATH, each module
        that uses the helper imports: it finds tests/lib itself, and no gate stops it at import before the knob can
        fail it."""
        modules = [p.stem for p in sorted(UNIT.glob("test*.py")) if "gpg_tool import" in p.read_text(encoding="utf-8")]
        self.assertIn("test_release_package_manager_logs", modules)
        self.assertGreaterEqual(len(modules), 8)
        with tempfile.TemporaryDirectory() as empty:
            env = child_env({"PATH": empty, KNOB: "1"})
            for module in modules:
                with self.subTest(module):
                    code = f"import sys; sys.path.insert(0, {str(UNIT)!r}); import {module}"
                    run = subprocess.run([sys.executable, "-I", "-c", code], env=env, capture_output=True, text=True, timeout=120)
                    self.assertEqual(run.returncode, 0, run.stderr[-2000:])


class CiRequiresGpgTest(unittest.TestCase):
    def test_the_unit_job_sets_the_knob(self):
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        step = ci.split("      - name: Unit tests\n", 1)[1].split("      - name: ", 1)[0]
        self.assertIn("run: python3 -I tests/run.py unit\n", step)
        self.assertIn(f'{KNOB}: "1"', step)


if __name__ == "__main__":
    unittest.main()
