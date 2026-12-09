"""The brand pictures and the sources they were rendered from (#870): docs/brand/assets/rendered.json."""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "brand"))

import build_icons  # noqa: E402
import build_logo  # noqa: E402
import build_social  # noqa: E402
import render_record  # noqa: E402

ASSETS = ROOT / "docs" / "brand" / "assets"
ICONS_COMMAND = "python3 -I scripts/brand/build_icons.py"
SHEET = "docs/brand/assets/review/small-size-review.png"
RECORD = "docs/brand/assets/rendered.json"


class TreeTest(unittest.TestCase):
    def test_every_committed_picture_has_the_hashes_it_was_rendered_from(self):
        problems = render_record.stale(render_record.expected())
        self.assertEqual(problems, [], "\n".join(problems))

    def test_every_png_the_generators_write_is_recorded(self):
        expected = {render_record.relative(path) for path in render_record.expected()}
        made_here = [*(ASSETS / "icons" / "hicolor").rglob("*.png"), *(ASSETS / "social").rglob("*.png")]
        made_here += [ASSETS / "review" / name for name in ("small-size-review.png", "logo-studies.png", "lockups.png")]
        self.assertEqual(len(made_here), 8 + 14 + 3)
        for path in made_here:
            self.assertIn(render_record.relative(path), expected)
        self.assertEqual(set(render_record.load()), expected)

    def test_each_icon_is_recorded_from_the_svg_it_is_rendered_from(self):
        record = render_record.load()
        for size in build_icons.SIZES:
            with self.subTest(size=size):
                sources = record[f"docs/brand/assets/icons/hicolor/{size}x{size}/apps/nulavio.png"]["sources"]
                svg = build_icons.source_for(size)[0]
                self.assertEqual(sources, {render_record.relative(svg): render_record.sha256(svg)})


class StaleTest(unittest.TestCase):
    """On a copy of the icon sources and pictures in a temporary tree, as if it were the checkout."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        assets = self.root / "docs" / "brand" / "assets"
        for patch in (
            mock.patch.object(render_record, "ROOT", self.root),
            mock.patch.object(render_record, "RECORD", assets / "rendered.json"),
            mock.patch.object(build_logo, "ASSETS", assets),
            mock.patch.object(build_icons, "ROOT", self.root),
            mock.patch.object(build_icons, "ASSETS", assets),
            mock.patch.object(build_icons, "ICONS", assets / "icons"),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        build_logo.studies()
        build_logo.logo_family()
        build_logo.icon_masters()
        for path in build_icons.renders():
            committed = ROOT / path.relative_to(self.root)
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(committed, path)
        self.expected = {path: (sources, ICONS_COMMAND) for path, sources in build_icons.renders().items()}
        render_record.write({path: sources for path, (sources, _command) in self.expected.items()})

    def icon(self, size: int) -> str:
        return f"docs/brand/assets/icons/hicolor/{size}x{size}/apps/nulavio.png"

    def test_a_fresh_record_is_current(self):
        self.assertEqual(render_record.stale(self.expected), [])

    def test_the_icon_svg_redrawn_without_its_pngs_fails(self):
        # #870: ICON_SCALE changed and build_logo.py run again, build_icons.py not.
        with mock.patch.object(build_logo, "ICON_SCALE", build_logo.ICON_SCALE + 0.1):
            build_logo.icon_masters()
        scalable = "docs/brand/assets/icons/hicolor/scalable/apps/nulavio.svg"
        self.assertEqual(
            render_record.stale(self.expected),
            [
                f"{self.icon(size)}: {scalable} changed since it was rendered; run {ICONS_COMMAND}"
                for size in sorted(build_icons.SIZES[2:], key=str)
            ],
        )

    def test_rendering_again_makes_the_record_current(self):
        with mock.patch.object(build_logo, "ICON_SCALE", build_logo.ICON_SCALE + 0.1):
            build_logo.icon_masters()
        with (
            mock.patch.object(
                build_icons, "rasterise", lambda svg, native, size, out: out.write_bytes(b"new " + svg.read_bytes())
            ),
            mock.patch.object(build_icons.shutil, "which", lambda name: None),  # no review sheets on this host
            contextlib.redirect_stdout(io.StringIO()) as said,
        ):
            self.assertEqual(build_icons.main(), 0)
        self.assertIn("docs/brand/assets/rendered.json", said.getvalue())
        record = render_record.load()
        scalable = self.root / "docs/brand/assets/icons/hicolor/scalable/apps/nulavio.svg"
        self.assertEqual(record[self.icon(512)]["sources"], {render_record.relative(scalable): render_record.sha256(scalable)})
        self.assertEqual(record[self.icon(512)]["sha256"], render_record.sha256(self.root / self.icon(512)))
        # The sheets were not made again here; the one of the small sizes now shows pictures that changed.
        self.assertEqual(
            render_record.stale(self.expected),
            [
                f"docs/brand/assets/review/small-size-review.png: docs/brand/assets/icons/hicolor/{size}x{size}/apps/nulavio.png "
                f"changed since it was rendered; run {ICONS_COMMAND}"
                for size in (16, 24, 32, 48)
            ],
        )

    def test_a_picture_changed_by_hand_fails(self):
        (self.root / self.icon(48)).write_bytes(b"edited")
        self.assertEqual(
            render_record.stale(self.expected),
            [
                f"{self.icon(48)}: not the picture that was recorded (changed by hand?); run {ICONS_COMMAND}",
                # The sheet drawn from it is not that of the picture there now either.
                f"{SHEET}: {self.icon(48)} changed since it was rendered; run {ICONS_COMMAND}",
            ],
        )

    def test_a_picture_made_from_other_sources_than_recorded_fails(self):
        expected = dict(self.expected)
        picture = self.root / self.icon(16)
        expected[picture] = ([self.root / "docs/brand/assets/icons/hicolor/scalable/apps/nulavio.svg"], ICONS_COMMAND)
        self.assertEqual(
            render_record.stale(expected),
            [f"{self.icon(16)}: recorded from other sources than it is made from now; run {ICONS_COMMAND}"],
        )

    def test_a_picture_not_recorded_and_an_entry_nothing_makes_fail(self):
        extra = self.root / "docs/brand/assets/review/new.png"
        extra.write_bytes(b"png")
        expected = dict(self.expected)
        expected[extra] = ([], ICONS_COMMAND)
        del expected[self.root / self.icon(64)]
        self.assertEqual(
            render_record.stale(expected),
            [
                f"{self.icon(64)}: recorded, but no generator makes it any more; remove its entry from {RECORD}",
                f"docs/brand/assets/review/new.png: not recorded; run {ICONS_COMMAND}",
            ],
        )

    def test_a_missing_picture_or_source_fails(self):
        (self.root / self.icon(32)).unlink()
        master = "docs/brand/assets/icons/masters/nulavio-24.svg"
        (self.root / master).unlink()
        self.assertEqual(
            render_record.stale(self.expected),
            [
                f"{self.icon(24)}: {master} changed since it was rendered; run {ICONS_COMMAND}",
                f"{self.icon(32)}: missing; run {ICONS_COMMAND}",
                f"{SHEET}: {self.icon(32)} changed since it was rendered; run {ICONS_COMMAND}",
            ],
        )

    def test_writing_keeps_the_other_entries_and_the_same_files_give_the_same_bytes(self):
        record = render_record.RECORD
        first = record.read_bytes()
        render_record.write({self.root / self.icon(16): self.expected[self.root / self.icon(16)][0]})
        self.assertEqual(record.read_bytes(), first)
        self.assertEqual(len(json.loads(first)), len(self.expected))
        self.assertEqual(sorted(p.name for p in record.parent.iterdir() if p.name.startswith(".")), [])

    def test_the_record_is_read_and_written_under_its_directorys_lock(self):
        """Two generators run at once each keep the other's entries: the second waits for the first."""
        record = render_record.RECORD
        load = render_record.load
        seen = []

        def load_while_held(path):
            other = os.open(record.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(other)
            seen.append(path)
            return load(path)

        with mock.patch.object(render_record, "load", load_while_held):
            render_record.write({self.root / self.icon(16): self.expected[self.root / self.icon(16)][0]})
        self.assertEqual(seen, [record])
        other = os.open(record.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)  # released once written
        finally:
            os.close(other)


class SocialRecordTest(unittest.TestCase):
    def test_a_full_run_records_what_it_made_and_svg_only_records_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "docs" / "brand" / "assets" / "social"
            for rel in build_social.SITE_PREVIEWS:
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_bytes(b"site preview " + rel.encode())
            record = root / "docs" / "brand" / "assets" / "rendered.json"

            def draws(source: Path, png: Path) -> None:
                png.write_bytes(b"drawn from " + source.read_bytes()[:40])

            def sheet(out_dir: Path, png: Path) -> None:
                png.write_bytes(b"sheet " + png.name.encode())

            with contextlib.ExitStack() as stack:
                for target, name, value in (
                    (render_record, "ROOT", root),
                    (render_record, "RECORD", record),
                    (build_social, "ROOT", root),
                    (build_social, "OUT", out),
                ):
                    stack.enter_context(mock.patch.object(target, name, value))
                for name, fake in (
                    ("card_rasteriser", lambda: None),
                    ("require_font", lambda: None),
                    ("rasterise", draws),
                    ("write_card", draws),
                    ("crop_check", sheet),
                    ("link_previews", sheet),
                ):
                    stack.enter_context(mock.patch.object(build_social, name, fake))
                build_social.write_all(svg_only=True)
                self.assertFalse(record.exists())
                written = build_social.write_all()
                self.assertIn(record, written)
                expected = {path: (sources, "build_social") for path, sources in build_social.renders().items()}
                self.assertEqual(render_record.stale(expected), [])
                self.assertEqual(len(render_record.load()), 14)
                # The SVG files written again with other text, the PNGs not: every picture of a changed SVG fails.
                avatar = out / "profile" / "avatar.svg"
                avatar.write_text(avatar.read_text(encoding="utf-8") + "<!-- changed -->", encoding="utf-8")
                self.assertEqual(
                    render_record.stale(expected),
                    [
                        "docs/brand/assets/social/profile/avatar.png: docs/brand/assets/social/profile/avatar.svg "
                        "changed since it was rendered; run build_social"
                    ],
                )


if __name__ == "__main__":
    unittest.main()
