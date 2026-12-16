"""#1490: removing sidebar-button in Immersive preserves vertical tabs in the Shell
(no engine patch), and every revealed native toolbar in Immersive paints an opaque
theme background.

What the window draws and persists across customization, new windows and restarts is
exercised in tests/integration/test_immersive_toolbar.py against the engine."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "lib"))
from node_tool import requires_node  # noqa: E402

WINDOW_MODULE = ROOT / "browser" / "shell" / "modules" / "NulavioWindow.sys.mjs"
WINDOW_BAND_CSS = ROOT / "browser" / "shell" / "shared" / "window-band.css"
ADR_0009 = ROOT / "docs" / "adr" / "0009-immersive-layout.md"


@requires_node
class ImmersiveSidebarButtonGuardTest(unittest.TestCase):
    def test_shell_guards_sidebar_manager_without_engine_patch(self):
        source = WINDOW_MODULE.read_text(encoding="utf-8")
        self.assertIn(
            'SidebarManager: "moz-src:///browser/components/sidebar/SidebarManager.sys.mjs"',
            source,
        )
        self.assertIn("#keepVerticalTabsOnButtonRemoval()", source)
        self.assertIn("this.#restoreSidebarRemoval?.();", source)
        # No engine patch changes SidebarManager or its onWidgetRemoved: the Shell guards it alone.
        patches = ROOT / "browser" / "patches"
        for line in (patches / "series").read_text(encoding="utf-8").splitlines():
            name = line.strip()
            if not name or name.startswith("#"):
                continue
            text = (patches / name).read_text(encoding="utf-8")
            self.assertNotIn("SidebarManager", text, name)
            self.assertNotIn("onWidgetRemoved", text, name)

    def test_guard_preserves_vertical_tabs_in_immersive_and_delegates_outside(self):
        source = WINDOW_MODULE.read_text(encoding="utf-8")
        match = re.search(
            r"#keepVerticalTabsOnButtonRemoval\(\)\s*\{(?P<body>.*?)\n  \}",
            source,
            re.S,
        )
        self.assertIsNotNone(match, "expected #keepVerticalTabsOnButtonRemoval() in NulavioWindow.sys.mjs")
        body = match.group("body")
        driver = f"""
const PREF_IMMERSIVE = "nulavio.layout.immersive";
const prefs = new Map([[PREF_IMMERSIVE, true]]);
let placement = null;
const nativeCalls = [];
class FakeSidebarManager {{
  async onWidgetRemoved(id) {{
    nativeCalls.push(id);
  }}
}}
const manager = new FakeSidebarManager();
const lazy = {{
  SidebarManager: manager,
  CustomizableUI: {{ getPlacementOfWidget: () => placement }},
}};
globalThis.Services = {{
  prefs: {{
    getBoolPref: (k, d = false) => (prefs.has(k) ? prefs.get(k) : d),
    setBoolPref: (k, v) => prefs.set(k, Boolean(v)),
    prefIsLocked: () => false,
  }},
}};
function install() {{{body}}}
const restore = install();

// 1. Removing sidebar-button in Immersive skips native switch and marks introduced pref.
placement = null;
await manager.onWidgetRemoved("sidebar-button");
const afterRemove = {{
  nativeCalls: [...nativeCalls],
  introduced: prefs.get("browser.toolbarbuttons.introduced.sidebar-button") ?? null,
}};

// 2. Moving sidebar-button to another area in Immersive neither triggers native nor marks introduced.
prefs.delete("browser.toolbarbuttons.introduced.sidebar-button");
placement = {{ area: "PersonalToolbar" }};
await manager.onWidgetRemoved("sidebar-button");
const afterMove = {{
  nativeCalls: [...nativeCalls],
  introduced: prefs.get("browser.toolbarbuttons.introduced.sidebar-button") ?? null,
}};

// 3. Removing another widget delegates to native immediately.
placement = null;
await manager.onWidgetRemoved("other-button");
const afterOther = [...nativeCalls];

// 4. Outside Immersive, removing sidebar-button delegates to native Firefox behaviour.
prefs.set(PREF_IMMERSIVE, false);
await manager.onWidgetRemoved("sidebar-button");
const afterOutside = [...nativeCalls];

// 5. Restoring on stop() removes the instance override and restores prototype method.
const overriddenBefore = Object.prototype.hasOwnProperty.call(manager, "onWidgetRemoved");
restore();
const overriddenAfter = Object.prototype.hasOwnProperty.call(manager, "onWidgetRemoved");
prefs.set(PREF_IMMERSIVE, true);
await manager.onWidgetRemoved("sidebar-button");

console.log(JSON.stringify({{
  afterRemove,
  afterMove,
  afterOther,
  afterOutside,
  overriddenBefore,
  overriddenAfter,
  afterRestore: [...nativeCalls],
}}));
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", driver],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["afterRemove"], {"nativeCalls": [], "introduced": True})
        self.assertEqual(result["afterMove"], {"nativeCalls": [], "introduced": None})
        self.assertEqual(result["afterOther"], ["other-button"])
        self.assertEqual(result["afterOutside"], ["other-button", "sidebar-button"])
        self.assertTrue(result["overriddenBefore"])
        self.assertFalse(result["overriddenAfter"])
        self.assertEqual(result["afterRestore"], ["other-button", "sidebar-button", "sidebar-button"])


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

    def test_adr_0009_documents_shell_guard_and_revealed_toolbars(self):
        adr = ADR_0009.read_text(encoding="utf-8")
        self.assertIn("#1490", adr)
        self.assertIn("SidebarManager.onWidgetRemoved", adr)
        self.assertIn("#TabsToolbar", adr)


if __name__ == "__main__":
    unittest.main()
