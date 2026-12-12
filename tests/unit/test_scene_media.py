"""Build the engineering pages with matching and mixed sets of scene media."""

import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "site"))

import build_site  # noqa: E402


class SceneMediaTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        shutil.copytree(ROOT / "site", root / "site")
        for directory in ("browser", "docs", "launcher", "packaging", "tests"):
            (root / directory).symlink_to(ROOT / directory)
        self.enterContext(patch.object(build_site, "ROOT", root))
        self.out = root / "out"
        self.clips = root / "site/assets/clips"
        self.manifest = self.clips / "manifest.json"

    def test_same_build_is_printed_in_both_languages_only_for_matching_recordings(self):
        build_site.build(self.out)
        for page, phrase in (("engenharia", "gravadas do mesmo build"), ("en/engineering", "recorded from the same build")):
            self.assertIn(phrase, (self.out / page / "index.html").read_text(encoding="utf-8"))
        record = json.loads(self.manifest.read_bytes())
        for key in ("protected-unlocks-pt-BR", "protected-unlocks-en-US"):
            with self.subTest(key=key):
                capture = record["recordings"][key]["capture"]
                original = capture["buildid"]
                capture["buildid"] = "20000101000000" if original != "20000101000000" else "20000102000000"
                self.manifest.write_text(json.dumps(record), encoding="utf-8")
                with self.assertRaisesRegex(build_site.BuildError, key):
                    build_site.build(self.out)
                capture["buildid"] = original

    def test_replacing_a_webm_refuses_the_old_stills_even_with_an_updated_clip_manifest(self):
        key = "profile-opens-pt-BR"
        name = f"{key}.webm"
        replacement = (self.clips / "protected-unlocks-pt-BR.webm").read_bytes()
        sha256 = hashlib.sha256(replacement).hexdigest()
        record = json.loads(self.manifest.read_bytes())
        webm = next(f for f in record["recordings"][key]["files"] if f["file"] == name)
        self.assertNotEqual(webm["sha256"], sha256)
        (self.clips / name).write_bytes(replacement)
        with self.assertRaisesRegex(build_site.BuildError, name):
            build_site.build(self.out)
        webm.update(sha256=sha256, bytes=len(replacement))
        self.manifest.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaisesRegex(build_site.BuildError, key + "-still"):
            build_site.build(self.out)

    def test_refreshing_the_captures_requires_the_recordings_to_follow(self):
        shots = self.clips.parent / "shots/manifest.json"
        record = json.loads(shots.read_bytes())
        new_build = "20000101000000" if record["buildid"] != "20000101000000" else "20000102000000"
        record["buildid"] = new_build
        shots.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaisesRegex(build_site.BuildError, "captures' manifest"):
            build_site.build(self.out)
        for entry in record["files"]:
            entry["buildid"] = new_build
        shots.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaisesRegex(build_site.BuildError, new_build):
            build_site.build(self.out)
        clips = json.loads(self.manifest.read_bytes())
        for clip in clips["recordings"].values():
            clip["capture"]["buildid"] = new_build
        self.manifest.write_text(json.dumps(clips), encoding="utf-8")
        build_site.build(self.out)
        for page in ("engenharia", "en/engineering"):
            self.assertIn(f"build {new_build}", (self.out / page / "index.html").read_text(encoding="utf-8"))

    def test_a_screenshot_replaced_before_its_manifest_is_refused(self):
        shots = self.clips.parent / "shots"
        name = "band-personal-crop-pt-BR-dark.webp"
        (shots / name).write_bytes((shots / "band-personal-crop-en-US-dark.webp").read_bytes())
        with self.assertRaisesRegex(build_site.BuildError, name):
            build_site.build(self.out)

    def test_pages_describe_the_staged_apt_source_and_headers_during_a_refresh(self):
        apt = build_site.ROOT / build_site.SOURCES_FILE
        headers = build_site.ROOT / "site/_headers"
        marker = "X-Nulavio-Test: after-copy"
        load_manifest = build_site.load_manifest

        def refresh(site):
            apt.write_bytes(apt.read_bytes() + b"\n")
            with headers.open("a", encoding="utf-8") as stream:
                stream.write(f"\n/*\n  {marker}\n")
            return load_manifest(site)

        with patch.object(build_site, "load_manifest", refresh):
            build_site.build(self.out)
        digest = hashlib.sha256((self.out / "apt/nulavio.sources").read_bytes()).hexdigest()
        for page in build_site.DOWNLOAD_PAGES:
            with self.subTest(page=page):
                self.assertIn(digest, (self.out / page).read_text(encoding="utf-8"))
        self.assertNotIn(marker, (self.out / "_headers").read_text(encoding="utf-8"))
        for page in build_site.ENGINEERING_PAGES:
            with self.subTest(page=page):
                self.assertNotIn(marker, (self.out / page).read_text(encoding="utf-8"))

    def test_each_still_variant_needs_its_own_recordings_digest(self):
        key = "link-routed-en-US"
        manifest = self.clips / "stills.json"
        original = manifest.read_bytes()
        other = hashlib.sha256((self.clips / "link-routed-pt-BR.webm").read_bytes()).hexdigest()
        for suffix in ("still", "still-narrow", "detail"):
            name = f"{key}-{suffix}.webp"
            for digest in (None, other):
                with self.subTest(name=name, digest=digest):
                    record = json.loads(original)
                    entry = record["stills"][name]
                    if digest is None:
                        entry.pop("source_webm_sha256", None)
                    else:
                        entry["source_webm_sha256"] = digest
                    manifest.write_text(json.dumps(record), encoding="utf-8")
                    with self.assertRaisesRegex(build_site.BuildError, name):
                        build_site.build(self.out)

    def test_a_refresh_after_validation_cannot_change_the_webm_in_the_output(self):
        name = "profile-opens-pt-BR.webm"
        original = (self.clips / name).read_bytes()
        load_clips = build_site.load_clips

        def refresh(*args):
            verified = load_clips(*args)
            (self.clips / name).write_bytes((self.clips / "profile-opens-en-US.webm").read_bytes())
            return verified

        with patch.object(build_site, "load_clips", refresh):
            build_site.build(self.out)
        served = (self.out / "assets/clips" / name).read_bytes()
        self.assertEqual(hashlib.sha256(served).digest(), hashlib.sha256(original).digest())
