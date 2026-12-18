"""The engine's Customize sidebar panel closes once its Settings link opens Settings (#1579)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import harness

SHOW = """
const done = arguments[arguments.length - 1];
(async () => {
  await SidebarController.show('viewCustomizeSidebar');
  const panel = SidebarController.browser.contentDocument;
  const customize = panel.querySelector('sidebar-customize');
  await customize.updateComplete;
  const link = customize.shadowRoot.querySelector('#manage-settings a');
  if (!link) throw new Error('no settings link in ' + panel.documentURI);
  return true;
})().then(done, e => done({error: String(e)}));
"""

LINK = (
    "SidebarController.browser.contentDocument.querySelector('sidebar-customize').shadowRoot.querySelector('#manage-settings a')"
)

# A real click from the panel's own window: mousedown and mouseup at the link's centre.
CLICK = f"""
const link = {LINK};
const r = link.getBoundingClientRect();
const x = r.x + r.width / 2, y = r.y + r.height / 2;
const w = link.ownerDocument.defaultView;
w.synthesizeMouseEvent('mousedown', x, y, {{button: 0, clickCount: 1}}, {{}});
w.synthesizeMouseEvent('mouseup', x, y, {{button: 0, clickCount: 1}}, {{}});
"""

# A real key on the link, focused as the keyboard would focus it.
KEY = f"""
const [key, code, keyCode] = arguments;
const link = {LINK};
Services.focus.setFocus(link, Ci.nsIFocusManager.FLAG_BYKEY);
if (link.getRootNode().activeElement !== link) throw new Error('the link did not take the focus');
const tip = Cc['@mozilla.org/text-input-processor;1'].createInstance(Ci.nsITextInputProcessor);
if (!tip.beginInputTransactionForTests(window)) throw new Error('no native keyboard transaction');
const e = new KeyboardEvent('', {{key, code, keyCode}});
tip.keydown(e); tip.keyup(e);
"""

SHELL = "ChromeUtils.importESModule('resource://builtin-addons/nulavio-shell/modules/NulavioWindow.sys.mjs').NulavioWindow"

STATE = """
return {
  open: SidebarController.isOpen,
  current: SidebarController.currentID,
  settings: gBrowser.currentURI.spec.startsWith('about:preferences'),
  tabs: gBrowser.tabs.length,
  vertical: Services.prefs.getBoolPref('sidebar.verticalTabs', false),
  launcher: Boolean(document.querySelector('sidebar-main')?.checkVisibility()),
};
"""


@unittest.skipUnless(harness.nulavio_engine(), "the Nulavio build's native sidebar")
class SidebarCustomizeTest(unittest.TestCase):
    def setUp(self):
        session = harness.GeckoProfileSession(name="Painel")
        self.addCleanup(session.cleanup)
        self.m = session.start()
        # A page in the tab, so Settings opens in a tab of its own rather than replacing a blank one.
        self.m.navigate("data:text/html,<title>Page</title><p>page")
        self.addCleanup(self.m.chrome, "Services.prefs.clearUserPref('sidebar.verticalTabs');")

    def show_customize(self):
        self.m.set_context("chrome")
        try:
            shown = self.m.execute_async(SHOW)
        finally:
            self.m.set_context("content")
        self.assertIs(shown, True, shown)
        self.assertEqual(self.m.chrome(STATE)["current"], "viewCustomizeSidebar")

    def close_settings(self):
        self.m.chrome(
            "for (const tab of [...gBrowser.tabs]) {"
            "  if (tab.linkedBrowser.currentURI.spec.startsWith('about:preferences')) gBrowser.removeTab(tab);"
            "}"
        )

    def test_the_settings_link_closes_the_panel_by_click_and_enter_in_both_layouts(self):
        for vertical in (True, False):
            self.m.chrome("Services.prefs.setBoolPref('sidebar.verticalTabs', arguments[0]);", [vertical])
            self.assertTrue(harness.wait_until(lambda v=vertical: self.m.chrome(STATE)["vertical"] is v, 5))
            for how in ("click", "Enter"):
                with self.subTest(vertical=vertical, how=how):
                    self.show_customize()
                    before = self.m.chrome(STATE)
                    if how == "click":
                        self.m.chrome(CLICK)
                    else:
                        self.m.chrome(KEY, ["Enter", "Enter", 13])
                    self.assertTrue(
                        harness.wait_until(lambda: (s := self.m.chrome(STATE))["settings"] and not s["open"], 8),
                        self.m.chrome(STATE),
                    )
                    after = self.m.chrome(STATE)
                    self.assertEqual(after["tabs"], before["tabs"] + 1, after)
                    # The tab list stays where it was: the launcher in Lateral, the toolbar tabs on top.
                    self.assertEqual((after["vertical"], after["launcher"]), (before["vertical"], before["launcher"]), after)
                    self.close_settings()

    def test_other_keys_and_a_closed_settings_link_leave_the_panel_open(self):
        self.show_customize()
        tabs = self.m.chrome(STATE)["tabs"]
        # Space on the link is not one the engine acts on: no Settings, and the panel stays.
        self.m.chrome(KEY, [" ", "Space", 32])
        self.assertFalse(harness.wait_until(lambda: not self.m.chrome(STATE)["open"], 1.5), self.m.chrome(STATE))
        state = self.m.chrome(STATE)
        self.assertEqual((state["current"], state["tabs"], state["settings"]), ("viewCustomizeSidebar", tabs, False), state)
        # Settings opened some other way leaves the panel as it is.
        self.m.chrome("openPreferences();")
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(STATE)["settings"], 8), self.m.chrome(STATE))
        self.assertFalse(harness.wait_until(lambda: not self.m.chrome(STATE)["open"], 1.5), self.m.chrome(STATE))
        self.close_settings()
        # Shown again (a new document in the same panel), the link still closes it.
        self.m.chrome("SidebarController.hide();")
        self.show_customize()
        self.m.chrome(CLICK)
        self.assertTrue(
            harness.wait_until(lambda: (s := self.m.chrome(STATE))["settings"] and not s["open"], 8), self.m.chrome(STATE)
        )

    def test_a_panel_open_before_the_shell_starts_and_a_shell_that_stops(self):
        """Review of #1581: a panel shown before the Shell attaches closes too; a Shell that stops leaves it alone."""
        self.addCleanup(self.m.chrome, f"{SHELL}.start();")
        # Shown while the Shell is stopped (as a restored panel can be before the Shell attaches to its window).
        self.m.chrome(f"{SHELL}.stop();")
        self.show_customize()
        self.m.chrome(f"{SHELL}.start();")
        self.m.chrome(CLICK)
        self.assertTrue(
            harness.wait_until(lambda: (s := self.m.chrome(STATE))["settings"] and not s["open"], 8), self.m.chrome(STATE)
        )
        self.close_settings()
        # The link handled, then the Shell stops before the panel closes: the stopped Shell does not close it.
        self.show_customize()
        self.m.chrome(CLICK + f"{SHELL}.stop();")
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(STATE)["settings"], 8), self.m.chrome(STATE))
        self.assertFalse(harness.wait_until(lambda: not self.m.chrome(STATE)["open"], 1.5), self.m.chrome(STATE))
        self.assertEqual(self.m.chrome(STATE)["current"], "viewCustomizeSidebar")


if __name__ == "__main__":
    unittest.main()
