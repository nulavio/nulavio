"""UX3H A-1: the band in the navigation row has a fixed width, so the row never slides."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SHEET = (ROOT / "browser" / "shell" / "shared" / "window-band.css").read_text(encoding="utf-8")
WINDOW = (ROOT / "browser" / "shell" / "modules" / "NulavioWindow.sys.mjs").read_text(encoding="utf-8")


def fused_block() -> str:
    code = re.sub(r"/\*.*?\*/", "", SHEET, flags=re.S)
    start = code.index('@media -moz-pref("sidebar.verticalTabs") and (min-width: 64rem)')
    return code[start:]


class FusedBandTest(unittest.TestCase):
    def test_first_column_is_the_launcher_width_not_the_content(self):
        block = fused_block()
        columns = re.findall(r"grid-template-columns:\s*([^;]+);", block)
        self.assertEqual(columns, ["var(--nv-size-sidebar-launcherExpanded, 224px) minmax(0, 1fr)"])
        self.assertNotIn("auto minmax", block)

    def test_page_name_hidden_only_in_the_fused_row(self):
        block = fused_block()
        self.assertRegex(block, r"#nulavio-band\[nv-neutral\]:not\(\[nv-named\]\) \.nv-band-header \{\s*display: none;")
        # Outside the fused row the header keeps its normal rules.
        self.assertNotRegex(SHEET[: SHEET.index("UX3G A1: with tabs")], r"\.nv-band-header \{[^}]*display: none")

    def test_protection_state_is_never_truncated(self):
        block = fused_block()
        rule = re.search(r"\.nv-band-protection \{([^}]*)\}", block).group(1)
        self.assertIn("flex: none", rule)
        self.assertNotIn("ellipsis", rule)

    def test_trust_surfaces_keep_their_name_on_screen(self):
        plain = re.search(r"PLAIN_SURFACES = Object\.freeze\(new Set\(\[([^\]]*)\]\)\)", WINDOW).group(1)
        self.assertEqual(sorted(re.findall(r'"(\w+)"', plain)), ["newtabTitle", "profilesButton", "settingsTitle"])
        self.assertIn('bar.toggleAttribute("nv-named", trust)', WINDOW)
        self.assertIn('bar.removeAttribute("nv-named")', WINDOW)


class DescenderTest(unittest.TestCase):
    """#1100: text the band clips for its ellipsis keeps its descenders (the «g» of «Banking»).

    `overflow: hidden` clips at the element's own box. Under the band's tight line height (1.2) that box is
    shorter than the face's ascent plus descent, so the bottom of g, j, p, q and y was cut flat. A clipped
    line takes the font's own line height instead, which holds the descent of any face the band falls back to.
    """

    @staticmethod
    def leaf_rules() -> list[tuple[str, str]]:
        code = re.sub(r"/\*.*?\*/", "", SHEET, flags=re.S)
        return [(m.group(1).strip(), m.group(2)) for m in re.finditer(r"([^{};]*)\{([^{}]*)\}", code)]

    def test_the_profile_name_ends_in_an_ellipsis_with_whole_letters(self):
        block = fused_block()
        rule = re.search(r"#nulavio-band\[nv-neutral\]:not\(\[nv-named\]\) \.nv-band-name \{([^}]*)\}", block)
        self.assertIsNotNone(rule, "no rule for the name in the one-row band")
        body = rule.group(1)
        for declaration in ("overflow: hidden", "white-space: nowrap", "text-overflow: ellipsis", "line-height: normal"):
            self.assertIn(declaration, body)

    def test_every_clipped_line_in_the_band_holds_its_descenders(self):
        clipped = [(selector, body) for selector, body in self.leaf_rules() if "text-overflow: ellipsis" in body]
        self.assertGreaterEqual(len(clipped), 2, "the name and the subdomain both end in an ellipsis")
        for selector, body in clipped:
            with self.subTest(rule=selector):
                self.assertIn("line-height: normal", body, "a clipped line under the tight line height cuts g, j, p, q, y")


class PrivateWindowMenuTest(unittest.TestCase):
    """#138: the assistant and profile menu items are hidden in a private window by the window's own sheet."""

    BACKGROUND = (ROOT / "browser" / "shell" / "background.js").read_text(encoding="utf-8")
    MANIFEST = (ROOT / "browser" / "shell" / "manifest.json").read_text(encoding="utf-8")

    def test_the_rule_names_the_engines_id_for_the_item(self):
        shell_id = re.search(r'"id":\s*"([^"]+)"', self.MANIFEST).group(1)
        widget = re.sub(r"[^a-z0-9_-]", "_", shell_id.lower())  # ExtensionCommon.makeWidgetId
        code = re.sub(r"/\*.*?\*/", "", SHEET, flags=re.S)
        for key in ("ASK_MENU", "LINK_MENU"):
            with self.subTest(key=key):
                menu = re.search(rf'const {key} = "([^"]+)";', self.BACKGROUND).group(1)
                selector = f":root[privatebrowsingmode] #contentAreaContextMenu #{widget}-menuitem-_{menu}"
                self.assertRegex(code, re.escape(selector) + r" \{\s*display: none;\s*\}")

    def test_the_background_never_changes_the_items_visibility(self):
        # menus.update() changes an item in every window, and only after the menu is shown.
        self.assertNotRegex(self.BACKGROUND, r"menus\.update\((?:ASK_MENU|LINK_MENU)")
        self.assertIn("if (!id.startsWith(`${LINK_MENU}:`) || tab?.incognito)", self.BACKGROUND)
        self.assertRegex(self.BACKGROUND, r"info\.menuItemId === ASK_MENU && tab && !tab\.incognito")


class ImmersiveSidebar1489Test(unittest.TestCase):
    """#1489: Immersive pauses expand-on-hover without writing prefs, yields the tab list when a same-side
    panel opens, and docks the list beside the panel when pinned."""

    def test_yield_and_pinned_dock_rules_preserve_opposite_panel_and_tokens(self):
        code = re.sub(r"/\*.*?\*/", "", SHEET, flags=re.S)
        self.assertIn("&:not([nulavio-immersive-tabs-yield]) #sidebar-container:is(:hover, :focus-within)", code)
        self.assertRegex(
            code,
            r"&\[nulavio-immersive-tabs-yield\] #sidebar-container \{\s*"
            r"--nulavio-list-slide: translate var\(--nv-motion-duration-fast\) var\(--nv-motion-easing-exit\);",
        )
        self.assertIn(
            '&:not([nulavio-panel-opposite]):has(#nulavio-band .nv-band-pin[aria-pressed="true"]) '
            "#browser:has(> #sidebar-box[sidebar-panel-open])",
            code,
        )

    def test_launcher_sync_never_writes_sidebar_prefs_and_cleans_up(self):
        self.assertNotRegex(WINDOW, r"Services\.prefs\.(set|clear)\w*\(\s*PREF_SIDEBAR_")
        self.assertIn("sidebar.toggleExpandOnHover(false);", WINDOW)
        self.assertIn("sidebar.toggleExpandOnHover(true);", WINDOW)
        self.assertIn('"nulavio-immersive-tabs-yield"', WINDOW)


if __name__ == "__main__":
    unittest.main()
