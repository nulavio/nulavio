"""#1490: removing sidebar-button in Immersive preserves vertical tabs (patch 0018),
and every revealed native toolbar in Immersive paints an opaque theme background.

What the window draws and persists across customization, new windows and restarts is
exercised in tests/integration/test_immersive_toolbar.py against the engine."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PATCH_NAME = "0018-sidebar-keep-vertical-tabs-when-removing-button-in-immersive.patch"
PATCH_PATH = ROOT / "browser" / "patches" / PATCH_NAME
WINDOW_BAND_CSS = ROOT / "browser" / "shell" / "shared" / "window-band.css"
ADR_0009 = ROOT / "docs" / "adr" / "0009-immersive-layout.md"


def added_lines(patch_text: str) -> str:
    return "\n".join(line[1:] for line in patch_text.splitlines() if line.startswith("+") and not line.startswith("+++"))


class ImmersiveSidebarButtonPatchTest(unittest.TestCase):
    def test_patch_is_in_series_and_scoped_to_sidebar_manager(self):
        series = [
            line.strip()
            for line in (ROOT / "browser" / "patches" / "series").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertIn(PATCH_NAME, series)
        patch_text = PATCH_PATH.read_text(encoding="utf-8")
        files = set(re.findall(r"(?m)^\+\+\+ b/(\S+)", patch_text))
        self.assertEqual(files, {"browser/components/sidebar/SidebarManager.sys.mjs"})
        self.assertRegex(patch_text, r"(?m)^Owner: ")
        self.assertRegex(patch_text, r"(?m)^Upstream: ")

    def test_patch_guards_on_widget_removed_with_existing_immersive_pref(self):
        patch_text = PATCH_PATH.read_text(encoding="utf-8")
        added = added_lines(patch_text)
        # Only reads the existing Immersive pref (default false) and marks Firefox's own
        # introduced pref so a first-session removal survives restart.
        self.assertIn('Services.prefs.getBoolPref("nulavio.layout.immersive", false)', added)
        self.assertIn('"browser.toolbarbuttons.introduced.sidebar-button"', added)
        self.assertIn("return;", added)
        # Purely additive: upstream lines of onWidgetRemoved remain untouched outside Immersive.
        self.assertNotRegex(patch_text, r"(?m)^-(?!--)")
        self.assertNotIn("setStringPref", added)
        self.assertNotIn("addWidgetToArea", added)


class ImmersiveRevealedToolbarsPaintCssTest(unittest.TestCase):
    def test_all_revealed_browser_toolbars_paint_opaque_theme_fill_inside_immersive_guard(self):
        css = WINDOW_BAND_CSS.read_text(encoding="utf-8")
        immersive_start = css.index(":root[nulavio-immersive]:not([inFullscreen], [inDOMFullscreen], [customizing])")
        immersive_block = css[immersive_start:]
        match = re.search(
            r"#navigator-toolbox\s*>\s*toolbar\.browser-toolbar:not\(#nulavio-band\)\s*\{(?P<body>.*?\n    \})",
            immersive_block,
            re.S,
        )
        self.assertIsNotNone(match, "Immersive must paint all revealed native toolbars, not only #nav-bar")
        body = match.group("body")
        for expected in (
            "--nulavio-frame-fill: var(--toolbox-background-color);",
            "--nulavio-toolbar-tint: image(var(--toolbar-background-color));",
            "background-color: Canvas;",
            "background-image: var(--nulavio-toolbar-tint), var(--toolbox-background-image), image(var(--nulavio-frame-fill));",
            "&.browser-titlebar",
            "--nulavio-toolbar-tint: none;",
            "&:-moz-window-inactive",
            "--nulavio-frame-fill: var(--toolbox-background-color-inactive);",
        ):
            self.assertIn(expected, body)
        self.assertNotIn("!important", body)
        self.assertNotRegex(body, r"#[0-9a-fA-F]{3,8}\b|\brgba?\(|\bhsla?\(")

    def test_adr_0009_documents_patch_0018_and_revealed_toolbars(self):
        adr = ADR_0009.read_text(encoding="utf-8")
        self.assertIn("#1490", adr)
        self.assertIn("0018", adr)
        self.assertIn("#TabsToolbar", adr)


if __name__ == "__main__":
    unittest.main()
