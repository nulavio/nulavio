"""Release notes use the exact public first-parent history, never commit bodies."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/release/release_notes.py"


class ReleaseNotesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        for version in ("160.0-0.2", "160.0-0.11"):  # what is new, committed before the releases (#198)
            self.record(version)
        self.git("add", "packaging")
        self.commit("feat: old feature")
        self.git("tag", "v160.0-0.1")
        self.commit("feat(shell): show tabs (#25)", "PRIVATE BODY MUST NOT APPEAR")
        self.commit("fix!: preserve profiles (#26)")
        self.target = self.git("rev-parse", "HEAD").strip()
        self.commit("feat: future change")

    def record(self, version, summary="A summary for people.", new=("A new thing.",)):
        directory = self.repo / "packaging" / "whats-new"
        directory.mkdir(parents=True, exist_ok=True)
        text = {"summary": summary, "new": list(new)}
        data = {"version": version, "date": "2026-11-20", "channel": "alpha", "firefox": "160.0", "pt-BR": text, "en-US": text}
        (directory / f"{version}.json").write_text(json.dumps(data))

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True, check=True).stdout

    def commit(self, subject, body=None):
        args = ["commit", "-q", "--allow-empty", "-m", subject]
        if body:
            args += ["-m", body]
        self.git(*args)

    def notes(self, tag="v160.0-0.2", commit=None, debs=()):
        info = self.repo / "release.json"
        info.write_text(json.dumps({"tag": tag, "firefox": "160.0", "commit": commit or self.target, "debs": list(debs)}))
        return subprocess.run(
            [
                sys.executable,
                "-I",
                str(SCRIPT),
                "notes",
                "--repo",
                str(self.repo),
                "--release",
                str(info),
                "--repository",
                "nulavio/nulavio",
                "--fingerprint",
                "A" * 40,
                "--run-url",
                "https://github.com/nulavio/nulavio/actions/runs/1",
            ],
            capture_output=True,
            text=True,
        )

    def test_exact_commit_range_categorized_with_traceability(self):
        result = self.notes()
        self.assertEqual(result.returncode, 0, result.stderr)
        for text in (
            "## Features",
            "## Breaking changes",
            "show tabs",
            "preserve profiles",
            self.target[:12],
            "compare/v160.0-0.1...",
            "SHA256SUMS.asc",
            "gh attestation verify <file> --repo nulavio/nulavio \\\n"
            "  --signer-workflow nulavio/nulavio/.github/workflows/release.yml --source-ref refs/heads/main\n",
        ):
            self.assertIn(text, result.stdout)
        for text in ("old feature", "future change", "PRIVATE BODY"):
            self.assertNotIn(text, result.stdout)

    def test_notes_name_both_assets_excluded_from_the_checksum_list(self):
        result = self.notes()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "`SHA256SUMS` lists every release asset except itself and its detached signature, `SHA256SUMS.asc`.",
            result.stdout,
        )

    def test_what_is_new_comes_first_from_the_record_committed_with_the_release(self):
        result = self.notes()
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertLess(out.index("## What's new\n\nA summary for people."), out.index("## Features"))
        self.assertIn("### What is new\n\n- A new thing.", out)
        self.assertIn("https://nulavio.net/en/whats-new/160.0-0.2/", out)
        # A record added after the release's commit does not count: the notes come from that commit.
        self.record("160.0-0.3")
        self.git("add", "packaging")
        self.commit("docs: what is new in 0.3, too late")
        missing = self.notes("v160.0-0.3", self.target)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("no packaging/whats-new/160.0-0.3.json at", missing.stderr)
        self.assertFalse(missing.stdout)
        # Markdown in the record's text is shown as text in the notes.
        self.record("160.0-0.13", summary="Stars *here* and _there_.")
        self.git("add", "packaging")
        self.commit("docs: what is new in 0.13")
        stars = self.notes("v160.0-0.13", self.git("rev-parse", "HEAD").strip())
        self.assertEqual(stars.returncode, 0, stars.stderr)
        self.assertIn("Stars \\*here\\* and \\_there\\_.", stars.stdout)
        # And an invalid one is refused, not printed.
        self.record("160.0-0.12", summary="See <script>")
        self.git("add", "packaging")
        self.commit("docs: a bad record")
        bad = self.notes("v160.0-0.12", self.git("rev-parse", "HEAD").strip())
        self.assertEqual(bad.returncode, 1)
        self.assertIn("plain text only", bad.stderr)

    def test_ubuntu_is_named_when_the_release_has_its_deb(self):
        self.assertIn("Install or upgrade on Fedora: https://nulavio.net/en/download/", self.notes().stdout)
        (self.repo / "site" / "apt").mkdir(parents=True)
        (self.repo / "site" / "apt" / "nulavio.sources").write_text("Types: deb\n")
        self.git("add", "site")
        self.commit("feat: the APT source file")
        commit = self.git("rev-parse", "HEAD").strip()
        with_deb = self.notes(commit=commit, debs=["packages/nulavio_160.0-0.2_amd64.deb"])
        self.assertEqual(with_deb.returncode, 0, with_deb.stderr)
        self.assertIn("Install or upgrade on Fedora or Ubuntu: https://nulavio.net/en/download/", with_deb.stdout)
        # The hash the download page shows, in a second place outside the site.
        digest = hashlib.sha256(b"Types: deb\n").hexdigest()
        self.assertIn(f"`nulavio.sources` from the download page has the SHA-256 `{digest}`", with_deb.stdout)

    def test_initial_release_and_nonconventional_history_remain_visible(self):
        self.git("tag", "-d", "v160.0-0.1")
        self.commit("Legacy change <script> @someone `code`")
        result = self.notes(commit=self.git("rev-parse", "HEAD").strip())
        self.assertEqual(result.returncode, 0, result.stderr)
        for text in ("Initial release history", "Other changes", "old feature", "&lt;script&gt;", "`@someone`"):
            self.assertIn(text, result.stdout)
        self.assertNotIn("<script>", result.stdout)

    def test_an_at_sign_in_a_subject_never_becomes_a_mention(self):
        # GitHub still links "&#64;name" as a mention (v161.0-0.1 listed an unrelated account under
        # Contributors). "@name" goes in a code span, so the assistant's "@ia" keyword copies as typed;
        # any other "@", and one next to a "$" (math), gets a word joiner. Checked with GitHub's markdown API.
        self.commit("fix(search): keep the assistant's @ia keyword from every search engine (#772)")
        self.commit("docs: ask @nulavio/team (or `@ia`), not &#64;someone or a@example.invalid, @_x.")
        self.commit("docs: GitHub reads $`@ia`$ and $@ia$ as math, and links a name in the first")
        self.commit("docs: a whole team stays together, @nulavio/team$ and @nulavio/team` too")
        self.commit("docs: a run is one span, @nulavio-@ia and @nulavio/team-@ia-@x, but @x-@ia$ and `@x`@ia")
        self.commit("docs: a URL keeps its own, https://example.invalid/@ia/a_b and $https://example.invalid/@ia$ (#1088)")
        result = self.notes(commit=self.git("rev-parse", "HEAD").strip())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("keep the assistant's `@ia` keyword", result.stdout)
        self.assertIn("ask `@nulavio/team` (or `@ia`), not &amp;#64;someone or a@\u2060example.invalid, `@_x`.", result.stdout)
        self.assertIn("reads $\\`@\u2060ia\\`$ and $@\u2060ia$ as math", result.stdout)
        # Not "`@nulavio`/team$": a team handle that fails the guard falls back whole, not as its org.
        self.assertIn("together, @\u2060nulavio/team$ and @\u2060nulavio/team\\` too", result.stdout)
        # Handles with nothing between them share one span: side by side, two spans would show "``" as text.
        run = "a run is one span, `@nulavio-@ia` and `@nulavio/team-@ia-@x`, but `@x-`@\u2060ia$ and `@x`@\u2060ia"
        self.assertIn(run, result.stdout)
        span_pattern = re.compile(r"(?<![$\\])`(?:@[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?)+`(?![$/])")
        spans = [range(span.start(), span.end()) for span in span_pattern.finditer(result.stdout)]
        # A URL's "@" stays as written in its link destination, an attribute GitHub never reads as a mention.
        self.assertIn("own, [https://example.invalid/`@ia/a_b`](<https://example.invalid/@ia/a_b>) and $[", result.stdout)
        self.assertIn("[https://example.invalid/@\u2060ia$](<https://example.invalid/@ia$>) (#1088)", result.stdout)
        targets = [range(link.start(), link.end()) for link in re.finditer(r"\]\(<[^\s<>]*>\)", result.stdout)]
        for sign in re.finditer(r"@|&#64;|&#x40;", result.stdout, re.IGNORECASE):
            self.assertEqual(sign[0], "@")
            joined = result.stdout[sign.end() : sign.end() + 1] == "\u2060"
            spanned = any(sign.start() in span for span in spans)
            target = any(sign.start() in link for link in targets)
            self.assertTrue(joined or spanned or target, result.stdout[sign.start() - 20 : sign.end() + 20])

    def test_a_bare_url_keeps_its_destination(self):
        # GitHub links a bare URL by itself, and the escaping of the rest of the subject used to land in it:
        # "a_b" linked to "a%5C_b" (#1088). An explicit link keeps the URL as the destination and escapes
        # only its label. Every expected line was rendered through GitHub's markdown API (2026-11-30):
        # each link went to the same address as the subject's URL on its own, and no line had a mention.
        subjects = {
            "fix: see https://example.invalid/a_b/*c*/@ia/x.": "see [https://example.invalid/a\\_b/\\*c\\*/`@ia/x`]"
            "(<https://example.invalid/a_b/*c*/@ia/x>).",
            "docs: (https://example.invalid/wiki/A_(b)) and www.example.invalid/a_b, too": "([https://example.invalid/"
            "wiki/A\\_(b)](<https://example.invalid/wiki/A_(b)>)) and [www.example.invalid/a\\_b](<http://www."
            "example.invalid/a_b>), too",
            "docs: https://example.invalid/?a=1&b=2&amp;c then https://example.invalid/a&amp; end": "[https://example"
            ".invalid/?a=1&amp;b=2&amp;amp;c](<https://example.invalid/?a=1&amp;b=2&amp;amp;c>) then [https://example"
            ".invalid/a](<https://example.invalid/a>)&amp;amp; end",
            "docs: a path https://example.invalid/a\\b\\ and [https://example.invalid/x] here": "a path [https://"
            "example.invalid/a\\\\b\\\\](<https://example.invalid/a\\\\b\\\\>) and \\[[https://example.invalid/x]"
            "(<https://example.invalid/x>)\\] here",
            "docs: `https://example.invalid/a_b`, xhttps://example.invalid/a_b and ftp://example.invalid/a_b": "\\`"
            "[https://example.invalid/a\\_b](<https://example.invalid/a_b>)\\`, xhttps://example.invalid/a\\_b and "
            "ftp://example.invalid/a\\_b",
            # Not "![...](...)", which GitHub renders as an image of the URL.
            "docs: wow!https://example.invalid/a_b": "wow\\![https://example.invalid/a\\_b](<https://example.invalid/a_b>)",
            # An unmatched "]" ends a URL, so two in brackets stay two links; brackets that match stay in.
            "docs: [https://example.invalid/a_b]/[https://example.invalid/c_d], https://example.invalid/e]f and "
            "https://example.invalid/g[[h]]i": "\\[[https://example.invalid/a\\_b](<https://example.invalid/a_b>)\\]/"
            "\\[[https://example.invalid/c\\_d](<https://example.invalid/c_d>)\\], [https://example.invalid/e]"
            "(<https://example.invalid/e>)\\]f and [https://example.invalid/g\\[\\[h\\]\\]i](<https://example.invalid/g[[h]]i>)",
            # Case is ASCII only, as on GitHub: the long s does not spell "https", "www." is lowercase, and a
            # letter outside ASCII before "https" or after "://" does not stop the link.
            "docs: httpſ://example.invalid/a_b, WWW.example.invalid/c_d, ſhttps://example.invalid/e_f, "
            "https://éx.invalid/g_h and HtTpS://example.invalid/i_j": "httpſ://example.invalid/a\\_b, WWW.example."
            "invalid/c\\_d, ſ[https://example.invalid/e\\_f](<https://example.invalid/e_f>), [https://éx.invalid/g\\_h]"
            "(<https://éx.invalid/g_h>) and [HtTpS://example.invalid/i\\_j](<HtTpS://example.invalid/i_j>)",
            # GitHub looks back over ASCII letters only for the scheme: a digit or "_" before "https" is no part
            # of it, so the link starts at "https" ("xhttps://" above is no link).
            "docs: 1https://example.invalid/a_b, a1https://example.invalid/c_d and _https://example.invalid/e_f": "1["
            "https://example.invalid/a\\_b](<https://example.invalid/a_b>), a1[https://example.invalid/c\\_d](<https://"
            "example.invalid/c_d>) and \\_[https://example.invalid/e\\_f](<https://example.invalid/e_f>)",
            # A bare link shows its tildes; in a label "~~b~~" and "~b~" are struck through, so they are escaped.
            "docs: https://example.invalid/a/~~b~~/c_d and https://example.invalid/~e~f": "[https://example.invalid/a/"
            "\\~\\~b\\~\\~/c\\_d](<https://example.invalid/a/~~b~~/c_d>) and [https://example.invalid/\\~e\\~f](<https:"
            "//example.invalid/~e~f>)",
        }
        for subject in subjects:
            self.commit(subject)
        result = self.notes(commit=self.git("rev-parse", "HEAD").strip())
        self.assertEqual(result.returncode, 0, result.stderr)
        for expected in subjects.values():
            self.assertIn(f"- {expected} ([", result.stdout)

    def test_a_long_run_after_a_url_takes_linear_time(self):
        # Trimming a URL's tail once rescanned and copied the whole URL for each character removed: 200 000
        # ")" took about 15 s, and a run of entities longer. Too long for one "git commit -m", so the function
        # is called directly; each case now takes well under a second.
        # The module puts its own folder on the path when first imported: restore the whole path, not one entry.
        self.addCleanup(sys.path.__setitem__, slice(None), sys.path[:])
        sys.path.insert(0, str(SCRIPT.parent))
        import release_notes

        link = "[https://example.invalid/x](<https://example.invalid/x>)"
        cases = {
            ")" * 200_000: ")" * 200_000,
            "&a;" * 66_666: "&amp;a;" * 66_666,
            ";" * 200_000: ";" * 200_000,
            "]https://example.invalid/x" * 20_000: ("\\]" + link) * 20_000,
        }
        for tail, expected in cases.items():
            started = time.process_time()  # CPU time: a loaded machine does not make it fail
            self.assertEqual(release_notes.safe_text("https://example.invalid/x" + tail), link + expected)
            self.assertLess(time.process_time() - started, 3, tail[:4])

    def test_annotated_numeric_boundary_and_side_branch_tag(self):
        self.git("tag", "-a", "v160.0-0.9", "-m", "release", self.target)
        self.commit("docs: after the previous release")
        target = self.git("rev-parse", "HEAD").strip()
        self.git("switch", "-qc", "topic", "v160.0-0.1")
        self.commit("feat: side branch only")
        self.git("tag", "v160.0-0.10")
        self.git("switch", "-q", "main")
        result = self.notes("v160.0-0.11", target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("compare/v160.0-0.9...", result.stdout)
        self.assertIn("after the previous release", result.stdout)
        self.assertNotIn("show tabs", result.stdout)
        self.assertNotIn("side branch only", result.stdout)

    def test_invalid_release_and_ref_injection_fail_closed(self):
        for tag, commit in (("v160.0-0.2; touch /tmp/no", self.target), ("v160.0-0.2", "--all"), ("v161.0-0.2", self.target)):
            with self.subTest(tag=tag, commit=commit):
                result = self.notes(tag, commit)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(result.stdout)

    def test_pr_title_validation_uses_data_without_shell_evaluation(self):
        event = self.repo / "event.json"
        for title, accepted in (
            ("feat(shell): new tab", True),
            ("security: harden launcher", True),
            ("fix!: migration", True),
            ("Update stuff", False),
            ("fix: one\nrun: bad", False),
            ("fix: $(touch /tmp/not-executed)", True),
        ):
            with self.subTest(title=title):
                event.write_text(json.dumps({"pull_request": {"title": title}}))
                result = subprocess.run(
                    [sys.executable, "-I", str(SCRIPT), "check-title"],
                    env={**os.environ, "GITHUB_EVENT_PATH": str(event)},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode == 0, accepted, result.stderr)


if __name__ == "__main__":
    unittest.main()
