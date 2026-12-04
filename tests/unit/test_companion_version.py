"""The Companion's version moves with the app between releases (scripts/release/companion_version.py, #286)."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "release" / "companion_version.py"
CI = ROOT / ".github" / "workflows" / "ci.yml"

GRADLE = """android {{
    defaultConfig {{
        applicationId = "net.nulavio.companion"
        versionCode = {code}
        versionName = "{name}"
    }}
}}
"""


class CompanionVersionTest(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp(prefix="nulavio-companion-version-"))
        self.addCleanup(shutil.rmtree, self.repo, True)
        # No hook of the user's (core.hooksPath, init.templateDir) runs on these commits: one that rewrites a message
        # would break the regex refs below (#948).
        self.no_hooks = Path(tempfile.mkdtemp(prefix="nulavio-companion-version-hooks-"))
        self.addCleanup(shutil.rmtree, self.no_hooks, True)
        self.git("init", "-q", "-b", "main")
        self.write("android/app/src/main/java/App.java", "class App {}\n")
        self.write("android/AGENTS.md", "notes\n")
        self.version(1, "0.1.0")
        self.commit("before the APK was released")
        self.git("tag", "v160.0-0.4")  # no build_companion.sh: this release shipped no APK
        self.write("scripts/release/build_companion.sh", "#!/bin/sh\n")
        self.commit("the release job builds the APK")
        self.git("tag", "v160.0-0.5")

    def git(self, *args: str) -> str:
        command = ["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                   "-c", f"core.hooksPath={self.no_hooks}", *args]  # fmt: skip
        return subprocess.run(command, capture_output=True, text=True, check=True).stdout

    def write(self, path: str, text: str) -> None:
        (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / path).write_text(text)

    def version(self, code: int, name: str) -> None:
        self.write("android/app/build.gradle.kts", GRADLE.format(code=code, name=name))

    def commit(self, message: str) -> None:
        self.git("add", "-A")
        # Stored as given, whatever the user's commit.cleanup: the regex refs below match these messages (#948).
        self.git("commit", "-q", "--cleanup=verbatim", "-m", message)

    def check(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-I", str(SCRIPT), "--repo", str(self.repo), *args],
                              capture_output=True, text=True, check=False)  # fmt: skip

    def pull_request(self, path: str, text: str, version: tuple[int, str] | None = None) -> str:
        """A pull request's checkout: a branch off main that writes `path` (and the version), merged into main
        without fast-forward as GitHub's refs/pull/<n>/merge is. Returns the base commit, HEAD is the merge."""
        base = self.git("rev-parse", "HEAD").strip()
        self.git("switch", "-q", "-c", "topic")
        self.write(path, text)
        if version:
            self.version(*version)
        self.commit("the pull request")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m", "merge", "topic")
        return base

    def test_an_app_change_without_a_new_version_is_refused(self):
        self.write("android/app/src/main/java/App.java", "class App { int changed; }\n")
        self.commit("change the app")
        run = self.check()
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("android/ changed since v160.0-0.5", run.stderr)
        self.assertIn("raise versionCode and change versionName", run.stderr)

    def test_a_new_code_with_the_same_name_or_a_new_name_with_the_same_code_is_refused(self):
        self.write("android/app/src/main/java/App.java", "class App { int changed; }\n")
        for code, name in ((2, "0.1.0"), (1, "0.2.0")):
            with self.subTest(code=code, name=name):
                self.version(code, name)
                self.commit(f"{code} {name}")
                self.assertEqual(self.check().returncode, 1)

    def test_an_app_change_with_both_raised_passes(self):
        self.write("android/app/src/main/java/App.java", "class App { int changed; }\n")
        self.version(2, "0.2.0")
        self.commit("change the app and its version")
        run = self.check()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("0.2.0 (2); v160.0-0.5 had 0.1.0 (1)", run.stdout)

    def test_changes_that_do_not_reach_the_apk_need_no_new_version(self):
        self.write("android/AGENTS.md", "more notes\n")
        self.write("android/nv1/src/test/java/VectorsTest.java", "class VectorsTest {}\n")
        self.write("android/fdroid/net.nulavio.companion.yml", "Categories: [Security]\n")
        self.commit("docs, tests and F-Droid metadata")
        self.assertEqual(self.check().returncode, 0, self.check().stderr)

    def test_the_version_code_never_goes_down(self):
        self.version(2, "0.2.0")
        self.commit("raise")
        self.git("tag", "v160.0-0.6")
        self.version(1, "0.3.0")
        self.commit("lower the code")
        run = self.check()
        self.assertEqual(run.returncode, 1)
        self.assertIn("versionCode went down from 2 (v160.0-0.6) to 1", run.stderr)

    def test_a_release_that_shipped_no_apk_and_a_rerun_of_the_same_commit_are_not_compared(self):
        # Only v160.0-0.4 (no APK) and the tag on this very commit (a rerun of 0.5): nothing to compare.
        self.git("tag", "-d", "v160.0-0.5")
        self.write("android/app/src/main/java/App.java", "class App { int changed; }\n")
        self.commit("change the app")
        self.git("tag", "v160.0-0.5")
        run = self.check()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("no earlier release shipped the Companion", run.stdout)

    def test_a_shallow_clone_is_refused_not_passed_blind(self):
        shallow = Path(tempfile.mkdtemp(prefix="nulavio-companion-shallow-"))
        self.addCleanup(shutil.rmtree, shallow, True)
        subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{self.repo}", str(shallow / "c")], check=True)
        run = subprocess.run([sys.executable, "-I", str(SCRIPT), "--repo", str(shallow / "c")],
                             capture_output=True, text=True, check=False)  # fmt: skip
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("shallow clone", run.stderr)

    def test_a_pull_request_that_leaves_the_app_alone_passes_even_when_main_needs_a_version(self):
        # #906: main got an app change without a version (merged before this check); a docs pull request is not the
        # place to fix it, and the release run still refuses it.
        self.write("android/app/src/main/java/App.java", "class App { int changed; }\n")
        self.commit("change the app on main")
        self.assertEqual(self.check().returncode, 1)
        base = self.pull_request("docs/notes.md", "notes\n")
        run = self.check("--changed-since", base)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(f"android/ did not change since {base}", run.stdout)

    def test_a_pull_request_that_changes_only_files_outside_the_apk_passes(self):
        base = self.pull_request("android/AGENTS.md", "more notes\n")
        self.assertEqual(self.check("--changed-since", base).returncode, 0)

    def test_a_pull_request_that_changes_the_app_without_a_new_version_is_refused(self):
        base = self.pull_request("android/app/src/main/java/App.java", "class App { int changed; }\n")
        run = self.check("--changed-since", base)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("android/ changed since v160.0-0.5", run.stderr)

    def test_a_pull_request_that_changes_the_app_with_a_new_version_passes(self):
        base = self.pull_request("android/app/src/main/java/App.java", "class App { int changed; }\n", (2, "0.2.0"))
        run = self.check("--changed-since", base)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("0.2.0 (2); v160.0-0.5 had 0.1.0 (1)", run.stdout)

    def test_the_second_app_change_after_a_release_needs_no_second_version(self):
        # The comparison is with the last release, not with main: one new version per release, not per change.
        self.pull_request("android/app/src/main/java/App.java", "class App { int changed; }\n", (2, "0.2.0"))
        self.git("branch", "-q", "-D", "topic")
        base = self.pull_request("android/app/src/main/java/Other.java", "class Other {}\n")
        self.assertEqual(self.check("--changed-since", base).returncode, 0)

    def test_a_base_that_is_not_in_the_clone_or_looks_like_an_option_is_refused(self):
        for base in ("b" * 40, "", "--output=/dev/null"):
            with self.subTest(base=base):
                run = self.check(f"--changed-since={base}")
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn("is not a commit in this clone", run.stderr)

    def test_a_base_with_no_common_history_is_refused_not_taken_as_a_change(self):
        # OpenCodeReview on #915: `git diff A...B` fails (exit 128) with no merge base; that is no answer, and the
        # check without the range (which passes here) must not stand in for it.
        self.git("switch", "-q", "--orphan", "unrelated")
        self.git("commit", "-q", "--allow-empty", "-m", "unrelated history")
        base = self.git("rev-parse", "HEAD").strip()
        self.git("switch", "-q", "-f", "main")
        self.assertEqual(self.check().returncode, 0)
        run = self.check("--changed-since", base)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("git diff failed", run.stderr)

    def test_a_ref_that_is_empty_or_not_a_commit_is_refused_before_the_comparison(self):
        # OpenCodeReview on #915: `--ref=` (an unset variable) made the range `BASE...`, which git reads as
        # `BASE...HEAD`, and passed without checking the commit asked for.
        base = self.git("rev-parse", "HEAD").strip()
        for ref in ("", "b" * 40, "--output=/dev/null"):
            with self.subTest(ref=ref):
                run = self.check("--changed-since", base, f"--ref={ref}")
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn("is not a commit in this clone", run.stderr)

    def test_a_gradle_file_missing_at_the_commit_is_refused_in_one_line_not_a_traceback(self):
        # #932: a pull request that moves the Gradle file; `git show` fails (exit 128) and its message is the error.
        base = self.git("rev-parse", "HEAD").strip()
        self.git("mv", "android/app/build.gradle.kts", "android/app/build.gradle")
        self.commit("move the Gradle file")
        head = self.git("rev-parse", "HEAD").strip()
        for args in ((), ("--changed-since", base)):
            with self.subTest(args=args):
                run = self.check(*args)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertNotIn("Traceback", run.stderr)
                self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
                self.assertIn("cannot read android/app/build.gradle.kts at HEAD", run.stderr)
                # git's own message (in the runner's language) names the path and the commit, after ours.
                self.assertEqual(run.stderr.count("android/app/build.gradle.kts"), 2, run.stderr)
                self.assertIn(head, run.stderr)

    def test_a_ref_with_a_line_break_is_shown_escaped_and_the_refusal_stays_one_line(self):
        # OpenCodeReview on #948: `HEAD^{/<regex>}` may hold a newline and still name a commit; the error showed it
        # raw, over two lines. Shown escaped, git still resolves the ref as given.
        self.git("mv", "android/app/build.gradle.kts", "android/app/build.gradle")
        self.commit("move the Gradle file\n\nwhy")
        moved = "HEAD^{/Gradle file\n\nwhy}"
        self.write("android/app/build.gradle.kts", "android {}\n")
        self.commit("no version\n\nat all")
        unversioned = "HEAD^{/no version\n\nat all}"
        # OpenCodeReview round 2: a backslash and an `n` (git's regex reads `\n` as `n`) also names a commit, and must
        # not be shown as the line break above: the backslash is doubled.
        backslash = "HEAD^{/no versio\\n}"
        cases = (
            (moved, "cannot read android/app/build.gradle.kts at ", "HEAD^{/Gradle file\\n\\nwhy}"),
            (unversioned, "no versionCode", "HEAD^{/no version\\n\\nat all}"),
            (backslash, "no versionCode", "HEAD^{/no versio\\\\n}"),
        )
        for ref, error, shown in cases:
            with self.subTest(ref=ref):
                run = self.check(f"--ref={ref}")
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertNotIn("Traceback", run.stderr)
                self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
                self.assertIn(error, run.stderr)
                self.assertIn(f" at {shown}", run.stderr)

    def test_a_gradle_file_missing_at_the_release_tag_is_refused_in_one_line_not_a_traceback(self):
        # #932: the tag compared with has no Gradle file at that path (moved, then moved back).
        self.git("mv", "android/app/build.gradle.kts", "android/app/build.gradle")
        self.commit("move the Gradle file")
        self.git("tag", "v160.0-0.6")
        self.git("mv", "android/app/build.gradle", "android/app/build.gradle.kts")
        self.commit("move it back")
        run = self.check()
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertNotIn("Traceback", run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn("cannot read android/app/build.gradle.kts at v160.0-0.6", run.stderr)
        self.assertEqual(run.stderr.count("android/app/build.gradle.kts"), 2, run.stderr)  # ours and git's
        self.assertEqual(run.stderr.count("v160.0-0.6"), 2, run.stderr)

    def test_git_messages_python_cannot_decode_are_refused_in_one_line_not_a_traceback(self):
        # #957: git writes its messages in the locale's charset ("não existe" in Latin-1), which need not be the one
        # Python decodes with (UTF-8 mode here). The script runs with its `show` and `diff` replaced by a /bin/sh that
        # fails with such a message, through subprocess.run with the script's own arguments, and with the real git for
        # the rest: the refusal names what failed and git's message, with the bytes replaced. Nothing is put on PATH
        # or run from the temporary folder, which may be mounted noexec or have a colon in its name (OCR on #988).
        fails = r"printf 'fatal: n\343o existe\nhint: outra linha\n' >&2; exit 128"
        wrapper = (
            "import runpy, subprocess, sys\n"
            "real = subprocess.run\n"
            "def run(command, *args, **kwargs):\n"
            "    if command[:1] == ['git'] and ('show' in command or 'diff' in command):\n"
            f"        command = ['/bin/sh', '-c', {fails!r}]\n"
            "    return real(command, *args, **kwargs)\n"
            "subprocess.run = run\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        base = self.git("rev-parse", "HEAD").strip()
        cases = (
            ((), "cannot read android/app/build.gradle.kts at HEAD: fatal: n\ufffdo existe; hint: outra linha"),
            (("--changed-since", base), f"git diff failed for {base}...{base}: fatal: n\ufffdo existe; hint: outra linha"),
        )
        for args, error in cases:
            with self.subTest(args=args):
                command = [sys.executable, "-I", "-X", "utf8", "-c", wrapper, str(SCRIPT), "--repo", str(self.repo), *args]
                run = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", check=False)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertNotIn("Traceback", run.stderr)
                self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
                self.assertEqual(run.stderr, f"companion_version: {error}\n")

    def test_a_shallow_clone_is_refused_on_a_pull_request_too(self):
        base = self.git("rev-parse", "HEAD").strip()
        shallow = Path(tempfile.mkdtemp(prefix="nulavio-companion-shallow-"))
        self.addCleanup(shutil.rmtree, shallow, True)
        subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{self.repo}", str(shallow / "c")], check=True)
        run = subprocess.run([sys.executable, "-I", str(SCRIPT), "--repo", str(shallow / "c"), "--changed-since", base],
                             capture_output=True, text=True, check=False)  # fmt: skip
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("shallow clone", run.stderr)


class WorkflowTest(unittest.TestCase):
    """ci.yml runs the check on pull requests, in the required Companion job (#906)."""

    def setUp(self):
        text = CI.read_text(encoding="utf-8")
        self.job = text[text.index("\n  companion:\n") : text.index("\n  changes:\n")]

    def test_the_companion_job_runs_the_check_with_the_base_and_the_tags(self):
        self.assertIn("name: Companion app (lint, release build)\n", self.job)  # the required check's name
        # Every tag and the base on a pull request (the script refuses a shallow clone); a push or the weekly run skips
        # the step, so it keeps the one-commit checkout (OpenCodeReview on #915).
        self.assertIn("fetch-depth: ${{ github.event_name != 'pull_request' && 1 || 0 }}", self.job)
        step = re.search(r"(?m)^      - name: .*companion_version\.py.*\n((?:        .*\n)+)", self.job)
        self.assertIsNotNone(step)
        self.assertIn("if: ${{ !cancelled() && github.event_name == 'pull_request' }}", step[1])
        self.assertIn("BASE: ${{ github.event.pull_request.base.sha }}", step[1])
        self.assertIn('run: python3 -I scripts/release/companion_version.py --repo . --changed-since "$BASE"', step[1])
        self.assertNotIn("continue-on-error", step[1])  # it fails the job, not only warns
        self.assertLess(self.job.index(":app:assembleRelease"), self.job.index("companion_version.py"))

    def test_the_release_still_refuses_on_its_own(self):
        self.assertIn("companion_version.py", (ROOT / "scripts" / "release" / "build_companion.sh").read_text())


if __name__ == "__main__":
    unittest.main()
