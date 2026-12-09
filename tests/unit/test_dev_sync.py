"""scripts/build/dev_sync.py on a small fake package: what it replaces, what it says, and what --reset gives back."""

from __future__ import annotations

import contextlib
import io
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "build"))

import dev_sync  # noqa: E402
import make_branding  # noqa: E402
import shell_provenance  # noqa: E402

BRANDING = "chrome/browser/content/branding/"
JAR_MN = ROOT / "browser" / "branding" / "nulavio" / "content" / "jar.mn"
# The chrome manifest of a package built before jar.mn had its overrides (#870): the branding's own
# registration, and lines of the engine's that are not the branding's.
BUILT_MANIFEST = (
    b"content branding browser/content/branding/ contentaccessible=yes\n"
    b"content browser browser/content/browser/ contentaccessible=yes\n"
    b"override chrome://browser/skin/canvas.svg chrome://global/skin/icons/canvas.svg\n"
)
# What the fake package holds before any sync: the build's own files.
BUILT = {
    dev_sync.MANIFEST: BUILT_MANIFEST,
    BRANDING + "aboutDialog.css": b"the build's css",
    BRANDING + "illustration-shield-ok.svg": b"the build's shield",
    BRANDING + "about-wordmark.svg": b"the build's name",
    BRANDING + "about-logo.png": b"the build's logo",
    BRANDING + "icon16.png": b"the build's icon entry",
    BRANDING + "theme/horizon.css": b"the build's theme",
    "defaults/preferences/firefox-branding.js": b"the build's prefs",
    "chrome/browser/content/browser/browser.xhtml": b"the engine's own file",
}


def fake_build(pixels: bytes):
    """make_branding.build without a rasteriser: the committed text files, and `pixels` for every file
    that ImageMagick would render."""

    def build(target: Path) -> None:
        shutil.copytree(make_branding.TEMPLATES, target)
        content = target / "content"
        for name in ("about-wordmark.svg", "firefox-wordmark.svg", "about-logo.svg", "document_pdf.svg"):
            (content / name).write_text(f"<svg><!-- {name} --></svg>", encoding="utf-8")
        for name in ("about.png", "about-logo.png", "about-logo@2x.png", "about-logo-private.png", "about-logo-private@2x.png"):
            (content / name).write_bytes(pixels)
        for name in (*dev_sync.ICON_NAMES, "document.ico"):
            (target / name).write_bytes(pixels + name.encode())

    return build


class DevSyncTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.install = Path(tmp.name) / "nulavio"
        self.omni = self.install / "browser" / "omni.ja"
        self.icons = self.install / "browser" / "chrome" / "icons" / "default"
        self.icons.mkdir(parents=True)
        with zipfile.ZipFile(self.omni, "w") as package:
            for name, data in BUILT.items():
                package.writestr(name, data)
        for name in dev_sync.ICON_NAMES:
            (self.icons / name).write_bytes(b"the build's " + name.encode())
        self.built_omni = self.omni.read_bytes()

    def sync(self, *flags: str, magick: bool, pixels: bytes = b"rendered") -> str:
        """Run the command on the fake package. Nothing of the host is used: whether `magick` is there
        is given, the rasteriser is the fake one, and the distribution and tools are not generated."""
        said = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(sys, "argv", ["dev_sync.py", "--install", str(self.install), *flags]))
            stack.enter_context(mock.patch.object(dev_sync, "have_magick", lambda: magick))
            stack.enter_context(mock.patch.object(make_branding, "build", fake_build(pixels)))
            refresh = stack.enter_context(mock.patch.object(dev_sync, "refresh"))
            stack.enter_context(contextlib.redirect_stdout(said))
            self.assertEqual(dev_sync.main(), 0)
        self.assertEqual(refresh.call_count, 0 if "--reset" in flags else 1)
        return said.getvalue()

    def entries(self) -> dict[str, bytes]:
        with zipfile.ZipFile(self.omni) as package:
            return {name: package.read(name) for name in package.namelist()}

    def icon_files(self) -> dict[str, bytes]:
        return {path.name: path.read_bytes() for path in sorted(self.icons.iterdir())}

    def built_icons(self) -> dict[str, bytes]:
        return {name: b"the build's " + name.encode() for name in dev_sync.ICON_NAMES}

    def test_without_imagemagick_the_text_files_are_synced_and_the_rest_is_the_builds(self):
        said = self.sync(magick=False)
        self.assertIn("branding: text only", said)
        self.assertIn("no `magick` on this host", said)
        now = self.entries()
        source = ROOT / "browser" / "branding" / "nulavio" / "content"
        for name in ("aboutDialog.css", "illustration-shield-ok.svg", "illustration-shield-alert.svg"):
            self.assertEqual(now[BRANDING + name], (source / name).read_bytes(), name)
        self.assertEqual(now[BRANDING + "about-wordmark.svg"], make_branding.context_fill_wordmark().encode())
        self.assertEqual(now[BRANDING + "firefox-wordmark.svg"], make_branding.context_fill_wordmark().encode())
        self.assertEqual(now[BRANDING + "document_pdf.svg"], make_branding.document_pdf_svg().encode())
        for name in ("about-logo.png", "icon16.png"):  # rendered files: the build's own, and none added
            self.assertEqual(now[BRANDING + name], BUILT[BRANDING + name], name)
        self.assertEqual([n for n in now if n.endswith((".png", ".ico"))], [BRANDING + "about-logo.png", BRANDING + "icon16.png"])
        self.assertEqual(now["chrome/browser/content/browser/browser.xhtml"], b"the engine's own file")
        self.assertEqual(self.icon_files(), self.built_icons())  # untouched: no copy was needed

    def test_the_shell_is_replaced_whole_and_stamped_with_the_checkouts_commit(self):
        # #895: a site capture reads which Shell the package carries from this stamp.
        stale = shell_provenance.PREFIX + "a-file-the-tree-no-longer-has.js"
        with zipfile.ZipFile(self.omni, "a") as package:
            package.writestr(stale, b"the build's")
        source = {"commit": "d" * 40, "worktree_clean": False}
        with mock.patch.object(shell_provenance, "source", lambda root: dict(source)):
            said = self.sync("--no-branding", magick=False)
        self.assertIn("shell: stamped dddddddddddd, tree with changes", said)
        self.assertNotIn(stale, self.entries())
        stamp = shell_provenance.packaged(self.omni)
        self.assertEqual({k: stamp[k] for k in source}, source)
        self.assertEqual(stamp["sha256"], shell_provenance.assembled())

    def test_a_copy_that_is_not_a_git_checkout_is_synced_without_a_stamp(self):
        with mock.patch.object(shell_provenance, "source", lambda root: None):
            said = self.sync("--no-branding", magick=False)
        self.assertIn("shell: not stamped", said)
        self.assertNotIn(shell_provenance.STAMP, self.entries())
        self.assertTrue(any(name.startswith(shell_provenance.PREFIX) for name in self.entries()))
        with self.assertRaisesRegex(SystemExit, "no Shell provenance"):
            shell_provenance.packaged(self.omni)

    def test_every_branding_file_is_text_or_rendered(self):
        # The text-only path leaves out exactly the files a rasteriser makes. A new entry of jar.mn that is
        # neither committed nor generated as text here would be dropped without a word.
        packed = dev_sync.jar_entries(ROOT / "browser" / "branding" / "nulavio" / "content")
        left_out = sorted(set(packed) - set(dev_sync.text_branding()))
        self.assertTrue(left_out)
        self.assertEqual([name for name in left_out if not name.endswith((".png", ".ico"))], [])
        self.assertEqual([name for name in dev_sync.text_branding() if name.endswith((".png", ".ico"))], [])

    def test_no_branding_leaves_the_builds_branding_on_any_host(self):
        for magick in (True, False):
            with self.subTest(magick=magick):
                said = self.sync("--no-branding", magick=magick)
                self.assertIn("branding: left alone", said)
                now = self.entries()
                for name in ("aboutDialog.css", "illustration-shield-ok.svg", "about-wordmark.svg", "about-logo.png"):
                    self.assertEqual(now[BRANDING + name], BUILT[BRANDING + name], name)
                self.assertNotIn(BRANDING + "firefox-wordmark.svg", now)
                # The Shell, the window theme, the prefs and the modules are synced as before.
                self.assertNotEqual(now[BRANDING + "theme/horizon.css"], BUILT[BRANDING + "theme/horizon.css"])
                self.assertNotEqual(now["defaults/preferences/firefox-branding.js"], b"the build's prefs")
                self.assertTrue(any(name.startswith("modules/nulavio/") for name in now))
                self.assertEqual(self.icon_files(), self.built_icons())

    def test_the_rendered_branding_replaces_the_window_icons_and_reset_gives_them_back(self):
        said = self.sync(magick=True)
        self.assertIn("branding: rendered with ImageMagick", said)
        self.assertIn("5 window icons replaced", said)
        now = self.entries()
        self.assertEqual(now[BRANDING + "about-logo.png"], b"rendered")
        self.assertEqual(now[BRANDING + "icon16.png"], b"rendereddefault16.png")
        self.assertEqual(now[BRANDING + "document.ico"], b"rendereddocument.ico")
        files = self.icon_files()
        for name in dev_sync.ICON_NAMES:
            self.assertEqual(files[name], b"rendered" + name.encode())
            self.assertEqual(files[name + ".orig"], b"the build's " + name.encode())
        # A second sync replaces the icons again and leaves the copies of the build's own as they are.
        self.sync(magick=True, pixels=b"again")
        files = self.icon_files()
        for name in dev_sync.ICON_NAMES:
            self.assertEqual(files[name], b"again" + name.encode())
            self.assertEqual(files[name + ".orig"], b"the build's " + name.encode())
        self.assertEqual(self.omni.with_name("omni.ja.orig").read_bytes(), self.built_omni)

        said = self.sync("--reset", magick=True)
        self.assertIn("omni.ja, default16.png, default32.png, default48.png, default64.png, default128.png restored", said)
        self.assertEqual(self.omni.read_bytes(), self.built_omni)
        self.assertEqual(
            {name: data for name, data in self.icon_files().items() if not name.endswith(".orig")}, self.built_icons()
        )
        self.assertEqual([p.name for p in self.install.rglob("*.tmp")], [])  # every write went through a rename

    def test_a_run_that_says_the_icons_are_the_builds_puts_them_back(self):
        # The archive is always rewritten from omni.ja.orig; the icons are files, and an earlier rendered
        # sync would otherwise outlast a run that reports the build's own branding.
        for flags, magick, expected in ((("--no-branding",), True, "left alone"), ((), False, "text only")):
            with self.subTest(flags=flags, magick=magick):
                self.sync(magick=True)
                self.assertNotEqual(self.icon_files()["default16.png"], b"the build's default16.png")
                self.assertIn(expected, self.sync(*flags, magick=magick))
                files = self.icon_files()
                self.assertEqual({name: files[name] for name in dev_sync.ICON_NAMES}, self.built_icons())

    def test_reset_on_a_package_that_was_never_synced_changes_nothing(self):
        said = self.sync("--reset", magick=True)
        self.assertIn("nothing to restore", said)
        self.assertEqual(self.omni.read_bytes(), self.built_omni)
        self.assertEqual(self.icon_files(), self.built_icons())

    def test_an_icon_the_package_does_not_have_is_not_created(self):
        (self.icons / "default128.png").unlink()
        said = self.sync(magick=True)
        self.assertIn("4 window icons replaced", said)
        self.assertFalse((self.icons / "default128.png").exists())  # nothing --reset could not take back

    def manifest(self) -> list[str]:
        return self.entries()[dev_sync.MANIFEST].decode("utf-8").splitlines()

    def jar_mn_lines(self) -> list[str]:
        """jar.mn's manifest lines as the build writes them, read here independently of dev_sync."""
        out = []
        for line in JAR_MN.read_text(encoding="utf-8").splitlines():
            if line.startswith("% "):
                words = line[2:].split()
                out.append(" ".join("browser/" + w[1:] if w.startswith("%") else w for w in words))
        return out

    def test_an_entry_added_to_an_older_package_comes_with_its_manifest_lines(self):
        # #870: the promo artwork is new to this package; without its overrides it would be packed and never shown.
        for magick in (False, True):
            with self.subTest(magick=magick):
                said = self.sync(magick=magick)
                now = self.entries()
                self.assertIn(BRANDING + "illustration-promo.svg", now)
                self.assertNotIn(BRANDING + "illustration-promo.svg", BUILT)
                manifest = self.manifest()
                self.assertEqual(manifest[:3], BUILT_MANIFEST.decode().splitlines())  # the build's own lines first, as they were
                expected = self.jar_mn_lines()
                promo = "chrome://branding/content/illustration-promo.svg"
                self.assertIn(f"override chrome://global/skin/illustrations/kit-happy.svg {promo}", expected)
                for line in expected:
                    self.assertEqual(manifest.count(line), 1, line)  # each once: the registration the build had is not repeated
                self.assertEqual(len(manifest), 3 + len(expected) - 1)
                self.assertTrue(now[dev_sync.MANIFEST].endswith(b"\n"))
                self.assertIn(f"manifest: {len(expected) - 1} lines of jar.mn added to chrome/chrome.manifest", said)

    def test_a_second_sync_does_not_repeat_the_lines(self):
        self.sync(magick=False)
        first = self.entries()[dev_sync.MANIFEST]
        self.sync(magick=False)  # rewritten from omni.ja.orig, so from the build's manifest again
        self.assertEqual(self.entries()[dev_sync.MANIFEST], first)
        self.sync("--reset", magick=False)
        self.assertEqual(self.entries()[dev_sync.MANIFEST], BUILT_MANIFEST)

    def test_a_package_that_has_every_line_keeps_its_manifest_as_it_is(self):
        complete = BUILT_MANIFEST + "".join(line + "\n" for line in self.jar_mn_lines()[1:]).encode()
        with zipfile.ZipFile(self.omni, "w") as package:
            for name, data in {**BUILT, dev_sync.MANIFEST: complete}.items():
                package.writestr(name, data)
        said = self.sync(magick=False)
        self.assertEqual(self.entries()[dev_sync.MANIFEST], complete)
        self.assertNotIn("manifest:", said)

    def test_no_branding_writes_nothing_to_the_manifest(self):
        said = self.sync("--no-branding", magick=False)
        self.assertEqual(self.entries()[dev_sync.MANIFEST], BUILT_MANIFEST)
        self.assertNotIn("manifest:", said)

    def test_a_package_without_a_chrome_manifest_is_refused_before_anything_is_written(self):
        with zipfile.ZipFile(self.omni, "w") as package:
            for name, data in BUILT.items():
                if name != dev_sync.MANIFEST:
                    package.writestr(name, data)
        before = self.omni.read_bytes()
        said = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(sys, "argv", ["dev_sync.py", "--install", str(self.install)]))
            stack.enter_context(mock.patch.object(dev_sync, "have_magick", lambda: False))
            refresh = stack.enter_context(mock.patch.object(dev_sync, "refresh"))
            stack.enter_context(contextlib.redirect_stderr(said))
            with self.assertRaises(SystemExit) as raised:
                dev_sync.main()
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("has no chrome/chrome.manifest", said.getvalue())
        self.assertEqual(refresh.call_count, 0)
        self.assertEqual(self.omni.read_bytes(), before)
        self.assertFalse(self.omni.with_name("omni.ja.orig").exists())
        self.assertEqual(self.icon_files(), self.built_icons())


class ManifestLinesTest(unittest.TestCase):
    """Which of jar.mn's lines a package gets, on lines made up for the case."""

    LINES = (
        ("content branding browser/content/branding/ contentaccessible=yes", frozenset()),
        ("override chrome://a/skin/x.svg chrome://branding/content/x.svg", frozenset({BRANDING + "x.svg"})),
        ("override chrome://a/skin/y.png chrome://branding/content/y.png", frozenset({BRANDING + "y.png"})),
    )

    def test_a_line_whose_file_the_package_will_not_hold_is_left_out(self):
        # The text-only sync packs no PNG: a line pointing at one the package lacks would point at nothing.
        manifest = "content branding browser/content/branding/ contentaccessible=yes\n"
        added = dev_sync.manifest_additions({BRANDING + "x.svg"}, manifest, list(self.LINES))
        self.assertEqual(added, ["override chrome://a/skin/x.svg chrome://branding/content/x.svg"])

    def test_a_line_already_there_is_not_added_whatever_its_spacing(self):
        manifest = "content  branding\tbrowser/content/branding/ contentaccessible=yes  \r\n"
        self.assertEqual(dev_sync.manifest_additions(set(), manifest, list(self.LINES)), [])

    def test_no_manifest_is_refused_only_when_a_line_would_go_in_it(self):
        with self.assertRaisesRegex(dev_sync.Refused, "has no chrome/chrome.manifest"):
            dev_sync.manifest_additions(set(), None, list(self.LINES))
        self.assertEqual(dev_sync.manifest_additions(set(), None, []), [])

    def test_jar_mn_paths_are_written_as_the_build_writes_them(self):
        lines = dict(dev_sync.jar_manifest(JAR_MN.parent))
        self.assertEqual(lines["content branding browser/content/branding/ contentaccessible=yes"], frozenset())
        line = "override chrome://browser/skin/privatebrowsing/favicon.svg chrome://branding/content/private-favicon.svg"
        self.assertEqual(lines[line], frozenset({BRANDING + "private-favicon.svg"}))
        # Every branding file a line points at is one jar.mn packs.
        packed = set(dev_sync.jar_entries(JAR_MN.parent))
        for line, entries in lines.items():
            self.assertLessEqual(entries, packed, line)


class IntoPlaceTest(unittest.TestCase):
    """A file is replaced whole or not at all, through a temporary file nobody planted, which is
    removed when the write fails; the file keeps its permissions."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.target = self.dir / "default16.png"
        self.target.write_bytes(b"the build's icon")
        self.target.chmod(0o644)

    def test_a_failed_write_leaves_the_file_and_no_temporary_file(self):
        def fail(tmp: Path) -> None:
            tmp.write_bytes(b"half")
            raise OSError("disk full")

        with self.assertRaises(OSError):
            dev_sync.into_place(self.target, fail)
        self.assertEqual(self.target.read_bytes(), b"the build's icon")
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["default16.png"])

    def test_a_link_planted_at_the_old_temporary_name_is_not_written_through(self):
        outside = self.dir / "outside"
        outside.write_bytes(b"someone else's file")
        (self.dir / "default16.png.tmp").symlink_to(outside)
        dev_sync.write_into_place(self.target, b"new icon")
        self.assertEqual(self.target.read_bytes(), b"new icon")
        self.assertEqual(outside.read_bytes(), b"someone else's file")

    def test_the_file_keeps_its_permissions(self):
        dev_sync.write_into_place(self.target, b"new icon")
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o644)


if __name__ == "__main__":
    unittest.main()
