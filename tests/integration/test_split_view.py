"""#315: the engine's split view (on by default in Firefox 160) in the Nulavio build. Two tabs side by side in one
window, from the tab menu or the engine's API: the address bar, the identity and, with Imersivo on, the band name the
focused side's site, never the other side's; the side that is not focused keeps the engine's own footer with its site
and connection; both sides are tabs of the same profile, in the side tab list and with the tabs on top."""

from __future__ import annotations

import json
import unittest

import harness

LAYOUT = 'ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioLayout.sys.mjs").NulavioLayout'
STATE = """
const band = document.getElementById('nulavio-band');
const text = name => {
  const e = band.querySelector('.nv-band-' + name);
  return e && e.checkVisibility() ? e.textContent.trim() : null;
};
const footer = panel => {
  // Firefox 162 renamed split-view-footer to address-footer. Both versions
  // expose the inactive side's site identity through this panel-level element.
  const f = panel.querySelector('split-view-footer, address-footer');
  return f?.checkVisibility() ? f.textContent.replace(/\\s+/g, ' ').trim() : null;
};
const panels = [...document.querySelectorAll('.split-view-panel')];
return { selected: gBrowser.selectedBrowser.currentURI.hostPort, urlbar: gURLBar.value,
         split: Boolean(gBrowser.selectedTab.splitview), sides: gBrowser.selectedTab.splitview?.tabs.length ?? 0,
         panels: panels.map(p => ({ selected: p.classList.contains('deck-selected'), footer: footer(p) })),
         host: text('origin-host'), profile: text('name'),
         immersive: document.documentElement.hasAttribute('nulavio-immersive'), vertical: gBrowser.tabContainer.verticalMode };
"""


MENU_IDS = ["context_moveTabToSplitView", "context_separateSplitView", "context_reverseSplitView"]
DARK_NOW = "return matchMedia('(prefers-color-scheme: dark)').matches;"


@unittest.skipUnless(harness.nulavio_engine(), "the Nulavio build's Shell (NULAVIO_ENGINE)")
class SplitViewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.session = harness.GeckoProfileSession(name="Pessoal")
        cls.m = cls.session.start()
        cls.server = harness.FixtureServer()
        cls.server.__enter__()
        cls.a = cls.server.url("/page/Lado-A")
        cls.b = cls.server.url("/page/Lado-B").replace("127.0.0.1", "localhost")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.server.__exit__(None, None, None)
        finally:
            cls.session.cleanup()

    def setUp(self):
        self.m.chrome("window.resizeTo(1400, 900);")
        self.m.navigate(self.a)
        # Cleaned up even when the second tab never loads, so one slow test does not leave its tabs to the next (#436).
        self.addCleanup(self.cleanup)
        self.m.chrome("gBrowser.selectedTab = gBrowser.addTrustedTab(arguments[0]);", [self.b])
        # Marionette's content scripts stay in the first tab: the second tab's title is read from the window. In the
        # first nightly rehearsal the first test's second tab had no title after 10 s, and the next test's had one: the
        # first load of the second site (a process of its own) gets more time, and a failure says what the tab was
        # doing. The cause was not found: alone, and beside 32 busy processes, the module passes (#436).
        title = "return gBrowser.selectedBrowser.contentTitle;"
        loading = (
            "const b = gBrowser.selectedBrowser;"
            "return { title: b.contentTitle, url: b.currentURI.spec, loading: b.webProgress?.isLoadingDocument ?? null,"
            " tabs: gBrowser.tabs.length };"
        )
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(title) == "Lado-B", 30), self.m.chrome(loading))

    def cleanup(self):
        self.m.chrome(
            "Services.prefs.clearUserPref('nulavio.layout.immersive');"
            "for (const tab of [...gBrowser.tabs]) tab.splitview?.unsplitTabs?.('test');"
            "while (gBrowser.tabs.length > 1) gBrowser.removeTab(gBrowser.tabs[gBrowser.tabs.length - 1], { animate: false });"
        )
        self.apply("lateral")

    def apply(self, preset: str):
        self.m.set_context("chrome")
        try:
            return self.m.execute_async(
                "const d = arguments[arguments.length - 1];"
                f"{LAYOUT}.apply(window, arguments[0]).then(() => d(true), e => d(String(e)));",
                [preset],
            )
        finally:
            self.m.set_context("content")

    def state(self) -> dict:
        return self.m.chrome(STATE)

    def split(self) -> None:
        self.assertTrue(self.m.chrome("return Services.prefs.getBoolPref('browser.tabs.splitView.enabled', false);"))
        self.assertTrue(self.m.chrome("return Boolean(gBrowser.addTabSplitView([gBrowser.tabs[0], gBrowser.tabs[1]]));"))
        self.assertTrue(harness.wait_until(lambda: self.state()["sides"] == 2, 10), self.state())

    def select(self, index: int) -> dict:
        self.m.chrome("gBrowser.selectedTab = gBrowser.tabs[arguments[0]];", [index])
        want = ("127.0.0.1:" if index == 0 else "localhost:") + str(self.server.port)
        harness.wait_until(
            lambda: self.state()["selected"] == want and (not self.state()["immersive"] or self.state()["host"] == want), 10
        )
        return self.state()

    def check_sides(self, immersive: bool = False) -> None:
        for index, host in ((0, "127.0.0.1"), (1, "localhost")):
            now = self.select(index)
            other = "localhost" if host == "127.0.0.1" else "127.0.0.1"
            self.assertEqual(now["selected"], f"{host}:{self.server.port}", now)
            self.assertIn(host, now["urlbar"])
            self.assertEqual(len(now["panels"]), 2, now)
            focused = [p for p in now["panels"] if p["selected"]]
            unfocused = [p for p in now["panels"] if not p["selected"]]
            self.assertEqual(len(focused), 1, now)
            # The side that is not focused names its own site in the engine's footer; the focused one has none.
            self.assertIsNone(focused[0]["footer"], now)
            self.assertIn(other, unfocused[0]["footer"] or "", now)
            self.assertEqual(now["immersive"], immersive, now)
            if immersive:
                self.assertEqual(now["host"], f"{host}:{self.server.port}", now)
            self.assertEqual(now["profile"], "Pessoal")

    def test_01_the_address_and_the_identity_follow_the_focused_side(self):
        self.split()
        self.check_sides()

    def test_02_with_imersivo_the_band_names_the_focused_side(self):
        self.split()
        self.m.chrome("Services.prefs.setBoolPref('nulavio.layout.immersive', true);")
        self.assertTrue(harness.wait_until(lambda: self.state()["immersive"], 10), self.state())
        self.check_sides(immersive=True)

    def test_03_with_the_tabs_on_top(self):
        self.assertIs(self.apply("top"), True)
        self.split()
        self.assertFalse(self.state()["vertical"])
        self.check_sides()

    def menu_labels(self) -> list[str | None]:
        """Opens the tab's menu with a right click on the selected tab and reads the split items' labels as the window's
        localization gives them (their words are only set once the menu opens), then closes it."""
        # Not `Marionette.context_click` (#1563): it only clicks in the page of the selected tab and brings the pointer
        # back when the page's menu closes, and this is a tab in the window. If the menu closes at once in a headful run,
        # suspect the pointer first: it stays at the screen's centre (the skill's notes on a bare Xvfb).
        self.m.chrome(
            "const b = gBrowser.selectedTab.getBoundingClientRect();"
            "window.synthesizeMouseEvent('contextmenu', b.left + b.width / 2, b.top + b.height / 2, { button: 2 }, {});"
        )
        state = "return document.getElementById('tabContextMenu').state;"
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(state) == "open", 10), self.m.chrome(state))
        labels = "return arguments[0].map(id => document.getElementById(id)?.getAttribute('label') || null);"
        try:
            harness.wait_until(lambda: all(self.m.chrome(labels, [MENU_IDS])), 10)
            return self.m.chrome(labels, [MENU_IDS])
        finally:
            self.m.chrome("document.getElementById('tabContextMenu').hidePopup();")

    def test_04_the_tab_menu_offers_it_in_the_browsers_language(self):
        # No key: Nulavio gives the engine's split commands none (decision on #315); the tab menu is the way in.
        portuguese = self.menu_labels()
        self.assertEqual(len(portuguese), 3, portuguese)
        self.assertTrue(all(portuguese), portuguese)
        before = self.m.chrome("return Services.locale.requestedLocales;")
        self.m.chrome('Services.locale.requestedLocales = ["en-US"];')
        try:
            type(self).m = self.m = self.session.restart()
            english = self.menu_labels()
        finally:
            self.m.chrome("Services.locale.requestedLocales = arguments[0];", [before])
            type(self).m = self.m = self.session.restart()
        self.assertTrue(all(english), english)
        self.assertNotEqual(portuguese, english)
        self.assertIn("split", " ".join(english).lower())
        print(json.dumps({"pt-BR": portuguese, "en-US": english}, ensure_ascii=False))

    def painted_toolbar(self) -> str:
        """The window's own colour (the first of the frame, the toolbox and the toolbar that is not transparent), read after
        two animation frames, so the window has painted it."""
        self.m.set_context("chrome")
        try:
            return self.m.execute_async(
                "const done = arguments[arguments.length - 1];"
                "const colour = () => [document.documentElement, gNavToolbox, document.getElementById('nav-bar')]"
                ".map(e => getComputedStyle(e).backgroundColor).find(c => c !== 'rgba(0, 0, 0, 0)') ?? null;"
                "requestAnimationFrame(() => requestAnimationFrame(() => done(colour())));"
            )
        finally:
            self.m.set_context("content")

    def settled_toolbar(self, unlike: str | None) -> str:
        """Waits until the toolbar's colour is not `unlike` (the other theme's) and holds over two painted frames."""
        seen = []

        def settled() -> bool:
            seen.append(self.painted_toolbar())
            return len(seen) > 1 and seen[-1] == seen[-2] and seen[-1] != unlike

        self.assertTrue(harness.wait_until(settled, 10), seen[-3:])
        return seen[-1]

    def test_05_captures_in_both_themes(self):
        self.split()
        folder = harness.artifacts_dir() / "split-view"
        folder.mkdir(parents=True, exist_ok=True)
        light = None
        try:
            for dark in (0, 1):
                self.m.chrome("Services.prefs.setIntPref('ui.systemUsesDarkTheme', arguments[0]);", [dark])
                self.assertTrue(harness.wait_until(lambda want=bool(dark): self.m.chrome(DARK_NOW) == want, 10))
                # The media query flips before the window is painted in the new colours: wait for the paint.
                colour = self.settled_toolbar(light if dark else None)
                light = light or colour
                self.m.set_context("chrome")
                try:
                    (folder / f"split-{'dark' if dark else 'light'}.png").write_bytes(self.m.screenshot_png())
                finally:
                    self.m.set_context("content")
        finally:
            self.m.chrome("Services.prefs.clearUserPref('ui.systemUsesDarkTheme');")


if __name__ == "__main__":
    unittest.main()
