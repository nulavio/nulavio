"""Immersive revealed toolbars paint opaque theme fills (#1238, #1490) and removing
sidebar-button in Immersive preserves vertical tabs and customisation (#1490)."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import harness
import pngdiff

SECURITY_CUES = """
const view = document.documentElement.getBoundingClientRect();
return [
  "identity-box",
  "trust-icon-container",
  "tracking-protection-icon-container",
  "identity-permission-box",
  "remote-control-box",
  "notification-popup-box",
].map(id => {
  const e = document.getElementById(id);
  if (!e) return { id, missing: true };
  const s = getComputedStyle(e), b = e.getBoundingClientRect();
  return {
    id,
    display: s.display,
    visibility: s.visibility,
    opacity: s.opacity,
    width: Math.round(b.width),
    height: Math.round(b.height),
    inside: b.width > 0 && b.height > 0 && b.top >= view.top && b.bottom <= view.bottom,
  };
});
"""


def settle_chrome(m) -> None:
    """Wait one microtask and two animation frames in the chrome window."""
    m.set_context("chrome")
    try:
        m.execute_async(SETTLE_MICROTASK_AND_FRAMES)
    finally:
        m.set_context("content")


SETTLE_MICROTASK_AND_FRAMES = """
const done = arguments[arguments.length - 1];
Promise.resolve().then(() =>
  requestAnimationFrame(() => requestAnimationFrame(() => done(true)))
);
"""


@unittest.skipUnless(harness.nulavio_engine(), "Immersive needs the built-in Shell on the engine")
class ImmersiveToolbarPaintTest(unittest.TestCase):
    def test_page_colour_does_not_show_through_the_revealed_toolbar(self):
        session = harness.GeckoProfileSession(name="Toolbar")
        self.addCleanup(session.cleanup)
        session.env["MOZ_GTK_TITLEBAR_DECORATION"] = "client"
        prefs = {"sidebar.verticalTabs": True, "browser.tabs.inTitlebar": 1, "nulavio.layout.immersive": True}
        if "MOZ_HEADLESS" in session.env:
            prefs["ui.GtkCSDAvailable"] = 1  # the headless widget has no window manager
        with patch.dict(harness.PROFILE_TEST_PREFS, prefs):
            m = session.start()
        with harness.FixtureServer() as server:
            m.navigate(server.url("/page/Toolbar"))
            m.execute("document.body.replaceChildren();")
            m.chrome("gBrowser.selectedBrowser.focus();")
            nav = "document.getElementById('nav-bar')"
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome(
                        "return document.documentElement.hasAttribute('nulavio-immersive')"
                        f" && {nav}.matches('.browser-titlebar');"
                    )
                ),
                "vertical tabs must put the window controls on the navigation toolbar",
            )
            for dark, native in ((False, False), (True, False), (False, True)):
                with self.subTest(dark=dark, native=native):
                    if native:
                        # GTK themes can supply a translucent headerbar colour.
                        m.chrome("""
                            Services.prefs.setBoolPref("nulavio.horizon.enabled", false);
                            Services.prefs.setBoolPref("browser.theme.native-theme", true);
                            Services.prefs.setStringPref("ui.activecaption", "rgba(20, 40, 60, 0.5)");
                            Services.prefs.setStringPref("ui.inactivecaption", "rgba(20, 40, 60, 0.5)");
                        """)
                        self.assertTrue(
                            harness.wait_until(
                                lambda: m.chrome(
                                    f"return getComputedStyle({nav}).backgroundImage.includes('rgba(20, 40, 60, 0.5)');"
                                )
                            ),
                            "the toolbar must use the translucent native frame for this case",
                        )
                    m.chrome("Services.prefs.setIntPref('ui.systemUsesDarkTheme', arguments[0]);", [int(dark)])
                    self.assertTrue(
                        harness.wait_until(
                            lambda want=dark: m.chrome("return matchMedia('(prefers-color-scheme: dark)').matches") == want
                        )
                    )
                    m.chrome("window.synthesizeMouseEvent('mousemove', innerWidth / 2, innerHeight / 2, {}, {});")
                    self.assertTrue(harness.wait_until(lambda: m.chrome(f"return getComputedStyle({nav}).opacity === '0';")))
                    page_box = "return gBrowser.selectedBrowser.getBoundingClientRect().toJSON();"
                    hidden = m.chrome(page_box)
                    m.chrome("window.synthesizeMouseEvent('mousemove', innerWidth / 2, 4, {}, {});")
                    self.assertTrue(
                        harness.wait_until(
                            lambda: m.chrome(f"return gNavToolbox.matches(':hover') && getComputedStyle({nav}).opacity === '1';")
                        )
                    )
                    self.assertEqual(hidden, m.chrome(page_box), "revealing the toolbar moved the page")

                    self._assert_bar_opaque(m, "nav-bar")

    def test_top_tabs_strip_is_opaque_across_themes_and_keeps_indicators_and_controls(self):
        """#1490: explicit horizontal tabs in Immersive paint an opaque theme fill across the whole tab row."""
        session = harness.GeckoProfileSession(name="TopTabs")
        self.addCleanup(session.cleanup)
        session.env["MOZ_GTK_TITLEBAR_DECORATION"] = "client"
        prefs = {"sidebar.verticalTabs": False, "browser.tabs.inTitlebar": 1, "nulavio.layout.immersive": True}
        if "MOZ_HEADLESS" in session.env:
            prefs["ui.GtkCSDAvailable"] = 1
        with patch.dict(harness.PROFILE_TEST_PREFS, prefs):
            m = session.start()
        with harness.FixtureServer() as server:
            m.navigate(server.url("/page/TopTabs"))
            m.execute("document.body.replaceChildren();")
            m.chrome(
                "gBrowser.addTab(arguments[0], { triggeringPrincipal: Services.scriptSecurityManager.getSystemPrincipal() });",
                [server.url("/page/SecondTab")],
            )
            m.chrome("gBrowser.selectedBrowser.focus();")
            tabs = "document.getElementById('TabsToolbar')"
            nav = "document.getElementById('nav-bar')"
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome(
                        "return document.documentElement.hasAttribute('nulavio-immersive')"
                        " && !gBrowser.tabContainer.verticalMode"
                        f" && {tabs}.matches('.browser-titlebar')"
                        f" && {tabs}.getBoundingClientRect().height > 0;"
                    )
                ),
                "explicit top tabs must render TabsToolbar as the titlebar in Immersive",
            )
            for dark, native in ((False, False), (True, False), (False, True)):
                with self.subTest(dark=dark, native=native):
                    if native:
                        m.chrome("""
                            Services.prefs.setBoolPref("nulavio.horizon.enabled", false);
                            Services.prefs.setBoolPref("browser.theme.native-theme", true);
                            Services.prefs.setStringPref("ui.activecaption", "rgba(20, 40, 60, 0.5)");
                            Services.prefs.setStringPref("ui.inactivecaption", "rgba(20, 40, 60, 0.5)");
                        """)
                        self.assertTrue(
                            harness.wait_until(
                                lambda: m.chrome(
                                    f"return getComputedStyle({tabs}).backgroundImage.includes('rgba(20, 40, 60, 0.5)');"
                                )
                            ),
                            "TabsToolbar must use the translucent native frame for this case",
                        )
                    m.chrome("Services.prefs.setIntPref('ui.systemUsesDarkTheme', arguments[0]);", [int(dark)])
                    self.assertTrue(
                        harness.wait_until(
                            lambda want=dark: m.chrome("return matchMedia('(prefers-color-scheme: dark)').matches") == want
                        )
                    )
                    m.chrome("window.synthesizeMouseEvent('mousemove', innerWidth / 2, innerHeight / 2, {}, {});")
                    self.assertTrue(
                        harness.wait_until(
                            lambda: m.chrome(
                                f"return getComputedStyle({tabs}).opacity === '0' && getComputedStyle({nav}).opacity === '0';"
                            )
                        )
                    )
                    page_box = "return gBrowser.selectedBrowser.getBoundingClientRect().toJSON();"
                    hidden = m.chrome(page_box)
                    m.chrome("window.synthesizeMouseEvent('mousemove', innerWidth / 2, 4, {}, {});")
                    self.assertTrue(
                        harness.wait_until(
                            lambda: m.chrome(
                                "return gNavToolbox.matches(':hover')"
                                f" && getComputedStyle({tabs}).opacity === '1'"
                                f" && getComputedStyle({nav}).opacity === '1';"
                            )
                        )
                    )
                    self.assertEqual(hidden, m.chrome(page_box), "revealing top tabs + toolbar moved the page")
                    self._assert_bar_opaque(m, "TabsToolbar")
                    self._assert_bar_opaque(m, "nav-bar")
                    cues_immersive = m.chrome(SECURITY_CUES)
                    trust_cue = next(c for c in cues_immersive if c["id"] == "trust-icon-container")
                    self.assertTrue(trust_cue["inside"], trust_cue)
                    # Leaving Immersive briefly confirms the engine's security cues match native rendering.
                    m.chrome("Services.prefs.setBoolPref('nulavio.layout.immersive', false);")
                    self.assertTrue(
                        harness.wait_until(
                            lambda: m.chrome("return !document.documentElement.hasAttribute('nulavio-immersive');")
                        )
                    )
                    self.assertEqual(cues_immersive, m.chrome(SECURITY_CUES), "Immersive must not alter native security cues")
                    m.chrome("Services.prefs.setBoolPref('nulavio.layout.immersive', true);")
                    self.assertTrue(
                        harness.wait_until(lambda: m.chrome("return document.documentElement.hasAttribute('nulavio-immersive');"))
                    )

            # Pin and URL-bar focus keep top tabs and nav-bar revealed; turning Immersive off restores normal flow.
            m.chrome("window.synthesizeMouseEvent('mousemove', innerWidth / 2, innerHeight / 2, {}, {});")
            self.assertTrue(harness.wait_until(lambda: m.chrome(f"return getComputedStyle({tabs}).opacity === '0';")))
            m.chrome("document.querySelector('#nulavio-band .nv-band-pin').click();")
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome(
                        f"return getComputedStyle({tabs}).opacity === '1' && getComputedStyle({nav}).opacity === '1';"
                    )
                ),
                "band pin must keep top tabs and nav-bar shown",
            )
            m.chrome("document.querySelector('#nulavio-band .nv-band-pin').click();")
            self.assertTrue(harness.wait_until(lambda: m.chrome(f"return getComputedStyle({tabs}).opacity === '0';")))

            m.chrome("gURLBar.focus();")
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome(
                        "return gURLBar.focused"
                        f" && getComputedStyle({tabs}).opacity === '1'"
                        f" && getComputedStyle({nav}).opacity === '1';"
                    )
                ),
                "focusing the address bar must reveal top tabs and nav-bar",
            )
            m.chrome("gBrowser.selectedBrowser.focus();")
            self.assertTrue(harness.wait_until(lambda: m.chrome(f"return getComputedStyle({tabs}).opacity === '0';")))

            m.chrome("Services.prefs.setBoolPref('nulavio.layout.immersive', false);")
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome(
                        "return !document.documentElement.hasAttribute('nulavio-immersive')"
                        f" && getComputedStyle({tabs}).opacity === '1'"
                        f" && getComputedStyle({nav}).opacity === '1';"
                    )
                ),
                "leaving Immersive must restore normal top-tabs layout",
            )

    def test_removing_sidebar_button_in_immersive_preserves_vertical_tabs_and_customization(self):
        """#1490: removing sidebar-button while Immersive is on preserves vertical tabs, sidebar state,
        edge/keyboard access, new windows, restarts, and explicit orientation changes."""
        session = harness.GeckoProfileSession(name="RemoveBtnImmersive")
        self.addCleanup(session.cleanup)
        m = session.start()
        with harness.FixtureServer() as server:
            m.navigate(server.url("/page/VerticalImmersive"))
            m.chrome("""
                Services.prefs.setBoolPref("sidebar.verticalTabs", true);
                Services.prefs.setStringPref("sidebar.visibility", "always-show");
                Services.prefs.setBoolPref("nulavio.layout.immersive", true);
                gBrowser.selectedBrowser.focus();
            """)
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome(
                        "return document.documentElement.hasAttribute('nulavio-immersive')"
                        " && gBrowser.tabContainer.verticalMode"
                        " && !!document.getElementById('sidebar-button');"
                    )
                )
            )
            # Open a native sidebar panel so we prove closeAllSidebars() did not wipe sidebar state.
            m.chrome("SidebarController.show('viewBookmarksSidebar');")
            self.assertTrue(harness.wait_until(lambda: m.chrome("return SidebarController.isOpen;")))

            # Moving sidebar-button to another toolbar area preserves layout and placement.
            m.chrome("""
                const { CustomizableUI } = ChromeUtils.importESModule(
                  "moz-src:///browser/components/customizableui/CustomizableUI.sys.mjs"
                );
                CustomizableUI.addWidgetToArea("sidebar-button", CustomizableUI.AREA_BOOKMARKS);
            """)
            settle_chrome(m)
            moved = m.chrome("""
                const { CustomizableUI } = ChromeUtils.importESModule(
                  "moz-src:///browser/components/customizableui/CustomizableUI.sys.mjs"
                );
                return {
                  area: CustomizableUI.getPlacementOfWidget("sidebar-button")?.area ?? null,
                  verticalPref: Services.prefs.getBoolPref("sidebar.verticalTabs"),
                  verticalMode: gBrowser.tabContainer.verticalMode,
                  panelOpen: SidebarController.isOpen,
                };
            """)
            self.assertEqual(
                moved,
                {"area": "PersonalToolbar", "verticalPref": True, "verticalMode": True, "panelOpen": True},
            )

            # Removing sidebar-button completely in Immersive preserves vertical tabs, visibility and panel state.
            m.chrome("""
                const { CustomizableUI } = ChromeUtils.importESModule(
                  "moz-src:///browser/components/customizableui/CustomizableUI.sys.mjs"
                );
                CustomizableUI.removeWidgetFromArea("sidebar-button");
            """)
            settle_chrome(m)
            after_remove = m.chrome("""
                const { CustomizableUI } = ChromeUtils.importESModule(
                  "moz-src:///browser/components/customizableui/CustomizableUI.sys.mjs"
                );
                return {
                  placement: CustomizableUI.getPlacementOfWidget("sidebar-button"),
                  verticalPref: Services.prefs.getBoolPref("sidebar.verticalTabs"),
                  verticalMode: gBrowser.tabContainer.verticalMode,
                  visibility: Services.prefs.getStringPref("sidebar.visibility"),
                  panelOpen: SidebarController.isOpen,
                  tabsToolbarHeight: Math.round(document.getElementById("TabsToolbar").getBoundingClientRect().height),
                };
            """)
            self.assertEqual(
                after_remove,
                {
                    "placement": None,
                    "verticalPref": True,
                    "verticalMode": True,
                    "visibility": "always-show",
                    "panelOpen": True,
                    "tabsToolbarHeight": 0,
                },
                "removing sidebar-button in Immersive must keep vertical tabs, sidebar state and customization",
            )
            m.chrome("SidebarController.hide();")
            self.assertTrue(harness.wait_until(lambda: m.chrome("return !SidebarController.isOpen;")))

            # Edge hover and keyboard focus still reveal the vertical tab list without sidebar-button.
            m.chrome("window.synthesizeMouseEvent('mousemove', innerWidth / 2, innerHeight / 2, {}, {});")
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome("return document.getElementById('sidebar-container').getBoundingClientRect().right <= 0;")
                )
            )
            m.chrome("window.synthesizeMouseEvent('mousemove', 2, Math.round(innerHeight / 2), {}, {});")
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome("return document.getElementById('sidebar-container').getBoundingClientRect().left >= -1;")
                ),
                "left edge hover must still reveal vertical tabs after sidebar-button removal",
            )
            m.chrome("window.synthesizeMouseEvent('mousemove', innerWidth / 2, innerHeight / 2, {}, {});")
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome("return document.getElementById('sidebar-container').getBoundingClientRect().right <= 0;")
                )
            )
            m.chrome("gBrowser.selectedTab.focus();")
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome("return document.getElementById('sidebar-container').getBoundingClientRect().left >= -1;")
                ),
                "keyboard focus inside the vertical tab strip must still reveal it after sidebar-button removal",
            )
            m.chrome("gBrowser.selectedBrowser.focus();")
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome("return document.getElementById('sidebar-container').getBoundingClientRect().right <= 0;")
                )
            )

            # Customize mode suspends Immersive cleanly and exits back without re-adding sidebar-button.
            m.chrome("gCustomizeMode.enter();")
            self.assertTrue(harness.wait_until(lambda: m.chrome("return document.documentElement.hasAttribute('customizing');")))
            m.chrome("gCustomizeMode.exit();")
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome(
                        "return !document.documentElement.hasAttribute('customizing')"
                        " && document.documentElement.hasAttribute('nulavio-immersive')"
                        " && gBrowser.tabContainer.verticalMode;"
                    )
                )
            )

            # Opening another window preserves vertical tabs and the removed sidebar-button.
            m.chrome("window.__nvSecondWin = OpenBrowserWindow();")
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome(
                        "const w = window.__nvSecondWin;"
                        "return Boolean(w && !w.closed && w.gBrowser && w.document.readyState === 'complete'"
                        " && w.SidebarController && !w.SidebarController.uninitializing);"
                    )
                )
            )
            second_state = m.chrome("""
                const w = window.__nvSecondWin;
                const { CustomizableUI } = ChromeUtils.importESModule(
                  "moz-src:///browser/components/customizableui/CustomizableUI.sys.mjs"
                );
                const state = {
                  verticalMode: w.gBrowser.tabContainer.verticalMode,
                  buttonInDom: Boolean(w.document.getElementById("sidebar-button")),
                  placement: CustomizableUI.getPlacementOfWidget("sidebar-button"),
                };
                w.close();
                delete window.__nvSecondWin;
                return state;
            """)
            self.assertEqual(second_state, {"verticalMode": True, "buttonInDom": False, "placement": None})

            # Restarting the same disposable profile preserves vertical tabs and the removed button.
            m = session.restart()
            m.navigate(server.url("/page/AfterRestart"))
            m.chrome("gBrowser.selectedBrowser.focus();")
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome(
                        "return document.documentElement.hasAttribute('nulavio-immersive') && gBrowser.tabContainer.verticalMode;"
                    )
                ),
                "restarting must preserve Immersive and vertical tabs",
            )
            restarted = m.chrome("""
                const { CustomizableUI } = ChromeUtils.importESModule(
                  "moz-src:///browser/components/customizableui/CustomizableUI.sys.mjs"
                );
                return {
                  placement: CustomizableUI.getPlacementOfWidget("sidebar-button"),
                  verticalPref: Services.prefs.getBoolPref("sidebar.verticalTabs"),
                  verticalMode: gBrowser.tabContainer.verticalMode,
                };
            """)
            self.assertEqual(restarted, {"placement": None, "verticalPref": True, "verticalMode": True})

            # Explicitly switching tab orientation still works both ways without forcing sidebar-button back.
            m.chrome("Services.prefs.setBoolPref('sidebar.verticalTabs', false);")
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome(
                        "return !gBrowser.tabContainer.verticalMode"
                        " && document.getElementById('TabsToolbar').getBoundingClientRect().height > 0;"
                    )
                ),
                "explicit switch to top tabs must still work after sidebar-button removal",
            )
            m.chrome("Services.prefs.setBoolPref('sidebar.verticalTabs', true);")
            self.assertTrue(harness.wait_until(lambda: m.chrome("return gBrowser.tabContainer.verticalMode;")))
            self.assertIsNone(
                m.chrome("""
                    const { CustomizableUI } = ChromeUtils.importESModule(
                      "moz-src:///browser/components/customizableui/CustomizableUI.sys.mjs"
                    );
                    return CustomizableUI.getPlacementOfWidget("sidebar-button");
                """),
                "switching orientation back must not re-add sidebar-button",
            )

            # Returning to normal layout preserves vertical tabs and the removed button.
            m.chrome("Services.prefs.setBoolPref('nulavio.layout.immersive', false);")
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome(
                        "return !document.documentElement.hasAttribute('nulavio-immersive')"
                        " && gBrowser.tabContainer.verticalMode"
                        " && document.getElementById('sidebar-container').getBoundingClientRect().width > 0;"
                    )
                )
            )

    def test_removing_sidebar_button_outside_immersive_keeps_native_firefox_behavior(self):
        """#1490: outside Immersive, removing sidebar-button keeps Firefox's native Bug 1970015 behaviour."""
        session = harness.GeckoProfileSession(name="RemoveBtnNative")
        self.addCleanup(session.cleanup)
        m = session.start()
        with harness.FixtureServer() as server:
            m.navigate(server.url("/page/NativeLayout"))
            m.chrome("""
                Services.prefs.setBoolPref("nulavio.layout.immersive", false);
                Services.prefs.setBoolPref("sidebar.verticalTabs", true);
                Services.prefs.setStringPref("sidebar.visibility", "always-show");
            """)
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome(
                        "return !document.documentElement.hasAttribute('nulavio-immersive')"
                        " && gBrowser.tabContainer.verticalMode"
                        " && !!document.getElementById('sidebar-button');"
                    )
                )
            )
            m.chrome("""
                const { CustomizableUI } = ChromeUtils.importESModule(
                  "moz-src:///browser/components/customizableui/CustomizableUI.sys.mjs"
                );
                CustomizableUI.removeWidgetFromArea("sidebar-button");
            """)
            self.assertTrue(
                harness.wait_until(
                    lambda: m.chrome(
                        "return !Services.prefs.getBoolPref('sidebar.verticalTabs') && !gBrowser.tabContainer.verticalMode;"
                    )
                ),
                "outside Immersive, removing sidebar-button must keep Firefox's native switch to horizontal tabs",
            )

    def _assert_bar_opaque(self, m, bar_id: str) -> None:
        red = self.painted_row(m, (244, 30, 68), bar_id)
        green = self.painted_row(m, (20, 180, 65), bar_id)
        red_again = self.painted_row(m, (244, 30, 68), bar_id)
        # Even through a translucent fill the red channel falls and green rises, then both
        # return. A toolbar icon can also finish drawing between screenshots.
        through = sum(
            first == last and first[0] > middle[0] and first[1] < middle[1]
            for first, middle, last in zip(red, green, red_again, strict=True)
        )
        self.assertEqual(through, 0, f"of {len(red)} {bar_id} pixels, {through} followed the page colour")

    def painted_row(self, m, colour, bar_id: str = "nav-bar"):
        """Read the whole toolbar scanline once the same screenshot shows the new page colour below it."""
        m.execute("document.documentElement.style.backgroundColor = arguments[0];", [f"rgb{colour}"])
        left, right, y, control = m.chrome(
            """
            const r = document.getElementById(arguments[0]).getBoundingClientRect();
            const nav = document.getElementById('nav-bar').getBoundingClientRect();
            const pixels = n => Math.round(n * devicePixelRatio);
            return [r.left, r.right, r.top + r.height / 2, nav.bottom + 32].map(pixels);
            """,
            [bar_id],
        )

        def capture():
            m.set_context("chrome")
            try:
                png = m.screenshot_png()
            finally:
                m.set_context("content")
            width, _, bpp, rows = pngdiff.decode(png)
            self.assertTrue(0 <= left < right <= width)
            centre = (left + right) // 2 * bpp
            if rows[control][centre : centre + 3] != bytes(colour):
                return None
            return [rows[y][x * bpp : x * bpp + 3] for x in range(left, right)]

        row = harness.wait_until(capture, timeout=10)
        self.assertTrue(row, "the control pixel below the toolbar never took the page colour")
        return row
