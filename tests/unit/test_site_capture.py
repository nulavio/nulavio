"""The host steps of the site's captures (#173): compose (scripts/site/capture_site.py) and the scene stills
(scripts/site/scene_stills.py). The capture itself needs the build and runs through the integration runner;
these check what the host does with what it is given, before anything in the tree changes."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import http.server
import io
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts" / "site"), str(ROOT / "tests" / "lib"), str(ROOT / "launcher")]

import capture_site  # noqa: E402  (puts scripts/build on the path)
import dev_sync  # noqa: E402
import publish_set  # noqa: E402
import shell_provenance  # noqa: E402
from pillow_tool import KNOB, requires_pillow  # noqa: E402


def png(width: int, height: int, shade: int = 0x80) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = b"".join(b"\0" + bytes([shade] * 3) * width for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def strip(state: str, locale: str = "en-US", theme: str = "light", raw: str = "0" * 20 + ".png") -> dict:
    cues = [{"x": 10, "y": 2, "w": 60, "h": 20}]
    return {
        "name": f"band-{state}-strip-{locale}-{theme}",
        "raw": raw,
        "crop_css": None,
        "strip": {"cues": cues, "band": {"x": 0, "y": 0, "w": 200, "h": 24}, "align": "start"},
        "meta": {"figure": "fig-2", "state": state, "locale": locale, "theme": theme},
        "date": "2026-11-27T00:00:00Z",
    }


def shot(name: str, raw: str = "0" * 20 + ".png") -> dict:
    crop = {"x": 0, "y": 0, "w": 50, "h": 20}
    return {
        "name": name,
        "raw": raw,
        "crop_css": crop,
        "strip": None,
        "meta": {"figure": "fig-1"},
        "date": "2026-11-27T00:00:00Z",
    }


@requires_pillow
class ComposeTest(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        # Under a folder named `raw`, as with TMPDIR=/var/tmp/raw: tree() must still see the set (#908).
        self.tmp = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "raw"
        self.shots, self.masters, self.raw = self.tmp / "shots", self.tmp / "masters", self.tmp / "raw"
        for path in (self.tmp, self.shots, self.masters, self.raw):
            path.mkdir()
        (self.raw / ("0" * 20 + ".png")).write_bytes(png(400, 60))
        stack.enter_context(unittest.mock.patch.object(capture_site, "SHOTS", self.shots))
        stack.enter_context(unittest.mock.patch.object(capture_site, "MASTERS", self.masters))
        # The package's Shell was synced from commit aaaa…, with changes in its tree; this checkout's HEAD is
        # something else and its tree is clean, and compose must stamp the package's, never this checkout's.
        self.shell = {"commit": "a" * 40, "worktree_clean": False, "sha256": "5" * 64}
        self.assembled = stack.enter_context(
            unittest.mock.patch.object(capture_site.shell_provenance, "assembled", return_value="5" * 64)
        )

        def git(*args):
            if args == ("rev-parse", "--verify", "--short=7", "a" * 40 + "^{commit}"):
                return "aaaaaaa"
            if args[-1].endswith("^{commit}"):  # a commit this repository does not have
                raise subprocess.CalledProcessError(128, ["git", *args])
            return "" if args[0] == "status" else "abc1234"  # the checkout's own HEAD, clean

        stack.enter_context(unittest.mock.patch.object(capture_site, "git", git))
        # The manifest is refused when it holds this machine's home, user or host name: fixed values that no
        # fixture contains, so a runner whose user is called `light` or `en` tests the same thing.
        stack.enter_context(unittest.mock.patch.dict(os.environ, {"USER": "nv-test-user-q7"}))
        stack.enter_context(unittest.mock.patch.object(capture_site.Path, "home", lambda: Path("/nv-test-home-q7")))
        name = os.uname()
        uname = type(name)((*name[:1], "nv-test-host-q7", *name[2:]))
        stack.enter_context(unittest.mock.patch.object(capture_site.os, "uname", lambda: uname))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def record(
        self, entries: list[dict], figures: dict | None = None, buildid: str = "20261119020726", complete: bool = True
    ) -> None:
        record = {"schema": 2, "shell": self.shell, "harness": "h", "buildid": buildid, "firefox": "160.0.1",
                  "args": [], "scale": 2, "complete": complete, "dom_changes": [], "left_out": [], "figures": figures or {},
                  "entries": entries}  # fmt: skip
        (self.raw / "captures.json").write_text(json.dumps(record), encoding="utf-8")

    def manifest(self) -> dict:
        return json.loads((self.shots / "manifest.json").read_text(encoding="utf-8"))

    def tree(self) -> dict[str, bytes]:
        """Every file of the set, staged and backup files included; not the capture's own folder."""
        return {
            str(p.relative_to(self.tmp)): p.read_bytes()
            for p in sorted(self.tmp.rglob("*"))
            if p.is_file() and not p.is_relative_to(self.raw)
        }

    def test_the_tree_is_seen_under_a_temporary_folder_named_raw(self):
        self.record([shot("window-en-US-light")])
        self.assertEqual(capture_site.compose(self.raw), 0)
        self.assertEqual(
            sorted(self.tree()),
            ["masters/window-en-US-light.png", "shots/manifest.json", "shots/window-en-US-light.webp"],
        )

    def test_a_run_of_one_language_keeps_the_others_words(self):
        self.record([shot("window-en-US-light"), shot("window-pt-BR-light")],
                    {"fig-1": {"en-US": {"transcript": "On screen"}, "pt-BR": {"transcript": "Na tela"}}})  # fmt: skip
        self.assertEqual(capture_site.compose(self.raw), 0)
        self.record([shot("window-pt-BR-light")], {"fig-1": {"pt-BR": {"transcript": "Na tela, de novo"}}})
        self.assertEqual(capture_site.compose(self.raw), 0)
        self.assertEqual(
            self.manifest()["figures"]["fig-1"],
            {"en-US": {"transcript": "On screen"}, "pt-BR": {"transcript": "Na tela, de novo"}},
        )

    def test_compose_checks_browser_words_even_when_it_keeps_an_earlier_capture(self):
        window = "On screen: band «Banking» and «Protected»; tabs «Monthly», «Bills» and «Savings»; address «bank.example»."
        guard = "On screen: «Changes», with a card for each change: «Added»."
        en = shot("window-en-US-light")
        en["meta"].update(figure="fig-1", locale="en-US", transcript=window)
        figures = {"fig-5": {"en-US": {"transcript": guard, "cards": ["Added"]}}}
        self.record([en], figures)
        for user, host in (("en", "site"), ("screen", "and"), ("card", "capture_site")):
            with (
                self.subTest(user=user, host=host),
                unittest.mock.patch.dict(os.environ, {"USER": user}),
                unittest.mock.patch.object(capture_site.os, "uname", return_value=unittest.mock.Mock(nodename=host)),
            ):
                self.assertEqual(capture_site.compose(self.raw), 0)
                self.assertEqual(self.manifest()["files"][0]["transcript"], window)
        before = self.tree()
        with unittest.mock.patch.dict(os.environ, {"USER": "Added"}), self.assertRaisesRegex(SystemExit, "personal value"):
            capture_site.cut()
        self.assertEqual(self.tree(), before)
        self.record([shot("window-pt-BR-light")])
        for name in ("Banking", "Bills", "bank.example", "Changes", "Added"):
            with self.subTest(name=name), unittest.mock.patch.dict(os.environ, {"USER": name}):
                with self.assertRaisesRegex(SystemExit, "personal value"):
                    capture_site.compose(self.raw)
                self.assertEqual(self.tree(), before)

    def test_compose_refuses_private_dom_fields_and_home_in_metadata_before_publishing(self):
        for fields in (
            {"transcript": "nv-test-user-q7 · Protected"},
            {"band_data": {"name": "nv-test-host-q7"}},
            {"identity_box": "verified nv-test-host-q7"},
            {"harness": "/nv-test-home-q7/bin"},
        ):
            with self.subTest(fields=fields):
                entry = shot("band-en-US-light")
                entry["meta"].update(figure="fig-2", **fields)
                self.record([entry])
                with self.assertRaisesRegex(SystemExit, "personal value"):
                    capture_site.compose(self.raw)
                self.assertEqual(self.tree(), {})

    def test_guard_titles_check_sentence_final_names_and_the_localhost_login(self):
        self.record([shot("window-en-US-light")])
        self.assertEqual(capture_site.compose(self.raw), 0)
        before = self.tree()
        for locale, title, user in (
            ("pt-BR", "Computador nv-test-host-q7.", "en"),
            ("en-US", "Account localhost", "localhost"),
        ):
            with self.subTest(title=title), unittest.mock.patch.dict(os.environ, {"USER": user}):
                guard = capture_site.guard_transcript(locale, title, ["TLS"])
                self.record([shot("window-en-US-light")], {"fig-5": {locale: {"transcript": guard}}})
                with self.assertRaisesRegex(SystemExit, "personal value"):
                    capture_site.compose(self.raw)
                self.assertEqual(self.tree(), before)

    def test_home_with_a_quote_is_checked_as_it_is_written_in_json(self):
        home = Path('/nv-test-home-"q7"')
        entry = shot("window-en-US-light")
        entry["meta"]["harness"] = str(home / "bin")
        self.record([entry])
        with unittest.mock.patch.object(Path, "home", return_value=home), self.assertRaisesRegex(SystemExit, "personal value"):
            capture_site.compose(self.raw)
        self.assertEqual(self.tree(), {})

    def test_a_failed_scene_can_quote_browser_text_in_its_reason(self):
        self.record([shot("window-en-US-light")])
        raw = self.raw / "captures.json"
        record = json.loads(raw.read_text(encoding="utf-8"))
        # A record from before #908, whose reason held the error's message: compose still reads its words.
        record["left_out"] = ["fig-1 en-US: RuntimeError: unexpected tab: nv-test-user-q7"]
        raw.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "personal value"):
            capture_site.compose(self.raw)
        self.assertEqual(self.tree(), {})

    def test_names_that_are_not_a_captures_shape_change_nothing(self):
        for bad in ({"name": "../../outside"}, {"name": "/tmp/x"}, {"raw": "../secret.png"}, {"raw": "/etc/x.png"}):
            with self.subTest(bad=bad):
                self.record([{**shot("window-en-US-light"), **bad}])
                with self.assertRaises(SystemExit):
                    capture_site.compose(self.raw)
                self.assertEqual(self.tree(), {})

    def test_a_capture_that_fails_half_way_leaves_the_set_as_it_was(self):
        self.record([shot("window-en-US-light"), shot("window-pt-BR-light")])
        self.assertEqual(capture_site.compose(self.raw), 0)
        before = self.tree()
        (self.raw / ("1" * 20 + ".png")).write_bytes(png(400, 60, shade=0x20))
        # A new picture for the first, then a screenshot that is not there: nothing is written.
        self.record([shot("window-en-US-light", "1" * 20 + ".png"), shot("window-pt-BR-light", "2" * 20 + ".png")])
        with self.assertRaises(FileNotFoundError):
            capture_site.compose(self.raw)
        self.assertEqual(self.tree(), before)

    def test_a_capture_that_stopped_is_not_composed(self):
        # Stopped between languages: the first language's scenes are there, the record never says it finished.
        self.record([shot("window-pt-BR-light")], complete=False)
        with self.assertRaises(SystemExit):
            capture_site.compose(self.raw)
        self.assertEqual(self.tree(), {})

    def test_a_write_that_fails_leaves_the_set_as_it_was(self):
        self.record([shot("window-en-US-light"), shot("window-pt-BR-light")])
        self.assertEqual(capture_site.compose(self.raw), 0)
        before = self.tree()
        (self.raw / ("1" * 20 + ".png")).write_bytes(png(400, 60, shade=0x20))
        self.record([shot("window-en-US-light", "1" * 20 + ".png"), shot("window-pt-BR-light", "1" * 20 + ".png")])
        real, calls = Path.write_bytes, []

        def full_disk(path, data):
            calls.append(path)
            if len(calls) == 3:  # after the first picture's master and WebP: the disk is full
                raise OSError(28, "No space left on device")
            return real(path, data)

        with unittest.mock.patch.object(capture_site.Path, "write_bytes", full_disk), self.assertRaises(OSError):
            capture_site.compose(self.raw)
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.tree(), before, "no picture replaced, no manifest written, nothing staged left")

    def test_an_interrupted_publish_puts_the_set_back(self):
        """#908: a rename that fails or is interrupted (Ctrl-C) after the first one left new pictures under the old
        manifest, and the staged files beside them. Now the files already replaced are put back, and a picture new to
        the set goes again."""
        self.record([shot("window-en-US-light")])
        self.assertEqual(capture_site.compose(self.raw), 0)
        before = self.tree()
        self.assertTrue(before)
        (self.raw / ("1" * 20 + ".png")).write_bytes(png(400, 60, shade=0x20))
        # The new picture's master is renamed first, then the next rename is interrupted.
        self.record([shot("window-pt-BR-light", "1" * 20 + ".png"), shot("window-en-US-light", "1" * 20 + ".png")])
        for stop in (KeyboardInterrupt(), OSError(18, "Invalid cross-device link")):
            for at in (2, 4):  # after the new picture's master; after a picture that replaced one
                with self.subTest(stop=type(stop).__name__, at=at):
                    real, calls = os.replace, []

                    def replace(src, dst, at=at, stop=stop, real=real, calls=calls):
                        calls.append(src)
                        if len(calls) == at:
                            raise stop
                        return real(src, dst)

                    with unittest.mock.patch.object(publish_set.os, "replace", replace), self.assertRaises(type(stop)):
                        capture_site.compose(self.raw)
                    self.assertEqual(self.tree(), before, "the set as it was: no new picture, no staged or backup file")
        self.assertEqual(capture_site.compose(self.raw), 0)  # and the same run, not interrupted, goes through
        self.assertEqual(len(self.manifest()["files"]), 2)

    def test_a_second_run_at_the_same_time_stops_before_it_reads_the_manifest(self):
        """#908: two runs in one checkout staged the same names and merged against the same manifest."""
        self.record([shot("window-en-US-light")])
        self.assertEqual(capture_site.compose(self.raw), 0)
        before = self.tree()
        self.record([shot("window-pt-BR-light")])
        with publish_set.exclusive(self.shots):  # the other run
            with unittest.mock.patch.object(capture_site.json, "loads", side_effect=AssertionError("read")) as loads:
                with self.assertRaisesRegex(SystemExit, "another run"):
                    capture_site.compose(self.raw)
                with self.assertRaisesRegex(SystemExit, "another run"):
                    capture_site.cut()
            loads.assert_not_called()
        self.assertEqual(self.tree(), before)
        self.assertEqual(capture_site.compose(self.raw), 0)  # once it has finished

    def test_compose_stamps_the_commit_the_packages_shell_was_synced_from(self):
        # #895: the stamp was this checkout's HEAD (abc1234, clean), whatever Shell the package carried.
        self.record([shot("window-en-US-light")])
        self.assertEqual(capture_site.compose(self.raw), 0)
        manifest = self.manifest()
        for entry in (manifest, *manifest["files"]):
            self.assertEqual((entry["commit"], entry["worktree_clean"]), ("aaaaaaa", False))

    def test_a_checkout_that_assembles_another_shell_composes_nothing(self):
        self.record([shot("window-en-US-light")])
        self.assembled.return_value = "6" * 64
        with self.assertRaisesRegex(SystemExit, "Shell this checkout assembles"):
            capture_site.compose(self.raw)
        self.assertEqual(self.tree(), {})

    def test_a_capture_without_the_packages_stamp_composes_nothing(self):
        for shell in (None, {}, {**self.shell, "commit": "aaaaaaa"}, {**self.shell, "worktree_clean": None}):
            with self.subTest(shell=shell):
                self.shell = shell
                self.record([shot("window-en-US-light")])
                with self.assertRaisesRegex(SystemExit, "Shell provenance"):
                    capture_site.compose(self.raw)
                self.assertEqual(self.tree(), {})

    def test_a_commit_this_repository_does_not_have_composes_nothing(self):
        self.shell = {**self.shell, "commit": "b" * 40}
        self.record([shot("window-en-US-light")])
        with self.assertRaisesRegex(SystemExit, "not in this repository"):
            capture_site.compose(self.raw)
        self.assertEqual(self.tree(), {})

    def test_a_cut_outside_the_screenshot_is_refused(self):
        self.record([{**shot("window-en-US-light"), "crop_css": {"x": 150, "y": 0, "w": 100, "h": 20}}])
        with self.assertRaises(SystemExit):
            capture_site.compose(self.raw)
        self.assertEqual(self.tree(), {})

    def test_the_landing_strips_are_cut_together_or_not_at_all(self):
        self.record([strip("personal"), strip("protected"), strip("temporary")])
        self.assertEqual(capture_site.compose(self.raw), 0)
        sizes = {(f["width"], f["height"]) for f in self.manifest()["files"]}
        self.assertEqual(len(sizes), 1, "one width and one height for the three")
        strips = {k: v for k, v in self.tree().items() if "-strip-" in k}
        # `--only window` captures the protected strip alone: its width could differ from the two it would sit
        # with, so it is not cut, the three of the earlier run stay, and the rest of the run is composed.
        (self.raw / ("1" * 20 + ".png")).write_bytes(png(400, 60, shade=0x20))
        self.record([strip("protected", raw="1" * 20 + ".png"), shot("window-en-US-light", "1" * 20 + ".png")])
        self.assertEqual(capture_site.compose(self.raw), 0)
        self.assertEqual({k: v for k, v in self.tree().items() if "-strip-" in k}, strips)
        listed = {f["file"] for f in self.manifest()["files"]}
        self.assertEqual(listed, {Path(k).name for k in strips if k.endswith(".webp")} | {"window-en-US-light.webp"})

    def test_strips_of_a_partial_run_are_not_cut_and_none_is_invented(self):
        # A first run that has two of the three (the protected profile was not available): no strip at all.
        self.record([strip("personal"), strip("temporary"), shot("window-en-US-light")])
        self.assertEqual(capture_site.compose(self.raw), 0)
        self.assertEqual({f["file"] for f in self.manifest()["files"]}, {"window-en-US-light.webp"})

    def test_strips_of_one_css_width_get_one_pixel_width_wherever_they_start(self):
        # 96.4167 CSS px at 2x: from x=0 the edges rounded apart gave 193 px, from x=12.3 they gave 192 px.
        def at(state, x):
            e = strip(state)
            e["strip"]["cues"] = [{"x": x + 8, "y": 2, "w": 80.4167, "h": 20}]
            return e

        self.record([at("personal", 0), at("protected", 12.3), at("temporary", 50.15)])
        self.assertEqual(capture_site.compose(self.raw), 0)
        self.assertEqual({(f["width"], f["height"]) for f in self.manifest()["files"]}, {(193, 48)})

    def test_strip_cues_are_measured_from_the_bands_own_top(self):
        def low(state, band_y, cue_y):
            e = strip(state)
            e["strip"]["band"].update(y=band_y, h=20)
            e["strip"]["cues"][0].update(y=cue_y, h=16)
            return e

        # A band 8 px down with its cue inside it is cut; a cue that starts above its band, or ends below it, is not.
        self.record([low("personal", 8, 10), low("protected", 8, 10), low("temporary", 8, 11)])
        self.assertEqual(capture_site.compose(self.raw), 0)
        before = self.tree()
        for cue_y in (6, 13):
            with self.subTest(cue_y=cue_y):
                self.record([low("personal", 8, 10), low("protected", 8, 10), low("temporary", 8, cue_y)])
                with self.assertRaises(SystemExit):
                    capture_site.compose(self.raw)
                self.assertEqual(self.tree(), before)

    def test_a_landing_cut_is_one_rectangle_of_its_picture_and_follows_it(self):
        from PIL import Image

        cuts = {"top-{locale}-{theme}": ("whole-{locale}-{theme}", {"en-US": {"x": 0, "y": 5, "w": 30, "h": 10.5}})}
        with unittest.mock.patch.object(capture_site, "CUTS", cuts):
            whole = shot("whole-en-US-light")
            whole["meta"]["transcript"] = "On screen: what the whole picture shows"
            self.record([whole])
            self.assertEqual(capture_site.compose(self.raw), 0)
            by_name = {f["file"]: f for f in self.manifest()["files"]}
            whole, top = by_name["whole-en-US-light.webp"], by_name["top-en-US-light.webp"]
            # Its transcript is the whole picture's, and the entry says so (#908).
            self.assertEqual((top["transcript"], top["transcript_of"]), (whole["transcript"], "whole-en-US-light.webp"))
            self.assertNotIn("transcript_of", whole)
            # What the picture's entry says, and which picture it is a rectangle of; the rectangle is in the
            # screenshot's own CSS px, the size rounded once.
            self.assertEqual(top["cut_of"], "whole-en-US-light.webp")
            self.assertEqual(top["crop_css"], {"x": 0, "y": 5, "w": 30, "h": 10.5})
            self.assertEqual((top["width"], top["height"]), (60, 21))
            self.assertEqual((top["commit"], top["date"], top["figure"]), (whole["commit"], whole["date"], whole["figure"]))
            picture = Image.open(self.shots / "whole-en-US-light.webp").convert("RGB")
            made = Image.open(self.shots / "top-en-US-light.webp").convert("RGB")
            self.assertEqual(made.tobytes(), picture.crop((0, 10, 60, 31)).tobytes())
            self.assertTrue((self.masters / "top-en-US-light.png").is_file())
            # Cutting again from the tree gives the same bytes, and a later run of something else keeps the cut.
            before = self.tree()
            self.assertEqual(capture_site.cut(), 0)
            self.assertEqual(self.tree(), before)
            self.record([shot("other-en-US-light")])
            self.assertEqual(capture_site.compose(self.raw), 0)
            self.assertIn("top-en-US-light.webp", {f["file"] for f in self.manifest()["files"]})
            self.assertTrue((self.shots / "top-en-US-light.webp").is_file())
            # A rectangle that leaves its picture is refused, and nothing changes.
            before = self.tree()
            cuts["top-{locale}-{theme}"][1]["en-US"]["h"] = 40
            self.record([shot("whole-en-US-light")])
            with self.assertRaises(SystemExit):
                capture_site.compose(self.raw)
            self.assertEqual(self.tree(), before)

    def test_a_whole_set_on_a_new_build_makes_its_cuts_again(self):
        cuts = {"top-{locale}-{theme}": ("whole-{locale}-{theme}", {"en-US": {"x": 0, "y": 5, "w": 30, "h": 10}})}
        with unittest.mock.patch.object(capture_site, "CUTS", cuts):
            self.record([shot("whole-en-US-light"), shot("other-en-US-light")])
            self.assertEqual(capture_site.compose(self.raw), 0)
            # The cut of the earlier build follows its picture: the whole set captured again on another build is
            # composed, and every entry, the cut included, names the new build.
            self.record([shot("whole-en-US-light"), shot("other-en-US-light")], buildid="20261130000000")
            self.assertEqual(capture_site.compose(self.raw), 0)
            self.assertEqual({f["buildid"] for f in self.manifest()["files"]}, {"20261130000000"})
            self.assertIn("top-en-US-light.webp", {f["file"] for f in self.manifest()["files"]})

    def test_a_narrow_review_at_the_width_asked_for_is_cut_whole(self):
        # The run of 2026-11-27 gave a 394 css px narrow review (the window went no narrower); a build that reaches
        # the 390 px asked for is composed too, its cut the review's whole width, not refused as leaving it.
        (self.raw / ("1" * 20 + ".png")).write_bytes(png(780, 600))
        review = {**shot("guard-review-en-US-narrow-light", raw="1" * 20 + ".png"), "crop_css": None}
        review["meta"] = {"figure": "fig-5"}
        self.record([review])
        self.assertEqual(capture_site.compose(self.raw), 0)
        top = {f["file"]: f for f in self.manifest()["files"]}["guard-top-narrow-en-US-light.webp"]
        self.assertEqual((top["width"], top["crop_css"]["w"]), (780, 390))

    def test_a_cut_to_the_right_edge_takes_each_pictures_own_width(self):
        """#908: the width "to the right edge" was worked out once per language, from the light picture, and the
        dark one was cut at it: a wider dark review lost its right edge, a narrower one stopped compose."""
        (self.raw / ("1" * 20 + ".png")).write_bytes(png(780, 600))
        (self.raw / ("2" * 20 + ".png")).write_bytes(png(800, 600))
        for light, dark in (("1", "2"), ("2", "1")):
            with self.subTest(light=light, dark=dark):
                reviews = []
                for theme, raw in (("light", light), ("dark", dark)):
                    review = {**shot(f"guard-review-en-US-narrow-{theme}", raw=raw * 20 + ".png"), "crop_css": None}
                    review["meta"] = {"figure": "fig-5"}
                    reviews.append(review)
                self.record(reviews)
                self.assertEqual(capture_site.compose(self.raw), 0)
                files = {f["file"]: f for f in self.manifest()["files"]}
                for theme in ("light", "dark"):
                    whole, top = files[f"guard-review-en-US-narrow-{theme}.webp"], files[f"guard-top-narrow-en-US-{theme}.webp"]
                    self.assertEqual((top["width"], top["crop_css"]["w"]), (whole["width"], whole["width"] / 2))


# An earlier set: a picture, the landing's cut of it, and another picture.
EARLIER = (
    {"file": "whole-en-US-light.webp"},
    {"file": "top-en-US-light.webp", "cut_of": "whole-en-US-light.webp"},
    {"file": "other-en-US-light.webp"},
)


class KeptFilesTest(unittest.TestCase):
    """What of the earlier set stays beside a run's pictures; no picture is read, so this runs without Pillow."""

    def test_the_cuts_of_a_picture_made_again_do_not_stay(self):
        kept = capture_site.kept_files(list(EARLIER), {"whole-en-US-light.webp"}, "A", "A")
        self.assertEqual([f["file"] for f in kept], ["other-en-US-light.webp"])

    def test_a_whole_set_on_a_new_build_leaves_nothing_of_the_old_one(self):
        names = {"whole-en-US-light.webp", "other-en-US-light.webp"}
        self.assertEqual(capture_site.kept_files(list(EARLIER), names, "A", "B"), [])

    def test_a_picture_of_the_old_build_left_in_place_is_refused(self):
        for names in ({"whole-en-US-light.webp"}, {"other-en-US-light.webp"}):
            with self.subTest(names=names), self.assertRaises(SystemExit):
                capture_site.kept_files(list(EARLIER), names, "A", "B")


class CaptureCommandTest(unittest.TestCase):
    def test_an_unknown_selection_is_an_argument_error_before_anything_runs(self):
        with unittest.mock.patch.object(capture_site, "capture") as capture:
            for only in ("guards", "window,", ""):
                with self.subTest(only=only), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        capture_site.main(["--only", only])
                    self.assertEqual(raised.exception.code, 2)
            capture.assert_not_called()


class CaptureRunTest(unittest.TestCase):
    """The capture step on a fake install synced by dev_sync.py, the scenes left out: which Shell the record
    names, and which directory each run writes to (#895)."""

    FIXTURES = capture_site.Fixtures  # the real page server, before setUp stands one in

    def setUp(self):
        self.STAMPED = {"commit": "c" * 40, "worktree_clean": True}
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        install = self.tmp / "install"
        (install / "browser").mkdir(parents=True)
        (install / "application.ini").write_text("[App]\nBuildID=20261119020726\nVersion=161.0\nVendor=Nulavio\n")
        self.omni = install / "browser" / "omni.ja"
        with zipfile.ZipFile(self.omni, "w") as package:
            package.writestr(shell_provenance.PREFIX + "gone.js", b"a file the tree no longer has")
            package.writestr("engine-file", b"the engine's own")
        stack.enter_context(unittest.mock.patch.object(shell_provenance, "source", lambda root: dict(self.STAMPED)))
        self.shell = dev_sync.replacements(self.tmp / "assembly")
        dev_sync.rewrite(self.omni, self.shell)
        engine = unittest.mock.Mock(path=install / "nulavio")
        stack.enter_context(unittest.mock.patch.object(capture_site.harness, "nulavio_engine", return_value=engine))
        for scene in ("scene_first_profile", "scene_temporary", "scene_protected", "scene_guard", "Fixtures"):
            stack.enter_context(unittest.mock.patch.object(capture_site, scene))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def capture(self, raw: Path) -> dict:
        self.assertEqual(capture_site.capture(raw, ["en-US"], {"bands"}), 0)
        return json.loads((raw / "captures.json").read_text(encoding="utf-8"))

    def test_the_package_holds_the_synced_shell_whole_and_its_stamp(self):
        with zipfile.ZipFile(self.omni) as package:
            names = package.namelist()
            self.assertEqual(package.read("engine-file"), b"the engine's own")
        self.assertNotIn(shell_provenance.PREFIX + "gone.js", names)
        self.assertIn(shell_provenance.PREFIX + "manifest.json", names)
        stamp = shell_provenance.packaged(self.omni)
        self.assertEqual({k: stamp[k] for k in self.STAMPED}, self.STAMPED)
        self.assertEqual(stamp["sha256"], shell_provenance.assembled(), "compose would find this checkout's Shell")

    def test_the_record_names_the_packages_shell(self):
        record = self.capture(capture_site.run_dir(self.tmp / "artifacts"))
        self.assertEqual(record["shell"], shell_provenance.packaged(self.omni))
        self.assertIs(record["complete"], True)

    def test_each_run_writes_to_a_directory_of_its_own_and_says_which(self):
        artifacts = self.tmp / "artifacts"
        first, second = capture_site.run_dir(artifacts), capture_site.run_dir(artifacts)
        self.assertNotEqual(first, second)
        self.assertEqual((first.parent, second.parent), (artifacts / capture_site.RAW,) * 2)
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            self.capture(first)
        self.assertIn(f"capture directory: {first}", said.getvalue())
        self.capture(second)
        made = sorted(p.parent for p in (artifacts / capture_site.RAW).glob("*/captures.json"))
        self.assertEqual(made, sorted([first, second]))

    def test_a_run_never_writes_over_or_deletes_a_directory_that_exists(self):
        # Before #895 a second run with the same artifacts directory emptied the first run's folder.
        raw = self.tmp / "artifacts" / capture_site.RAW / "run"
        record = self.capture(raw)
        (raw / ("0" * 20 + ".png")).write_bytes(b"a screenshot of that run")
        before = {p.name: p.read_bytes() for p in raw.iterdir()}
        with self.assertRaisesRegex(SystemExit, "exists"):
            capture_site.capture(raw, ["en-US"], {"bands"})
        self.assertEqual({p.name: p.read_bytes() for p in raw.iterdir()}, before)
        self.assertEqual(json.loads((raw / "captures.json").read_text(encoding="utf-8")), record)

    def test_a_package_without_a_stamp_or_with_another_shell_is_not_captured(self):
        raw = self.tmp / "artifacts" / capture_site.RAW / "run"
        changed = {**self.shell, shell_provenance.PREFIX + "manifest.json": b"{}"}
        for label, package in (("no stamp", {k: v for k, v in self.shell.items() if k != shell_provenance.STAMP}),
                               ("another shell", changed)):  # fmt: skip
            with self.subTest(label):
                dev_sync.rewrite(self.omni, package)
                with self.assertRaisesRegex(SystemExit, "provenance|differs from its stamp"):
                    capture_site.capture(raw, ["en-US"], {"bands"})
                self.assertFalse(raw.exists(), "no directory made for a run that cannot start")

    def test_without_openssl_only_the_window_is_left_out(self):
        """#908: the test CA was made for the window before any scene ran, so a machine without openssl captured
        nothing, not the bands nor the Guard review. Now the window's scene makes it, and fails alone."""
        no_openssl = FileNotFoundError(2, "No such file or directory", "openssl")
        capture_site.scene_protected.side_effect = lambda out, locale, fixtures, meta: fixtures.secure()
        with (
            unittest.mock.patch.object(capture_site, "Fixtures", self.FIXTURES),
            unittest.mock.patch.object(capture_site.subprocess, "run", side_effect=no_openssl),
        ):
            raw = capture_site.run_dir(self.tmp / "artifacts")
            self.assertEqual(capture_site.capture(raw, ["en-US"], {"window", "bands", "guard"}), 1)
        record = json.loads((raw / "captures.json").read_text(encoding="utf-8"))
        self.assertEqual(record["left_out"], ["fig-1 en-US: FileNotFoundError: failed; the message is in the capture's log"])
        self.assertIs(record["complete"], True)
        capture_site.scene_first_profile.assert_called_once()
        capture_site.scene_temporary.assert_called_once()
        self.assertEqual(capture_site.scene_guard.call_count, len(capture_site.THEMES))


class ShellSourceTest(unittest.TestCase):
    """What dev_sync.py stamps: the commit of the checkout and whether its tree had changes, or nothing."""

    def test_a_checkout_clean_and_with_changes_and_a_copy_without_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "file").write_text("one")
            git = ["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "add", "file"], check=True)
            subprocess.run([*git, "-c", "commit.gpgsign=false", "commit", "-qm", "fixture"], check=True)
            head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
            self.assertEqual(shell_provenance.source(root), {"commit": head, "worktree_clean": True})
            (root / "file").write_text("two")
            self.assertEqual(shell_provenance.source(root), {"commit": head, "worktree_clean": False})
            copy = root / "copy"
            copy.mkdir()
            self.assertIsNone(shell_provenance.source(copy))
            shell = root / "shell"
            shell.mkdir()
            (shell / "a.js").write_text("a")
            self.assertIsNone(shell_provenance.stamp(shell, ["a.js"], copy))
            stamped = json.loads(shell_provenance.stamp(shell, ["a.js"], root))
            self.assertEqual(shell_provenance.validate(stamped)["commit"], head)


class FixturesTest(unittest.TestCase):
    """The capture's page server, which needs no build. Only the hero window loads https://<host>/, and its scene
    makes the test CA (`secure`): until then no openssl runs, and a start that fails keeps nothing."""

    def folder(self) -> Path:
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        parent = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(unittest.mock.patch.object(capture_site.tempfile, "mkdtemp", lambda **_: str(parent / "tls")))
        (parent / "tls").mkdir()
        return parent / "tls"

    def test_until_the_window_asks_no_openssl_runs_and_no_tunnel_is_opened(self):
        folder = self.folder()
        with unittest.mock.patch.object(capture_site.subprocess, "run", side_effect=FileNotFoundError("openssl")) as run:
            fixtures = capture_site.Fixtures("en-US")
        try:
            run.assert_not_called()
            self.assertIsNone(fixtures.ca_b64)
            with socket.create_connection(("127.0.0.1", fixtures.port), timeout=5) as conn:
                conn.sendall(f"CONNECT {fixtures.host}:443 HTTP/1.1\r\nHost: {fixtures.host}\r\n\r\n".encode())
                answer = b"".join(iter(lambda: conn.recv(4096), b""))  # to the end: the server closes it
            self.assertIn(b" 403 ", answer.split(b"\r\n")[0])
        finally:
            fixtures.close()
        self.assertFalse(folder.exists())

    def test_a_test_ca_that_fails_half_way_leaves_no_key_behind(self):
        folder = self.folder()
        calls = []

        def run(args, **kwargs):
            calls.append(args)
            if len(calls) == 1:  # the CA and its key are made, then the next openssl step fails
                (folder / "ca.key").write_text("key")
                (folder / "ca.pem").write_text("ca")
                return subprocess.CompletedProcess(args, 0)
            raise subprocess.CalledProcessError(1, args)

        fixtures = capture_site.Fixtures("en-US")
        try:
            with (
                unittest.mock.patch.object(capture_site.subprocess, "run", run),
                self.assertRaises(subprocess.CalledProcessError),
            ):
                fixtures.secure()
            self.assertEqual(len(calls), 2)
            self.assertFalse(folder.exists(), "the test CA's key stayed on disk")
        finally:
            fixtures.close()

    def test_a_page_server_that_does_not_start_leaves_no_folder_behind(self):
        # The second way a start fails, after the folder (and, with the window, the test CA) is made: the page
        # server cannot bind. The error goes on to the caller and the folder is gone.
        folder = self.folder()
        refused = OSError(98, "Address already in use")
        with (
            unittest.mock.patch.object(capture_site.http.server, "ThreadingHTTPServer", side_effect=refused) as server,
            self.assertRaises(OSError) as raised,
        ):
            capture_site.Fixtures("en-US")
        server.assert_called_once()
        self.assertIs(raised.exception, refused)
        self.assertFalse(folder.exists(), "the capture's folder stayed on disk")

    def test_a_page_server_whose_thread_does_not_start_leaves_no_socket_or_folder(self):
        """#908: the third way, after the bind: no thread for the server (a process at its limit of threads)."""
        folder, made = self.folder(), []
        real = http.server.ThreadingHTTPServer

        def server(*args, **kwargs):
            made.append(real(*args, **kwargs))
            return made[-1]

        refused = RuntimeError("can't start new thread")
        with (
            unittest.mock.patch.object(capture_site.http.server, "ThreadingHTTPServer", server),
            unittest.mock.patch.object(capture_site.threading.Thread, "start", side_effect=refused),
            self.assertRaises(RuntimeError) as raised,
        ):
            capture_site.Fixtures("en-US")
        self.assertIs(raised.exception, refused)
        self.assertEqual(made[0].socket.fileno(), -1, "the bound socket stayed open")
        self.assertFalse(folder.exists(), "the capture's folder stayed on disk")


class LeftOutReasonTest(unittest.TestCase):
    def test_the_record_keeps_the_scene_and_the_errors_type_not_its_message(self):
        """#908: a pattern took a path out of the message up to its first space, and the rest of a path with a space
        went into the record. The record says which scene and which kind of error; the message is in the log."""
        for error in (
            FileNotFoundError(2, "No such file or directory", "/home/some one/nulavio/bin/vault-helper"),
            RuntimeError("unexpected tab: ~/My Documents/statement.html"),
        ):
            with self.subTest(error=error):
                said = capture_site.left_out_reason("fig-1 en-US", error)
                self.assertEqual(said, f"fig-1 en-US: {type(error).__name__}: failed; the message is in the capture's log")


@requires_pillow
class SceneStillsTest(unittest.TestCase):
    def test_each_cut_records_the_digest_of_the_checked_webm(self):
        import scene_stills

        clips = scene_stills.CLIPS
        key = "profile-opens-pt-BR"
        record = json.loads((clips / "manifest.json").read_bytes())
        clip = record["recordings"][key]
        record["recordings"] = {key: clip}
        webm = f"{key}.webm"
        digest = next(f["sha256"] for f in clip["files"] if f["file"] == webm)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            frames = root / "frames" / key
            frames.mkdir(parents=True)
            frame = png(*clip["captured_px"])
            timeline = {
                "schema": 1, "scene": clip["scene"], "locale": clip["locale"], "captured": clip["capture"]["utc"],
                "script_blob": clip["capture"]["script_blob"], "buildid": clip["capture"]["buildid"],
                "scale": clip["scale"], "frames": [{"t": 0, "file": "0000.png", "sha256": hashlib.sha256(frame).hexdigest()}],
                "poster": "0000.png", "cursor": [],
            }  # fmt: skip
            (frames / "timeline.json").write_text(json.dumps(timeline), encoding="utf-8")
            (frames / "0000.png").write_bytes(frame)
            (root / "manifest.json").write_text(json.dumps(record), encoding="utf-8")
            (root / webm).write_bytes((clips / webm).read_bytes())
            with unittest.mock.patch.object(scene_stills, "CLIPS", root):
                self.assertEqual(scene_stills.main([str(frames.parent)]), 0)
                saved = (root / "stills.json").read_bytes()
                stills = json.loads(saved)["stills"]
                self.assertEqual(set(stills), {f"{key}-{suffix}.webp" for suffix in ("still", "still-narrow", "detail")})
                for entry in stills.values():
                    self.assertEqual(entry.get("source_webm_sha256"), digest)
                written = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}
                # A still exactly at the budget is not published: the site's test requires each one under it (#908).
                largest = max(entry["bytes"] for entry in stills.values())
                with (
                    unittest.mock.patch.object(scene_stills, "BUDGET", largest),
                    self.assertRaisesRegex(SystemExit, f"{largest} bytes, not under the budget of {largest}"),
                ):
                    scene_stills.main([str(frames.parent)])
                # A frame of the same name and size that is not the one the timeline recorded: another run's (#908).
                (frames / "0000.png").write_bytes(png(*clip["captured_px"], shade=0x81))
                with self.assertRaisesRegex(SystemExit, "0000.png: SHA-256 .* is not the one the timeline recorded"):
                    scene_stills.main([str(frames.parent)])
                (frames / "0000.png").write_bytes(frame)
                # A timeline from before the recorder wrote each frame's hash is not cut either.
                del timeline["frames"][0]["sha256"]
                (frames / "timeline.json").write_text(json.dumps(timeline), encoding="utf-8")
                with self.assertRaisesRegex(SystemExit, "0000.png: the timeline records no SHA-256 for it"):
                    scene_stills.main([str(frames.parent)])
                # Another run writing the stills at the same time: this one stops before it cuts anything.
                with publish_set.exclusive(root), self.assertRaisesRegex(SystemExit, "another run"):
                    scene_stills.main([str(frames.parent)])
                self.assertEqual({p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}, written)
                (root / webm).write_bytes((clips / "profile-opens-en-US.webm").read_bytes())
                with self.assertRaisesRegex(SystemExit, key):
                    scene_stills.main([str(frames.parent)])
                self.assertEqual((root / "stills.json").read_bytes(), saved)

    def test_a_frame_of_another_size_or_a_rectangle_outside_it_is_refused(self):
        import scene_stills

        with tempfile.TemporaryDirectory() as tmp:
            frame = Path(tmp) / "frame.png"
            frame.write_bytes(png(1920, 1200))
            _, size = scene_stills.cut(frame, (0, 0, 800, 500), 1.5, False, [1920, 1200])
            self.assertEqual(size, (1200, 750))
            # #908: at a fractional scale the size is rounded once, as stills.json's `px` is checked against it:
            # rounding each edge made 43 px of x=1, w=29 at 1.5x, where round(29 * 1.5) is 44.
            _, size = scene_stills.cut(frame, (1, 1, 29, 9), 1.5, False, [1920, 1200])
            self.assertEqual(size, (round(29 * 1.5), round(9 * 1.5)))
            with self.assertRaises(SystemExit):  # Pillow would pad the rest of the rectangle
                scene_stills.cut(frame, (0, 0, 800, 500), 1.5, False, [2560, 1600])
            with self.assertRaises(SystemExit):
                scene_stills.cut(frame, (900, 0, 800, 500), 1.5, False, [1920, 1200])

    def test_the_time_of_a_still_is_when_the_video_shows_it(self):
        import scene_stills

        # Captures at 0, 6.414 and 6.5 s: the video (30 frames a second) takes the last capture at or before each
        # of its frames, so the one of 6.414 s is on screen from frame 193 (6.433 s) to frame 195 (6.5 s).
        timeline = {"frames": [{"t": 0.0, "file": "0000.png"}, {"t": 6.414, "file": "0001.png"}, {"t": 6.5, "file": "0002.png"}],
                    "cursor": [], "end": 7.0}  # fmt: skip
        self.assertEqual(scene_stills.shown_s(timeline, "0001.png"), [6.433, 6.5])
        # A capture another one replaces before the next video frame is never shown: it cannot be a still.
        timeline["frames"].insert(2, {"t": 6.42, "file": "0003.png"})
        with self.assertRaises(SystemExit):
            scene_stills.shown_s(timeline, "0001.png")

    def test_frames_that_are_not_the_recorders_own_are_refused_before_anything_is_read(self):
        import scene_stills

        manifest = json.loads((scene_stills.CLIPS / "manifest.json").read_text(encoding="utf-8"))
        key, clip = next(iter(manifest["recordings"].items()))
        timeline = {"schema": 1, "scene": clip["scene"], "locale": clip["locale"], "captured": clip["capture"]["utc"],
                    "script_blob": clip["capture"]["script_blob"], "buildid": clip["capture"]["buildid"],
                    "frames": [{"t": 0.0, "file": "0000.png"}], "poster": "0000.png", "scale": 1.5}  # fmt: skip
        with tempfile.TemporaryDirectory() as tmp:
            root, outside = Path(tmp) / "frames", Path(tmp) / "outside.png"
            outside.write_bytes(png(1920, 1200))
            (root / key).mkdir(parents=True)
            for case in ("name", "link", "timeline-link"):
                with self.subTest(case=case):
                    tl = dict(timeline, frames=[{"t": 0.0, "file": "../../outside.png" if case == "name" else "0000.png"}])
                    target = root / key / "timeline.json"
                    target.unlink(missing_ok=True)
                    frame = root / key / "0000.png"
                    frame.unlink(missing_ok=True)
                    if case == "timeline-link":
                        (Path(tmp) / "tl.json").write_text(json.dumps(tl), encoding="utf-8")
                        target.symlink_to(Path(tmp) / "tl.json")
                    else:
                        target.write_text(json.dumps(tl), encoding="utf-8")
                    if case == "link":
                        frame.symlink_to(outside)
                    with unittest.mock.patch.object(scene_stills, "publish") as publish, self.assertRaises(SystemExit):
                        scene_stills.main([str(root)])
                    publish.assert_not_called()


class PublishSetTest(unittest.TestCase):
    """scripts/site/publish_set.py, which both capture tools write through (#908)."""

    def folder(self) -> Path:
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        (folder / "a.webp").write_bytes(b"old a")
        (folder / "manifest.json").write_bytes(b"old manifest")
        return folder

    @staticmethod
    def files(folder: Path) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in sorted(folder.iterdir())}

    def test_a_signal_during_the_renames_arrives_once_the_set_is_in_place(self):
        folder = self.folder()
        new = {folder / "a.webp": b"new a", folder / "b.webp": b"new b", folder / "manifest.json": b"new manifest"}
        seen, real = [], os.replace

        def replace(src, dst):
            if not seen:  # as `kill` from another shell, after the first rename began: any thread may take it
                os.kill(os.getpid(), signal.SIGTERM)
            seen.append(dst)
            return real(src, dst)

        arrived = []
        previous = signal.signal(signal.SIGTERM, lambda *_: arrived.append(self.files(folder)))
        # Another thread that does not mask the signal: the kernel gives it the signal and Python runs the handler on
        # the main thread at once, so the mask on the publishing thread alone is not enough (#908).
        idle = threading.Event()
        other = threading.Thread(target=idle.wait)
        other.start()
        try:
            with unittest.mock.patch.object(publish_set.os, "replace", replace):
                publish_set.publish(new)
        finally:
            idle.set()
            other.join(5)
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(len(seen), 3)
        expected = {"a.webp": b"new a", "b.webp": b"new b", "manifest.json": b"new manifest"}
        self.assertEqual(arrived, [expected], "the signal came once, with the whole set in place and nothing staged")
        self.assertEqual(self.files(folder), expected)

    def test_ctrl_c_held_with_another_signal_is_delivered_last(self):
        folder = self.folder()
        new = {folder / "a.webp": b"new a", folder / "manifest.json": b"new manifest"}
        real = os.replace
        sent = []

        def replace(src, dst):
            if not sent:  # Ctrl-C, then a kill, both during the renames
                sent.append(True)
                os.kill(os.getpid(), signal.SIGINT)
                os.kill(os.getpid(), signal.SIGTERM)
            return real(src, dst)

        arrived = []
        previous = signal.signal(signal.SIGTERM, lambda *_: arrived.append(self.files(folder)))
        previous_int = signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            with (
                unittest.mock.patch.object(publish_set.os, "replace", replace),
                self.assertRaises(KeyboardInterrupt),
            ):
                publish_set.publish(new)
        finally:
            signal.signal(signal.SIGTERM, previous)
            signal.signal(signal.SIGINT, previous_int)
        expected = {"a.webp": b"new a", "manifest.json": b"new manifest"}
        self.assertEqual(arrived, [expected], "the kill reached its handler before Ctrl-C stopped the run")
        self.assertEqual(self.files(folder), expected)

    def test_a_failed_rename_puts_back_what_was_replaced_and_removes_what_was_new(self):
        folder = self.folder()
        before = self.files(folder)
        new = {folder / "b.webp": b"new b", folder / "a.webp": b"new a", folder / "manifest.json": b"new manifest"}
        real, calls = os.replace, []

        def replace(src, dst):
            calls.append(dst)
            if len(calls) == 3:  # the manifest's rename, after a new picture and a replaced one
                raise OSError(28, "No space left on device")
            return real(src, dst)

        with unittest.mock.patch.object(publish_set.os, "replace", replace), self.assertRaises(OSError):
            publish_set.publish(new)
        self.assertEqual(self.files(folder), before)

    def test_one_run_at_a_time_per_folder(self):
        folder = self.folder()
        with (
            publish_set.exclusive(folder),
            self.assertRaisesRegex(SystemExit, "another run is writing here"),
            publish_set.exclusive(folder),
        ):
            pass
        with publish_set.exclusive(folder):  # free again once the first has finished
            publish_set.publish({folder / "manifest.json": b"new manifest"})
        self.assertEqual(self.files(folder), {"a.webp": b"old a", "manifest.json": b"new manifest"})


def pillow_classes(source: str) -> dict[str, bool]:
    """The module's top-level classes that reach Pillow, each with whether `requires_pillow` decorates it: a class
    that imports PIL or scene_stills (which imports it at the top), or calls capture_site's compose or cut (which
    import it when they run)."""
    found = {}
    for cls in (n for n in ast.parse(source).body if isinstance(n, ast.ClassDef)):
        reaches = False
        for n in ast.walk(cls):
            if isinstance(n, ast.Import):
                reaches |= any(a.name.split(".")[0] in ("PIL", "scene_stills") for a in n.names)
            elif isinstance(n, ast.ImportFrom):
                reaches |= (n.module or "").split(".")[0] in ("PIL", "scene_stills")
            elif isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "capture_site":
                reaches |= n.attr in ("compose", "cut")
        if reaches:
            found[cls.name] = any(isinstance(d, ast.Name) and d.id == "requires_pillow" for d in cls.decorator_list)
    return found


class PillowGateTest(unittest.TestCase):
    """#1104: the tests that need Pillow fail, never skip, in CI. No picture is read, so this runs without Pillow."""

    def test_every_class_that_reaches_pillow_is_decorated_with_requires_pillow(self):
        found = {}
        for path in sorted((ROOT / "tests" / "unit").glob("test*.py")):
            for name, gated in pillow_classes(path.read_text(encoding="utf-8")).items():
                found[f"{path.name}:{name}"] = gated
        for name in ("test_site_capture.py:ComposeTest", "test_site_capture.py:SceneStillsTest", "test_site.py:LandingCutsTest"):
            self.assertIn(name, found)
        self.assertEqual([name for name, gated in found.items() if not gated], [])

    def test_no_unit_test_gates_on_pillow_by_itself(self):
        for path in sorted((ROOT / "tests" / "unit").glob("test*.py")):
            with self.subTest(path=path.name):
                self.assertNotRegex(path.read_text(encoding="utf-8"), r"find_spec\(\s*[\"']PIL")

    def test_the_detector_flags_an_undecorated_class_and_leaves_the_rest(self):
        source = (
            "class Direct(unittest.TestCase):\n    def test(self):\n        from PIL import Image\n"
            "class Stills(unittest.TestCase):\n    def test(self):\n        import scene_stills\n"
            "class Compose(unittest.TestCase):\n    def test(self):\n        capture_site.compose(raw)\n"
            "@requires_pillow\nclass Gated(unittest.TestCase):\n    def test(self):\n        capture_site.cut()\n"
            "class Kept(unittest.TestCase):\n    def test(self):\n        capture_site.kept_files([], set(), 'A', 'A')\n"
        )
        self.assertEqual(pillow_classes(source), {"Direct": False, "Stills": False, "Compose": False, "Gated": True})

    def test_without_pillow_a_class_is_skipped_or_under_the_knob_fails(self):
        def run(env: dict) -> unittest.TestResult:
            outside = {k: v for k, v in os.environ.items() if k != KNOB}
            with (
                unittest.mock.patch.dict(os.environ, outside | env, clear=True),
                unittest.mock.patch("pillow_tool.available", return_value=False),
            ):

                class Needs(unittest.TestCase):
                    def test_it(self):
                        pass

                gated = requires_pillow(Needs)
            result = unittest.TestResult()
            unittest.TestLoader().loadTestsFromTestCase(gated).run(result)
            return result

        skipped = run({})
        self.assertEqual((len(skipped.skipped), len(skipped.errors), skipped.testsRun), (1, 0, 1))
        failed = run({KNOB: "1"})
        self.assertEqual((len(failed.skipped), len(failed.errors)), (0, 1))
        self.assertIn(f"{KNOB}=1 but Pillow is not installed", failed.errors[0][1])


if __name__ == "__main__":
    unittest.main()
