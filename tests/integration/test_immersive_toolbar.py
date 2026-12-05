"""The revealed navigation toolbar covers the page even when GTK uses it as the titlebar (#1238)."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import harness
import pngdiff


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

                    red = self.painted_row(m, (244, 30, 68))
                    green = self.painted_row(m, (20, 180, 65))
                    red_again = self.painted_row(m, (244, 30, 68))
                    # Even through a translucent fill the red channel falls and green rises, then both
                    # return. A toolbar icon can also finish drawing between screenshots.
                    through = sum(
                        first == last and first[0] > middle[0] and first[1] < middle[1]
                        for first, middle, last in zip(red, green, red_again, strict=True)
                    )
                    self.assertEqual(through, 0, f"of {len(red)} toolbar pixels, {through} followed the page colour")

    def painted_row(self, m, colour):
        """Read the whole toolbar scanline once the same screenshot shows the new page colour below it."""
        m.execute("document.documentElement.style.backgroundColor = arguments[0];", [f"rgb{colour}"])
        left, right, y, control = m.chrome("""
            const r = document.getElementById('nav-bar').getBoundingClientRect();
            const pixels = n => Math.round(n * devicePixelRatio);
            return [r.left, r.right, r.top + r.height / 2, r.bottom + 32].map(pixels);
        """)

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
