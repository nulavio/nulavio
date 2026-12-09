"""The social media art (#175): generated from the brand sources by one command, in the sizes the networks ask for."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import io
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "brand"))
sys.path.insert(0, str(ROOT / "tests" / "lib"))

import build_logo  # noqa: E402
import build_social  # noqa: E402
from pillow_tool import requires_pillow  # noqa: E402

SVG_NS = "{http://www.w3.org/2000/svg}"
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
SCRIPT = ROOT / "scripts" / "brand" / "build_social.py"


def png_size(path: Path) -> tuple[int, int]:
    data = path.read_bytes()[:24]
    assert data[:8] == b"\x89PNG\r\n\x1a\n", f"{path} is not a PNG"
    return struct.unpack(">II", data[16:24])


def numbers(element: ET.Element, *names: str) -> list[float]:
    return [float(element.get(name)) for name in names]


class SocialArtTest(unittest.TestCase):
    def test_committed_svgs_are_the_generated_ones(self):
        generated = build_social.all_svgs()
        committed = sorted(str(p.relative_to(build_social.OUT)) for p in build_social.OUT.rglob("*.svg"))
        self.assertEqual(committed, sorted(generated), "run scripts/brand/build_social.py")
        for rel, text in generated.items():
            with self.subTest(svg=rel):
                self.assertEqual((build_social.OUT / rel).read_text(encoding="utf-8"), text, "run scripts/brand/build_social.py")

    def test_every_file_has_its_size(self):
        expected = {"profile/avatar": (400, 400), "github/social-preview": build_social.GITHUB_SIZE}
        expected |= {f"profile/header-{lang}": build_social.HEADER_SIZE for lang in build_social.TAGLINE}
        for lang in build_social.SAMPLES:
            for fmt, (w, h, _margin, _free) in build_social.FORMATS.items():
                expected[f"posts/{fmt}-{lang}"] = (w, h)
        self.assertEqual(
            {k: v[:2] for k, v in build_social.FORMATS.items()},
            {"16x9": (1600, 900), "1x1": (1080, 1080), "4x5": (1080, 1350), "9x16": (1080, 1920)},
        )
        for stem, size in expected.items():
            with self.subTest(file=stem):
                root = ET.fromstring((build_social.OUT / f"{stem}.svg").read_text(encoding="utf-8"))
                self.assertEqual((int(root.get("width")), int(root.get("height"))), size)
                self.assertIsNotNone(root.find(f"{SVG_NS}title"))
                self.assertEqual(png_size(build_social.OUT / f"{stem}.png"), size, "run scripts/brand/build_social.py")
        # Two 750 px panels (black, white) over the 1500 x 500 header: the avatar samples at their real 400 and 48 px.
        self.assertEqual(png_size(build_social.OUT / "crop-check.png"), (1500, 460 + build_social.HEADER_SIZE[1]))
        # Three columns of 620 px, a row of labels over each row of pictures: 600 px wide, the small ones
        # with their squares, the 16:9 centre crops, and the GitHub image's 1.91:1 crop.
        label = build_social.SHEET_LABEL
        self.assertEqual(png_size(build_social.OUT / "link-previews.png"), (1860, 4 * label + 357 + 178 + 357 + 357))

    def test_the_github_preview_is_what_github_asks_for(self):
        """#199, and GitHub's page on the social preview: 1280 x 640, a PNG under 1 MB, a solid background."""
        self.assertEqual(build_social.GITHUB_SIZE, (1280, 640))
        data = (build_social.OUT / "github" / "social-preview.png").read_bytes()
        self.assertLess(len(data), build_social.GITHUB_MAX_BYTES)
        self.assertEqual(data[25], 2, "colour type 2: RGB, no alpha channel for a network to fill in")
        self.assertNotIn(b"tRNS", data[:200])
        root = ET.fromstring(build_social.github_svg())
        self.assertEqual((root.get(XML_LANG), root.find(f"{SVG_NS}title").text), ("en", "Nulavio"))
        said = " ".join(build_social.GITHUB_LINE.split())
        self.assertEqual(root.find(f"{SVG_NS}desc").text, f"{said} {build_social.GITHUB_FOOTER}")
        drawn = ["".join(span.itertext()) for span in root.iter(f"{SVG_NS}tspan")]
        self.assertEqual(
            drawn, [*build_social.GITHUB_LINE.split("\n"), build_social.GITHUB_FOOTER], "the name, one line, the address"
        )
        self.assertNotRegex(" ".join(drawn).lower(), r"\d|protect|secur|safe|private|privacy", "no count and no promise")
        self.assertNotRegex(
            " ".join(drawn).lower(), r"mozilla|firefox|gecko", "the engine is named with its notice, or not at all"
        )

    def test_the_github_preview_keeps_what_is_read_inside_the_margin(self):
        width, height = build_social.GITHUB_SIZE
        margin = build_social.GITHUB_MARGIN
        self.assertGreaterEqual(margin, (width - height * 16 / 9) / 2 + 16, "a 16:9 centre crop leaves the text a margin")
        text = build_social.github_svg()
        self.assertIn(f'd="{build_logo.initial_route()}"', text)  # the lockup, never the symbol beside the name
        self.assertNotIn(f'd="{build_logo.ROUTE}"', text)
        root = ET.fromstring(text)
        group = next(g for g in root.iter(f"{SVG_NS}g") if g.get("transform", "").startswith("translate("))
        x, y = (float(v) for v in group.get("transform")[len("translate(") :].split(")")[0].split())
        scale = float(group.get("transform").split("scale(")[1].split(")")[0])
        view = [float(v) for v in build_logo.initial_lockup_parts(build_logo.MINT, build_logo.CLOUD)[0].split()]
        self.assertGreaterEqual(x, margin)
        self.assertGreaterEqual(y, margin)
        self.assertLessEqual(x + view[2] * scale, width - margin)
        self.assertGreaterEqual(view[2] * scale, width * 0.45, "the name is the picture: read at a thumbnail's size")
        for element in root.iter(f"{SVG_NS}text"):
            size, weight = float(element.get("font-size")), int(element.get("font-weight"))
            for span in element.iter(f"{SVG_NS}tspan"):
                sx, sy = numbers(span, "x", "y")
                self.assertGreaterEqual(sx, margin)
                self.assertLessEqual(sx + build_social.advance(span.text, size, weight), width - margin)
                self.assertGreater(sy - size, y, "below the name's top")
                self.assertLessEqual(sy, height - margin)
        # Nothing is drawn beside the name: a detail of the mark there was read as a character after it
        # ("Nulavio !"). Outside the lockup, the only shapes are the three points before the address.
        inside = {id(e) for e in group.iter()}
        loose = [e for e in root.iter() if id(e) not in inside and e.tag in (f"{SVG_NS}path", f"{SVG_NS}circle")]
        footer = next(s for s in root.iter(f"{SVG_NS}tspan") if s.text == build_social.GITHUB_FOOTER)
        self.assertEqual([e.tag for e in loose], [f"{SVG_NS}circle"] * 3)
        for point in loose:
            self.assertLess(float(point.get("cx")) + float(point.get("r")), float(footer.get("x")))
        self.assertIsNone(next((e for e in root.iter() if e.get("aria-hidden")), None))

    def test_the_github_preview_is_still_read_when_small(self):
        root = ET.fromstring(build_social.github_svg())
        self.assertGreaterEqual(min(float(e.get("font-size")) for e in root.iter(f"{SVG_NS}text")), 36)

    def test_the_github_card_is_dithered_over_the_background_this_script_draws(self):
        """rasterise_card draws the glow itself, at 16 bits with a seeded grain, and the rest of the
        SVG over it: so the SVG holds that background once, and a file that does not is refused."""
        width, height = build_social.GITHUB_SIZE
        self.assertEqual(build_social.github_svg().count(build_social.background(width, height)), 1)
        self.assertEqual(build_social.glow(width, height), (1126, 640, 960))
        with tempfile.TemporaryDirectory() as tmp:
            other = Path(tmp) / "other.svg"
            other.write_text(build_social.avatar_svg(), encoding="utf-8")
            with mock.patch.object(build_social.subprocess, "run") as run, self.assertRaisesRegex(ValueError, "background"):
                build_social.rasterise_card(other, Path(tmp) / "other.png")
            run.assert_not_called()
            card = Path(tmp) / "card.svg"
            card.write_text(build_social.github_svg(), encoding="utf-8")
            with mock.patch.object(build_social.subprocess, "run") as run:
                build_social.rasterise_card(card, Path(tmp) / "card.png")
        command = run.call_args.args[0]
        self.assertEqual(command[0], "magick")
        self.assertIn("-seed", command, "seeded: two runs write the same file")
        self.assertIn(f"radial-gradient:{build_social.GLOW}-{build_social.CANVAS}", command)
        self.assertIn("png:color-type=2", command)

    def test_a_line_too_wide_for_the_github_preview_is_refused(self):
        with (
            mock.patch.object(build_social, "GITHUB_LINE", "An open-source browser " * 4),
            self.assertRaisesRegex(ValueError, "wider"),
        ):
            build_social.github_svg()

    def test_a_line_that_would_push_the_name_into_the_margin_is_refused(self):
        with mock.patch.object(build_social, "GITHUB_LINE", "One.\nTwo."):
            build_social.github_svg()  # two short lines still leave the name inside the margin
        with mock.patch.object(build_social, "GITHUB_LINE", "One.\nTwo.\nThree."), self.assertRaisesRegex(ValueError, "margin"):
            build_social.github_svg()

    def test_an_imagemagick_that_cannot_dither_the_card_is_refused_first(self):
        """Q8 without HDRI rounds the half-level grain away: refused before a file is written."""
        for build, fit in (("Q16-HDRI", True), ("Q16", True), ("Q8-HDRI", True), ("Q8", False), ("", False)):
            said = mock.Mock(stdout=f"Version: ImageMagick 7.1.2-35 {build} x86_64 https://imagemagick.org\n")
            with self.subTest(build=build), mock.patch.object(build_social.subprocess, "run", return_value=said):
                if fit:
                    build_social.card_rasteriser()
                else:
                    self.assertRaisesRegex(ValueError, "Q16 or an HDRI", build_social.card_rasteriser)
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(build_social, "OUT", Path(tmp) / "social"),
            mock.patch.object(build_social, "card_rasteriser", side_effect=ValueError("Q8")),
            self.assertRaises(ValueError),
        ):
            build_social.write_all()
        self.assertFalse((Path(tmp) / "social").exists(), "nothing written")

    def fc_match(self, answers: dict[int, str]):
        """fc-match as a host with these answers would give them: fontconfig weight -> "family\\nweight"."""
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            weight = int(command[-1].rpartition("weight=")[2])
            return mock.Mock(stdout=answers[weight])

        return calls, run

    def test_the_text_font_is_required_in_every_weight_that_is_measured(self):
        # #870: without Noto Sans librsvg draws another font, which the measured widths do not describe.
        noto = {80: "Noto Sans\n80", 180: "Noto Sans,Noto Sans SemiBold\n180", 200: "Noto Sans\n200"}
        cases = (
            (noto, None),
            ({w: "Noto Sans\n[0 210]" for w in noto}, None),  # a variable face, fontconfig weights 0 to 210
            ({**noto, 200: "DejaVu Sans\n200"}, "at weight 700 resolves to 'DejaVu Sans'"),
            ({w: "DejaVu Sans\n80" for w in noto}, "at weight 400 resolves to 'DejaVu Sans'"),
            ({**noto, 200: "Noto Sans\n80"}, "weight 700 resolves to fontconfig weight '80', not 200"),
            ({**noto, 180: "Noto Sans\n[100 150]"}, "weight 600 resolves to fontconfig weight"),
            ({**noto, 80: "\n"}, "resolves to nothing"),
        )
        for answers, refused in cases:
            calls, run = self.fc_match(answers)
            with (
                self.subTest(answers=answers),
                mock.patch.object(build_social.shutil, "which", return_value="/usr/bin/fc-match"),
                mock.patch.object(build_social.subprocess, "run", run),
            ):
                if refused is None:
                    build_social.require_font()
                    self.assertEqual(
                        [c[-1] for c in calls], ["Noto Sans:weight=80", "Noto Sans:weight=180", "Noto Sans:weight=200"]
                    )
                else:
                    with self.assertRaisesRegex(ValueError, re.escape(refused)):
                        build_social.require_font()
        self.assertEqual(sorted(build_social.FC_WEIGHTS), sorted(build_social._ADVANCE))  # every measured weight is asked for
        with (
            mock.patch.object(build_social.shutil, "which", return_value=None),
            self.assertRaisesRegex(ValueError, "no fc-match on this host"),
        ):
            build_social.require_font()

    def test_a_missing_font_is_refused_before_anything_is_written(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(build_social, "OUT", Path(tmp) / "social"),
            mock.patch.object(build_social, "card_rasteriser", lambda: None),
            mock.patch.object(build_social, "require_font", side_effect=ValueError("no Noto Sans")),
            self.assertRaisesRegex(ValueError, "no Noto Sans"),
        ):
            build_social.write_all()
        self.assertFalse((Path(tmp) / "social").exists(), "nothing written")
        with tempfile.TemporaryDirectory() as tmp:
            post = Path(tmp) / "post.json"
            post.write_text(json.dumps(build_social.SAMPLES["en"]), encoding="utf-8")
            out = Path(tmp) / "out"
            argv = ["build_social.py", "post", "--text", str(post), "--out", str(out)]
            with (
                mock.patch.object(sys, "argv", argv),
                mock.patch.object(build_social.shutil, "which", return_value="/usr/bin/magick"),
                mock.patch.object(build_social, "require_font", side_effect=ValueError("no Noto Sans")),
                mock.patch.object(build_social, "rasterise") as rasterise,
                contextlib.redirect_stderr(io.StringIO()) as said,
            ):
                self.assertEqual(build_social.main(), 1)
            self.assertIn("no Noto Sans", said.getvalue())
            self.assertEqual(rasterise.call_count, 0)
            self.assertFalse(out.exists())

    def test_a_card_over_githubs_limit_leaves_the_one_before_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            png = Path(tmp) / "social-preview.png"
            png.write_bytes(b"the card before")
            big = lambda source, out: out.write_bytes(b"0" * build_social.GITHUB_MAX_BYTES)  # noqa: E731
            with mock.patch.object(build_social, "rasterise_card", big), self.assertRaisesRegex(ValueError, "1 MB"):
                build_social.write_card(Path(tmp) / "card.svg", png)
            self.assertEqual(png.read_bytes(), b"the card before")
            self.assertEqual([p.name for p in Path(tmp).iterdir()], [png.name])
            small = lambda source, out: out.write_bytes(b"a new card")  # noqa: E731
            with mock.patch.object(build_social, "rasterise_card", small):
                build_social.write_card(Path(tmp) / "card.svg", png)
            self.assertEqual(png.read_bytes(), b"a new card")
            self.assertEqual([p.name for p in Path(tmp).iterdir()], [png.name])

    def test_a_card_whose_render_fails_leaves_the_one_before_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            png = Path(tmp) / "social-preview.png"
            png.write_bytes(b"the card before")

            def fails(source, out):
                out.write_bytes(b"half a card")
                raise subprocess.CalledProcessError(1, ["magick"])

            with mock.patch.object(build_social, "rasterise_card", fails), self.assertRaises(subprocess.CalledProcessError):
                build_social.write_card(Path(tmp) / "card.svg", png)
            self.assertEqual(png.read_bytes(), b"the card before")
            self.assertEqual([p.name for p in Path(tmp).iterdir()], [png.name])

    def test_two_runs_drawing_the_card_at_once_do_not_share_where_they_draw_it(self):
        """Run B draws and moves its card while run A is drawing its own: neither moves or deletes the
        other's, and A's is checked and moved in whole (#870)."""
        with tempfile.TemporaryDirectory() as tmp:
            png = Path(tmp) / "social-preview.png"
            png.write_bytes(b"the card before")
            drawn = []

            def draws(source, out):
                drawn.append(out)
                if len(drawn) == 1:  # A, with B run to the end in between
                    out.write_bytes(b"A's card")
                    build_social.write_card(source, png)
                    self.assertEqual(out.read_bytes(), b"A's card")
                else:
                    out.write_bytes(b"B's card")

            with mock.patch.object(build_social, "rasterise_card", draws):
                build_social.write_card(Path(tmp) / "card.svg", png)
            self.assertEqual(png.read_bytes(), b"A's card")
            self.assertNotEqual(drawn[0].parent, drawn[1].parent)
            self.assertEqual([p.name for p in Path(tmp).iterdir()], [png.name])

    def test_a_full_run_is_refused_while_another_run_writes_into_its_directories(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(build_social, "OUT", Path(tmp) / "social"):
            out = build_social.OUT
            (out / "posts").mkdir(parents=True)
            (out / "posts" / "16x9-en.svg").write_text("the post before", encoding="utf-8")
            for held in (out, out / "posts"):  # another full run, or a post run into posts/
                other_run = os.open(held, os.O_RDONLY)
                try:
                    fcntl.flock(other_run, fcntl.LOCK_EX)
                    with self.subTest(held=held.name), self.assertRaisesRegex(build_social.Busy, "another run is writing"):
                        build_social.write_all(svg_only=True)
                finally:
                    os.close(other_run)
                self.assertEqual((out / "posts" / "16x9-en.svg").read_text(encoding="utf-8"), "the post before")
                self.assertFalse((out / "profile" / "avatar.svg").exists(), "nothing written")
            build_social.write_all(svg_only=True)
            self.assertNotEqual((out / "posts" / "16x9-en.svg").read_text(encoding="utf-8"), "the post before")
            self.assertEqual(sorted(p.name for p in out.rglob(".*")), [])  # no lock file, nothing left behind
            other_run = os.open(out, os.O_RDONLY)
            try:
                fcntl.flock(other_run, fcntl.LOCK_EX | fcntl.LOCK_NB)  # released once done
            finally:
                os.close(other_run)

    def test_both_languages_for_every_post_format(self):
        self.assertEqual(sorted(build_social.SAMPLES), ["en", "pt-BR"])
        self.assertEqual(sorted(build_social.TAGLINE), ["en", "pt-BR"])
        for fmt in build_social.FORMATS:
            for lang in ("en", "pt-BR"):
                text = (build_social.OUT / "posts" / f"{fmt}-{lang}.svg").read_text(encoding="utf-8")
                self.assertIn(f'xml:lang="{lang}"', text)

    def test_the_marks_come_from_the_logo_generator(self):
        avatar = build_social.avatar_svg()
        self.assertIn(f'd="{build_logo.ROUTE}"', avatar)
        self.assertIn(f"scale({build_logo.n(build_logo.ICON_SCALE)})", avatar)
        self.assertNotIn("rx=", avatar, "full bleed: a circle crop must show no tile corner")
        for text in (build_social.header_svg("en"), build_social.post_svg("1x1", build_social.SAMPLES["en"])):
            self.assertIn(f'd="{build_logo.initial_route()}"', text)  # the lockup, never the symbol beside the name
            self.assertNotIn(f'd="{build_logo.ROUTE}"', text)

    def test_the_avatar_route_fits_inside_its_circle(self):
        half_w, half_h = 46 * build_logo.ICON_SCALE / 2, 54.1 * build_logo.ICON_SCALE / 2
        self.assertLess((half_w**2 + half_h**2) ** 0.5, 48 * 0.9)  # inside the circle, with a margin

    def test_header_text_stays_out_of_the_avatar_and_the_cropped_bands(self):
        for lang in build_social.TAGLINE:
            root = ET.fromstring(build_social.header_svg(lang))
            group = next(g for g in root.iter(f"{SVG_NS}g") if g.get("transform", "").startswith("translate("))
            x, y = (float(v) for v in group.get("transform")[len("translate(") :].split(")")[0].split())
            self.assertGreater(x, build_social.AVATAR_ZONE[2])
            self.assertGreaterEqual(y, build_social.SAFE_BAND)
            for span in root.iter(f"{SVG_NS}tspan"):
                sx, sy = numbers(span, "x", "y")
                self.assertGreater(sx, build_social.AVATAR_ZONE[2])
                self.assertLess(sy, build_social.HEADER_SIZE[1] - build_social.SAFE_BAND)

    def test_story_text_stays_clear_of_the_top_and_bottom(self):
        _w, h, _margin, (top, bottom) = build_social.FORMATS["9x16"]
        root = ET.fromstring(build_social.post_svg("9x16", build_social.SAMPLES["pt-BR"]))
        for span in root.iter(f"{SVG_NS}tspan"):
            self.assertGreater(float(span.get("y")), top)
            self.assertLess(float(span.get("y")), h - bottom)

    def test_text_is_input_and_escaped(self):
        post = {"lang": "en", "kicker": "Release <notes>", "title": 'A & B\n"quoted"', "body": "x", "footer": "nulavio.net"}
        text = build_social.post_svg("16x9", post)
        ET.fromstring(text)
        self.assertIn("A &amp; B", text)
        self.assertIn("RELEASE &lt;NOTES&gt;", text)
        self.assertNotIn("<notes>", text)
        with self.assertRaises(ValueError):
            build_social.post_svg("16x9", {"lang": "en", "title": "x", "href": "https://example.com"})
        with self.assertRaises(ValueError):
            build_social.post_svg("1x1", {"lang": "en", "title": "word " * 200})

    def test_one_command_renders_a_new_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "post.json"
            source.write_text(json.dumps({"lang": "pt-BR", "title": "Nova versão"}), encoding="utf-8")
            done = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(ROOT / "scripts" / "brand" / "build_social.py"),
                    "--svg-only",
                    "post",
                    "--text",
                    str(source),
                    "--out",
                    tmp,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(
                sorted(p.name for p in Path(tmp).glob("*.svg")), sorted(f"{f}-pt-BR.svg" for f in build_social.FORMATS)
            )

    def test_the_image_carries_its_language_and_its_whole_text(self):
        # role="img" hides the children: the name is <title>, the rest of the visible text is <desc>,
        # and the language is on the root, where it also covers the name.
        cases = [(f"profile/header-{lang}.svg", lang, [tagline]) for lang, tagline in build_social.TAGLINE.items()]
        for lang, sample in build_social.SAMPLES.items():
            rest = [sample["kicker"], sample["body"], sample["footer"]]
            cases += [(f"posts/{fmt}-{lang}.svg", lang, rest) for fmt in build_social.FORMATS]
        for rel, lang, rest in cases:
            with self.subTest(svg=rel):
                root = ET.fromstring((build_social.OUT / rel).read_text(encoding="utf-8"))
                self.assertEqual(root.get(XML_LANG), lang)
                self.assertEqual(root.get("role"), "img")
                title, desc = root.find(f"{SVG_NS}title"), root.find(f"{SVG_NS}desc")
                self.assertEqual(root.get("aria-labelledby"), title.get("id"))
                self.assertIsNotNone(desc, "the text beside the title has no accessible equivalent")
                self.assertEqual(root.get("aria-describedby"), desc.get("id"))
                self.assertNotEqual(title.get("id"), desc.get("id"))
                for visible in rest:
                    self.assertIn(visible, desc.text)
        for text in (build_social.avatar_svg(), build_social.post_svg("1x1", {"lang": "en", "title": "Only a title"})):
            root = ET.fromstring(text)
            self.assertIsNone(root.find(f"{SVG_NS}desc"))  # nothing to describe: no empty element, no dangling reference
            self.assertIsNone(root.get("aria-describedby"))
        self.assertIsNone(ET.fromstring(build_social.avatar_svg()).get(XML_LANG))  # a name only, the same in every language

    def test_every_line_is_measured_against_its_width(self):
        for lang, sample in build_social.SAMPLES.items():
            for fmt, (width, _h, margin, _free) in build_social.FORMATS.items():
                root = ET.fromstring(build_social.post_svg(fmt, sample))
                for element in root.iter(f"{SVG_NS}text"):
                    size, weight = float(element.get("font-size")), int(element.get("font-weight"))
                    for span in element.iter(f"{SVG_NS}tspan"):
                        with self.subTest(fmt=fmt, lang=lang, line=span.text):
                            end = float(span.get("x")) + build_social.advance(span.text, size, weight)
                            self.assertLessEqual(end, width - margin)
        # Sixteen capital Ws are fewer characters than the old count allowed, and 1361 px wide at 88 px bold.
        self.assertGreater(build_social.advance("W" * 16, 88, 700), 1080)
        refused = (
            {"title": "W" * 40},  # one word, no place to break it
            {"title": "W" * 16},
            {"title": "x", "body": "M" * 40},
            {"title": "x", "kicker": "release notes for everyone who waited " * 2},  # set in capitals, on one line
            {"title": "x", "footer": "nulavio.net/en/download/" + "a-long-address/" * 5},  # one line, right of the trail
        )
        for extra in refused:
            with self.subTest(post=extra), self.assertRaisesRegex(ValueError, "wid"):
                build_social.post_svg("1x1", {"lang": "en", **extra})
        # Two wide words that the old count kept on one line (17 characters): they take two.
        lines = build_social.wrap("MMMMMMMM MMMMMMMM", 88.0, 904.0, 700)
        self.assertEqual(lines, ["MMMMMMMM", "MMMMMMMM"])
        self.assertEqual(build_social.wrap("il il il il il il il il", 88.0, 904.0, 700), ["il il il il il il il il"])

    def test_the_top_check_uses_the_topmost_line(self):
        # 16:9, six title lines under a kicker: the kicker's 30 px line clears the lockup (its baseline is at
        # 243.6 px, the lockup ends at 156.7 px). The check measured it as an 88 px title line and refused.
        six = {"lang": "en", "kicker": "News", "title": "a\nb\nc\nd\ne\nf"}
        root = ET.fromstring(build_social.post_svg("16x9", six))
        self.assertEqual(len(list(root.iter(f"{SVG_NS}tspan"))), 7)
        with self.assertRaisesRegex(ValueError, "does not fit"):
            build_social.post_svg("16x9", {**six, "title": six["title"] + "\ng"})
        with self.assertRaisesRegex(ValueError, "does not fit"):  # without a kicker the title is the top line
            build_social.post_svg("16x9", {"lang": "en", "title": "a\nb\nc\nd\ne\nf\ng"})

    def test_a_post_is_checked_before_anything_is_written(self):
        good = {"lang": "en", "title": "x"}
        refused = {
            "a list": ["lang", "title"],
            "null": None,
            "a string": "lang title",
            "blank title": {**good, "title": " \n "},
            "empty title": {**good, "title": ""},
            "lang with a slash": {**good, "lang": "en/../../x"},
            "lang with dots": {**good, "lang": ".."},
            "lang with a quote": {**good, "lang": 'en" onload="x'},
            "empty lang": {**good, "lang": ""},
            "NUL": {**good, "title": "a\x00b"},
            "a control character": {**good, "body": "a\x1bb"},
            "a lone surrogate": {**good, "footer": "a\ud800b"},
            "U+FFFE": {**good, "kicker": "a\ufffeb"},
            "a number": {**good, "body": 3},
            "an arrow, which Noto Sans does not have": {**good, "title": "160.0 \u2192 161.0"},
            "a kicker whose capital is not measured": {**good, "kicker": "\u00ff"},
        }
        for what, post in refused.items():
            with self.subTest(post=what), self.assertRaises(ValueError):
                build_social.validate(post)
        for lang in ("en", "pt-BR", "es-419", "zh-Hant-TW", "zh-Hant", "de-CH-1901", "de-1996", "sl-rozaj-biske", "fil"):
            self.assertEqual(build_social.validate({**good, "lang": lang})["lang"], lang)
        # Not a tag BCP 47 can build: two regions, two scripts, a region before a script, a repeated
        # variant, an empty subtag, and the forms this script does not take (extension, private use,
        # grandfathered). Each would have reached xml:lang.
        malformed = ("en-US-GB", "en-Latn-Cyrl", "en-US-Latn", "de-1901-1901", "de-CH-1901-1901", "pt-BR-", "en--US")
        for lang in (*malformed, "en-US-u-ca-gregory", "en-x-priv", "i-klingon", "e", "abcd", "en_US", "\u00ebn", "en-U\uff33"):
            with self.subTest(lang=lang), self.assertRaisesRegex(ValueError, "language tag"):
                build_social.validate({**good, "lang": lang})
        spaced = {**good, "kicker": " Notas \t da  versão\n", "body": "ÿ “aspas” — €", "footer": " nulavio.net "}
        kept = build_social.validate(spaced)
        self.assertEqual((kept["kicker"], kept["footer"]), ("Notas da versão", "nulavio.net"))  # one line each

    def test_a_line_never_breaks_at_a_no_break_space(self):
        # 1:1 at 88 px bold has 904 px: "Download up to 10 GB" breaks before "GB" when the last space is an
        # ordinary one. The no-break space is the author's word that the number and its unit stay together.
        self.assertEqual(build_social.wrap("Download up to 10 GB", 88.0, 904.0, 700), ["Download up to 10", "GB"])
        self.assertEqual(build_social.wrap("Download up to 10\u00a0GB", 88.0, 904.0, 700), ["Download up to", "10\u00a0GB"])
        self.assertEqual(build_social.advance("10\u00a0GB", 88.0, 700), build_social.advance("10 GB", 88.0, 700))
        post = {"lang": "en", "title": "Download up to 10\u00a0GB", "body": "Up to 10\u00a0GB \u00a0a day."}
        text = build_social.post_svg("1x1", post)
        lines = [span.text for span in ET.fromstring(text).iter(f"{SVG_NS}tspan")]
        self.assertEqual(lines, ["Up to 10\u00a0GB \u00a0a day.", "Download up to", "10\u00a0GB"])
        self.assertIn(">10&#160;GB</tspan>", text)  # written as a reference, so that it shows in the file
        self.assertNotIn("\u00a0", text)
        with self.assertRaisesRegex(ValueError, "wider than the card"):  # joined words are one word
            build_social.post_svg("1x1", {"lang": "en", "title": "\u00a0".join(["Download"] * 4)})

    def test_a_no_break_space_at_the_edge_of_a_line_is_kept(self):
        # wrap() stripped each line as it began, and strip() takes a no-break space: an indent the author
        # wrote on a second line, or one closing a line, was dropped from a text validate() had kept.
        self.assertEqual(build_social.wrap("A\n\u00a0B", 88.0, 904.0, 700), ["A", "\u00a0B"])
        self.assertEqual(build_social.wrap("A\u00a0\nB  C", 88.0, 904.0, 700), ["A\u00a0", "B C"])
        post = build_social.validate({"lang": "en", "title": "A\n\u00a0B"})
        self.assertEqual(post["title"], "A\n\u00a0B")
        root = ET.fromstring(build_social.post_svg("1x1", post))
        self.assertEqual([span.text for span in root.iter(f"{SVG_NS}tspan")], ["A", "\u00a0B"])

    def test_every_line_break_is_a_line_and_other_white_space_is_refused(self):
        for separator in ("\n", "\r\n", "\r", "\u2028", "\u2029"):
            with self.subTest(separator=separator):
                post = build_social.validate({"lang": "en", "title": f"a{separator}b", "body": f"c{separator}d"})
                self.assertEqual((post["title"], post["body"]), ("a\nb", "c\nd"))
                root = ET.fromstring(build_social.post_svg("16x9", {"lang": "en", "title": f"a{separator}b"}))
                self.assertEqual([span.text for span in root.iter(f"{SVG_NS}tspan")], ["a", "b"])
        # White space that is neither a space, a tab nor one of those line breaks would be drawn as a space
        # where its author meant something else (or nothing XML can hold): refused, as the unmeasured are.
        for other in ("\x0b", "\x0c", "\x1c", "\x1f", "\x85", "\u2003", "\u202f", "\u3000", "\ufeff"):
            for key in ("kicker", "title", "body", "footer"):
                with self.subTest(other=other, key=key), self.assertRaisesRegex(ValueError, f"U\\+{ord(other):04X}"):
                    build_social.validate({"lang": "en", "title": "x", key: f"a{other}b"})
        self.assertEqual(build_social.wrap("a\tb  c", 88.0, 904.0, 700), ["a b c"])

    def test_white_space_around_a_text_is_not_a_line(self):
        # Six title lines and a footer fit 16:9 without a body. A body of three spaces was a line of
        # nothing that took 86.4 px and pushed the title into the lockup.
        six = {"lang": "en", "title": "a\nb\nc\nd\ne\nf", "footer": "nulavio.net"}
        plain = build_social.post_svg("16x9", six)
        for body in ("", "   ", " \n\t\n ", "\u00a0", "\r\n"):
            with self.subTest(body=body):
                self.assertEqual(build_social.post_svg("16x9", {**six, "body": body}), plain)
        self.assertEqual(build_social.post_svg("16x9", {**six, "title": "\n" + six["title"] + " \n"}), plain)
        kept = build_social.validate({"lang": "en", "title": "a\n\nb", "body": "\nc\n\nd\n"})
        self.assertEqual((kept["title"], kept["body"]), ("a\n\nb", "c\n\nd"))  # the breaks inside stay

    def run_post(self, post: object, out: Path, *, raw: str | None = None) -> subprocess.CompletedProcess:
        source = out.parent / "post.json"
        source.write_text(raw if raw is not None else json.dumps(post), encoding="utf-8")
        command = [sys.executable, "-I", str(SCRIPT), "--svg-only", "post", "--text", str(source), "--out", str(out)]
        return subprocess.run(command, capture_output=True, text=True, check=False)

    def test_a_refused_post_leaves_the_directory_as_it_was(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            self.assertEqual(self.run_post({"lang": "en", "title": "First"}, out).returncode, 0)
            before = {p.name: p.read_bytes() for p in out.iterdir()}
            self.assertEqual(sorted(before), sorted(f"{f}-en.svg" for f in build_social.FORMATS))
            # Five lines of two ten-letter words fit 16:9 as they are; in 1:1 each wraps, and ten lines do not fit.
            title = "\n".join(["abcdefghij abcdefghij"] * 5)
            build_social.post_svg("16x9", {"lang": "en", "title": title})
            with self.assertRaises(ValueError):
                build_social.post_svg("1x1", {"lang": "en", "title": title})
            bad = (
                ({"lang": "en", "title": title}, None),
                ({"lang": "en/x", "title": "x"}, None),
                (["lang", "title"], None),
                (None, None),
                ({"lang": "en", "title": "a\x00b"}, None),
                (None, "{not json"),
            )
            for post, raw in bad:
                with self.subTest(post=post, raw=raw):
                    done = self.run_post(post, out, raw=raw)
                    self.assertNotEqual(done.returncode, 0)
                    self.assertNotIn("Traceback", done.stderr)
                    self.assertIn("post.json", done.stderr)
                    self.assertEqual({p.name: p.read_bytes() for p in out.iterdir()}, before)

    def test_a_failed_rasteriser_leaves_the_directory_as_it_was(self):
        calls = []

        def fails_on_the_third(source: Path, out: Path) -> None:
            calls.append(source.name)
            if len(calls) == 3:
                raise subprocess.CalledProcessError(1, "magick")
            out.write_bytes(b"png")

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            out.mkdir()
            (out / "16x9-en.svg").write_text("old", encoding="utf-8")
            failing = mock.patch.object(build_social, "rasterise", fails_on_the_third)
            with failing, self.assertRaises(subprocess.CalledProcessError):
                build_social.write_post({"lang": "en", "title": "New"}, out)
            self.assertEqual({p.name: p.read_bytes() for p in out.iterdir()}, {"16x9-en.svg": b"old"})
            with mock.patch.object(build_social, "rasterise", lambda source, png: png.write_bytes(b"png")):
                written = build_social.write_post({"lang": "en", "title": "New"}, out)
            names = sorted(f"{f}-en.{ext}" for f in build_social.FORMATS for ext in ("svg", "png"))
            self.assertEqual(sorted(p.name for p in out.iterdir()), names)
            self.assertEqual(sorted(p.name for p in written), names)
            self.assertIn("New", (out / "16x9-en.svg").read_text(encoding="utf-8"))

    def test_a_failed_rasteriser_leaves_no_new_directory(self):
        def fails(source: Path, png: Path) -> None:
            raise subprocess.CalledProcessError(1, "magick")

        with tempfile.TemporaryDirectory() as tmp:
            for out in (Path(tmp) / "new", Path(tmp) / "a" / "b" / "c"):
                with self.subTest(out=out), mock.patch.object(build_social, "rasterise", fails):
                    with self.assertRaises(subprocess.CalledProcessError):
                        build_social.write_post({"lang": "en", "title": "New"}, out)
                    self.assertEqual(list(Path(tmp).iterdir()), [])
            # The same when the files are made and cannot be moved in.
            out = Path(tmp) / "a" / "b"
            with mock.patch.object(build_social, "publish", side_effect=OSError("no room")), self.assertRaises(OSError):
                build_social.write_post({"lang": "en", "title": "New"}, out, svg_only=True)
            self.assertEqual(list(Path(tmp).iterdir()), [])
            written = build_social.write_post({"lang": "en", "title": "New"}, out, svg_only=True)
            self.assertEqual(sorted(p.name for p in out.iterdir()), sorted(p.name for p in written))
            self.assertEqual([p.name for p in Path(tmp).rglob(".build_social-*")], [])

    def test_imagemagick_is_given_absolute_paths(self):
        # A relative --out that starts with "-" gave ImageMagick a file name it read as an option.
        seen = []

        def records(source: Path, png: Path) -> None:
            seen.extend((source, png))
            png.write_bytes(b"png")

        with tempfile.TemporaryDirectory() as tmp:
            before = os.getcwd()
            self.addCleanup(os.chdir, before)
            os.chdir(tmp)
            with mock.patch.object(build_social, "rasterise", records):
                written = build_social.write_post({"lang": "en", "title": "New"}, Path("-cards"))
            os.chdir(before)
            self.assertEqual(len(seen), 8)
            for path in seen:
                self.assertTrue(path.is_absolute(), path)
            names = sorted(f"{f}-en.{ext}" for f in build_social.FORMATS for ext in ("svg", "png"))
            self.assertEqual(
                sorted(str(p) for p in written), sorted(f"-cards/{name}" for name in names)
            )  # as the caller wrote it
            self.assertEqual(sorted(p.name for p in (Path(tmp) / "-cards").iterdir()), names)

    def test_a_post_goes_where_the_system_finds_the_directory(self):
        # "link/../cards" is cards beside what the link points to. With ".." taken off the text first, the
        # post went into cards under the working directory, over a post there, and the paths printed led nowhere.
        names = sorted(f"{fmt}-en.svg" for fmt in build_social.FORMATS)
        with tempfile.TemporaryDirectory() as tmp:
            before = os.getcwd()
            self.addCleanup(os.chdir, before)
            os.chdir(tmp)
            (Path("project") / "nested").mkdir(parents=True)
            os.symlink(Path("project") / "nested", "link")
            unrelated = self.old_post(Path("cards"), names)
            written = build_social.write_post({"lang": "en", "title": "New"}, Path("link/../cards"), svg_only=True)
            self.assertEqual(sorted(str(p) for p in written), [f"link/../cards/{name}" for name in names])
            for path in written:
                self.assertIn("New", path.read_text(encoding="utf-8"))  # the paths returned lead to the files
            self.assertEqual(sorted(p.name for p in (Path("project") / "cards").iterdir()), names)
            self.assertEqual({p.name: p.read_bytes() for p in Path("cards").iterdir()}, unrelated)
            self.assertEqual(sorted(p.name for p in Path("project").iterdir()), ["cards", "nested"])
            os.symlink("project/cards", "there")  # and a directory given by a link is that directory
            build_social.write_post({"lang": "en", "title": "Newer"}, Path("there"), svg_only=True)
            self.assertIn("Newer", (Path("project") / "cards" / "16x9-en.svg").read_text(encoding="utf-8"))
            self.assertTrue(Path("there").is_symlink())
            os.chdir(before)

    def old_post(self, out: Path, names: list[str]) -> dict[str, bytes]:
        out.mkdir()
        for name in names:
            (out / name).write_text(f"old {name}", encoding="utf-8")
        return {p.name: p.read_bytes() for p in out.iterdir()}

    def test_a_directory_in_the_way_is_refused_before_anything_moves(self):
        names = [f"{fmt}-en.svg" for fmt in build_social.FORMATS]
        for in_the_way in ("16x9-en.svg", "1x1-en.svg", "9x16-en.svg"):
            with self.subTest(directory=in_the_way), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "out"
                before = self.old_post(out, [name for name in names if name != in_the_way])
                (out / in_the_way).mkdir()
                (out / in_the_way / "kept.txt").write_text("kept", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, f"{in_the_way} in .*a directory"):
                    build_social.write_post({"lang": "en", "title": "New"}, out, svg_only=True)
                self.assertEqual({p.name: p.read_bytes() for p in out.iterdir() if p.is_file()}, before)
                self.assertEqual([p.name for p in (out / in_the_way).iterdir()], ["kept.txt"])
                self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["out"])
                done = self.run_post({"lang": "en", "title": "New"}, out)  # and the command says so, without a trace
                self.assertEqual(done.returncode, 1)
                self.assertNotIn("Traceback", done.stderr)
                self.assertIn(in_the_way, done.stderr)

    def test_a_move_that_fails_puts_back_what_was_replaced(self):
        names = [f"{fmt}-en.svg" for fmt in build_social.FORMATS]
        replace = os.replace
        # Each file there before takes two moves (the old one aside, the new one in); a file that is new takes one.
        for there_before, failing in ((names, 2), (names, 5), (names, 8), (names[:2], 4), (names[:2], 6), ([], 1), ([], 3)):
            calls = []

            def fails_once(source, destination, failing=failing, calls=calls):
                calls.append(destination)
                if len(calls) == failing:
                    raise OSError("the move failed")
                replace(source, destination)

            with self.subTest(there_before=len(there_before), failing=failing), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "out"
                before = self.old_post(out, there_before)
                with (
                    mock.patch.object(build_social.os, "replace", fails_once),
                    self.assertRaisesRegex(OSError, "the move failed"),
                ):
                    build_social.write_post({"lang": "en", "title": "New"}, out, svg_only=True)
                self.assertGreaterEqual(len(calls), failing)
                self.assertEqual({p.name: p.read_bytes() for p in out.iterdir()}, before)
                self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["out"])

    def test_a_rollback_that_fails_keeps_every_old_file(self):
        # #885: the first file that could not be put back stopped the rollback, and the staging directory,
        # with the old files still in it, was then deleted. Here the moves fail from a given call on (write
        # access lost midway), or only the given moves back fail: every old file is either in place or kept
        # in the directory the error names.
        names = [f"{fmt}-en.svg" for fmt in build_social.FORMATS]
        replace = os.replace
        # Each old file takes two moves (aside, then the new one in), and the moves back come after the
        # failure: with four old files, the 4th call moves the second new file in, the 5th puts the second old
        # file back and the 6th the first. Failing from the 4th call on is the issue's probe.
        cases = {
            "from the 4th": range(4, 99),
            "from the 6th": range(6, 99),
            "from the 8th": range(8, 99),
            "the 4th and the 5th": {4, 5},
            "the 4th and the 6th": {4, 6},
        }
        for case, failing in cases.items():
            calls = []

            def fails(source, destination, failing=failing, calls=calls):
                calls.append(destination)
                if len(calls) in failing:
                    raise OSError("write access lost")
                replace(source, destination)

            with self.subTest(failing=case), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "out"
                before = self.old_post(out, names)
                with (
                    mock.patch.object(build_social.os, "replace", fails),
                    self.assertRaisesRegex(OSError, "write access lost") as raised,
                ):
                    build_social.write_post({"lang": "en", "title": "New"}, out, svg_only=True)
                error = raised.exception
                kept = getattr(error, "kept", None)
                lost = [name for name in names if not (out / name).exists() or (out / name).read_bytes() != before[name]]
                self.assertTrue(lost, "the probe must leave some old file out of place")
                self.assertIsNotNone(kept, error)
                self.assertIn(str(kept), str(error))
                for name in lost:
                    self.assertIn(name, str(error))
                    self.assertEqual((kept / name).read_bytes(), before[name], name)

    def test_a_failed_rollback_keeps_the_old_files_hidden_beside_the_post(self):
        names = [f"{fmt}-en.svg" for fmt in build_social.FORMATS]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            before = self.old_post(out, names)
            replace = os.replace
            calls = []

            def fails_from_the_fourth(source, destination):
                calls.append(destination)
                if len(calls) >= 4:
                    raise OSError("write access lost")
                replace(source, destination)

            with (
                mock.patch.object(build_social.os, "replace", fails_from_the_fourth),
                self.assertRaises(build_social.NotPutBack) as raised,
            ):
                build_social.write_post({"lang": "en", "title": "New"}, out, svg_only=True)
            kept = raised.exception.kept
            self.assertEqual(kept.parent.parent, out.resolve())  # in the directory, hidden, beside the post
            self.assertTrue(kept.parent.name.startswith(".build_social-"))
            self.assertEqual(sorted(p.name for p in kept.parent.iterdir()), ["old"])  # only what is worth keeping
            for name in names:
                there = (kept / name) if (kept / name).exists() else (out / name)
                self.assertEqual(there.read_bytes(), before[name], name)
            # A later run is not hindered by what was kept.
            build_social.write_post({"lang": "en", "title": "Newer"}, out, svg_only=True)
            self.assertIn("Newer", (out / "16x9-en.svg").read_text(encoding="utf-8"))

    def test_two_runs_into_one_directory_are_not_mixed(self):
        names = [f"{fmt}-en.svg" for fmt in build_social.FORMATS]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            before = self.old_post(out, names)
            other_run = os.open(out, os.O_RDONLY)  # what publish holds while it moves its files in
            try:
                fcntl.flock(other_run, fcntl.LOCK_EX)
                with self.assertRaisesRegex(ValueError, "another run is writing"):
                    build_social.write_post({"lang": "en", "title": "New"}, out, svg_only=True)
                self.assertEqual({p.name: p.read_bytes() for p in out.iterdir()}, before)
            finally:
                os.close(other_run)
            build_social.write_post({"lang": "en", "title": "New"}, out, svg_only=True)
            self.assertIn("New", (out / "16x9-en.svg").read_text(encoding="utf-8"))
            self.assertEqual(sorted(p.name for p in out.iterdir()), sorted(names))  # no lock file, nothing left behind

    def two_runs(self, out: Path, hooks) -> tuple[BaseException | None, object]:
        """Run A in this thread and B in another, both into `out`, with `hooks(b, events)` patching what
        each does and when. A cannot move its files in. Returns what A raised and what B returned or raised."""
        events = {name: threading.Event() for name in ("b_waiting", "go_b", "b_locked", "a_removed")}
        b_thread_result: dict[str, object] = {}

        def run_b() -> None:
            try:
                b_thread_result["value"] = build_social.write_post({"lang": "en", "title": "Run B"}, out)
            except BaseException as error:  # handed to the test
                b_thread_result["value"] = error

        b = threading.Thread(target=run_b)
        replace = os.replace

        def a_cannot_move_in(source, destination):
            if threading.current_thread() is threading.main_thread():
                raise OSError("run A cannot move in")
            replace(source, destination)

        a_error = None
        with mock.patch.object(build_social.os, "replace", a_cannot_move_in), contextlib.ExitStack() as stack:
            for patch in hooks(b, events):
                stack.enter_context(patch)
            b.start()
            try:
                self.assertTrue(events["b_waiting"].wait(10))
                try:
                    build_social.write_post({"lang": "en", "title": "Run A"}, out, svg_only=True)
                except (OSError, ValueError) as error:
                    a_error = error
            finally:
                for event in events.values():  # A is done: nothing is to wait for it any more
                    event.set()
                b.join(10)
        self.assertFalse(b.is_alive())
        return a_error, b_thread_result["value"]

    def assert_b_published_or_was_refused(self, out: Path, a_error, b_result) -> None:
        self.assertIsNotNone(a_error)  # A never publishes
        if isinstance(b_result, BaseException):
            self.assertIsInstance(b_result, build_social.Busy, repr(b_result))
            self.assertIn("another run", str(b_result))
            # Refused, and so nothing of either run is left; a run after both publishes.
            self.assertFalse(out.exists() and any(out.iterdir()))
            with mock.patch.object(build_social, "rasterise", lambda source, png: png.write_bytes(b"png")):
                build_social.write_post({"lang": "en", "title": "Run C"}, out)
            self.assertIn("Run C", (out / "16x9-en.svg").read_text(encoding="utf-8"))
        else:
            self.assertIn("Run B", (out / "16x9-en.svg").read_text(encoding="utf-8"))
            self.assertEqual(sorted(p.name for p in out.iterdir()), sorted(p.name for p in b_result))
        self.assertEqual([p.name for p in out.parent.rglob(".build_social-*")], [])

    def test_a_failing_run_removes_no_directory_another_run_holds(self):
        # #885: B plans while out is absent; A creates out, cannot move its files in, and removes out again,
        # releasing its lock before that rmdir; B takes the lock in between and then found no out to move into.
        flock, rmdir = fcntl.flock, os.rmdir

        def hooks(b, events):
            def b_renders(source: Path, png: Path) -> None:  # B has planned, out was absent
                if threading.current_thread() is b:
                    events["b_waiting"].set()
                    events["go_b"].wait(10)
                png.write_bytes(b"png")

            def b_locks(fd, operation):
                if threading.current_thread() is not b or not events["go_b"].is_set():  # a lock taken before B waits
                    return flock(fd, operation)
                try:
                    return flock(fd, operation)
                finally:  # B tried: A may remove its directory now, then B goes on
                    events["b_locked"].set()
                    events["a_removed"].wait(10)

            def a_removes(path, *args, **kwargs):
                if threading.current_thread() is threading.main_thread() and os.fspath(path) == os.fspath(out):
                    events["go_b"].set()
                    events["b_locked"].wait(10)
                    try:
                        return rmdir(path, *args, **kwargs)
                    finally:
                        events["a_removed"].set()
                return rmdir(path, *args, **kwargs)

            return (
                mock.patch.object(build_social, "rasterise", b_renders),
                mock.patch.object(build_social.fcntl, "flock", b_locks),
                mock.patch.object(build_social.os, "rmdir", a_removes),
            )

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp).resolve() / "out"
            a_error, b_result = self.two_runs(out, hooks)
            self.assert_b_published_or_was_refused(out, a_error, b_result)

    def test_a_failing_run_holds_the_directory_it_made_until_it_has_removed_it(self):
        # #885: A creates out, cannot move its files in, and removes out again. A run B that starts just before
        # that rmdir finds out there and locks it: it has to be refused, since A still holds out, rather than
        # take the lock and lose out to A's rmdir (reviewer's mutation: closing A's locks before the rmdir).
        replace, rmdir = os.replace, os.rmdir
        b_result: dict[str, object] = {}
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp).resolve() / "out"

            def run_b() -> None:
                try:
                    b_result["value"] = build_social.write_post({"lang": "en", "title": "Run B"}, out, svg_only=True)
                except BaseException as error:  # handed to the test
                    b_result["value"] = error

            def a_cannot_move(source, destination, *args, **kwargs):
                if threading.current_thread() is threading.main_thread():
                    raise OSError(errno.EXDEV, "cannot move", os.fspath(source))
                return replace(source, destination, *args, **kwargs)

            def b_runs_before_a_removes(path, *args, **kwargs):
                if threading.current_thread() is threading.main_thread() and os.fspath(path) == os.fspath(out):
                    b = threading.Thread(target=run_b)
                    b.start()
                    b.join(10)
                return rmdir(path, *args, **kwargs)

            with (
                mock.patch.object(build_social.os, "replace", a_cannot_move),
                mock.patch.object(build_social.os, "rmdir", b_runs_before_a_removes),
                self.assertRaises(OSError),
            ):
                build_social.write_post({"lang": "en", "title": "Run A"}, out, svg_only=True)
            self.assertIsInstance(b_result.get("value"), build_social.Busy)
            self.assertIn("another run is writing into", str(b_result["value"]))
            self.assertFalse(out.exists())  # A removed what it made, and B wrote nothing

    def test_a_run_that_finds_its_directory_removed_is_refused(self):
        # B plans once A has made out and opens it; A then fails and removes out before B's lock is taken. B's
        # lock is then on a directory that has no name any more: B is refused, not left writing into nothing.
        flock, replace = fcntl.flock, os.replace
        events = {name: threading.Event() for name in ("b_waiting", "go_b")}
        b_result: dict[str, object] = {}
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp).resolve() / "out"

            def run_b() -> None:
                try:
                    b_result["value"] = build_social.write_post({"lang": "en", "title": "Run B"}, out, svg_only=True)
                except BaseException as error:  # handed to the test
                    b_result["value"] = error

            b = threading.Thread(target=run_b)

            def b_locks_late(fd, operation):
                if threading.current_thread() is b:
                    events["b_waiting"].set()
                    events["go_b"].wait(10)
                return flock(fd, operation)

            def a_starts_b_then_fails(source, destination):
                if threading.current_thread() is not threading.main_thread():
                    return replace(source, destination)
                if not b.is_alive() and "value" not in b_result:  # out exists now: B plans with it there
                    b.start()
                    self.assertTrue(events["b_waiting"].wait(10))
                raise OSError("run A cannot move in")

            a_error = None
            with (
                mock.patch.object(build_social.os, "replace", a_starts_b_then_fails),
                mock.patch.object(build_social.fcntl, "flock", b_locks_late),
            ):
                try:
                    build_social.write_post({"lang": "en", "title": "Run A"}, out, svg_only=True)
                except (OSError, ValueError) as error:
                    a_error = error
                finally:
                    events["go_b"].set()
                    b.join(10)
            self.assertFalse(b.is_alive())
            self.assertIn("value", b_result)  # B ran
            self.assert_b_published_or_was_refused(out, a_error, b_result["value"])

    def test_a_token_that_is_not_written_as_hex_is_refused(self):
        self.assertEqual(build_social.colour("color.primitive.navy.875"), build_social.CANVAS)
        for value in ("rgba(15, 28, 42, 1)", "rgba(15,\x0b28, 42, 1)", "#0F1C2A\n", '#0F1C2A" onload="x', "navy", 5, None):
            refused = self.assertRaisesRegex(ValueError, "color.primitive.navy.875: .*#RRGGBB")
            with self.subTest(value=value), mock.patch.object(build_social, "resolve", return_value=value), refused:
                build_social.colour("color.primitive.navy.875")

    def test_writing_touches_only_the_social_directory(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(build_social, "OUT", Path(tmp) / "social"):
            written = build_social.write_all(svg_only=True)
            self.assertTrue(all(Path(tmp) / "social" in p.parents for p in written))


@requires_pillow
class PreviewPixelsTest(unittest.TestCase):
    def test_preview_pixels_keep_the_whole_name_and_copy_in_a_square(self):
        from PIL import Image

        paths = [build_social.OUT / "github/social-preview.png", *(ROOT / path for path in build_social.SITE_PREVIEWS)]
        for path in paths:
            with self.subTest(image=path.name), Image.open(path) as card:
                # Type and mint strokes are lighter than every stop of the background gradient.
                ink = card.getchannel("G").point(lambda value: 255 if value >= 125 else 0)
                left, top, right, bottom = ink.getbbox()
                square_left = (card.width - card.height) // 2
                self.assertGreater(left, square_left)
                self.assertLess(right, square_left + card.height)
                # The lockup is the first band of ink, separated from the copy by a blank row.
                rows = ink.getprojection()[1]
                lockup = ink.crop((left, top, right, rows.index(0, top, bottom))).getbbox()
                width = lockup[2] - lockup[0]
                self.assertGreaterEqual(width * 300 / card.width, 89, "minimum lockup at 300 px wide")
                self.assertGreaterEqual(width * 158 / card.height, 89, "minimum lockup in the 158 px square")


if __name__ == "__main__":
    unittest.main()
