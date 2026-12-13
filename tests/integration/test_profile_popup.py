"""#1240: let Gecko size the real toolbar popup from the profile selector document."""

import unittest

import harness
from test_immersive import LAYOUT
from test_profiles import ACTION_BUTTON, MODULE, chrome_async

BAND = "#nulavio-band .nv-band-identity"
ACTION = "#" + ACTION_BUTTON
OPEN_POPUP = """
const browser = [...document.querySelectorAll("panel browser")].find(b =>
  b.closest("panel").state === "open" && b.currentURI?.spec.endsWith("/profiles/popup.html"));
"""
CONTENTS = """
// The host can have its URL and width before the popup document has a root.
if (document.documentElement?.dataset.ready !== "true") return null;
const names = [...document.querySelectorAll(".popup__name")];
const actions = [...document.querySelectorAll(".popup__footer > button:not([hidden])")];
const width = document.documentElement.clientWidth;
const clipped = [...names, ...actions].filter(e => {
  const box = e.getBoundingClientRect();
  return !e.checkVisibility() || !box.width || box.left < 0 || box.right > width + 1;
}).map(e => e.textContent);
return {names: names.map(e => e.textContent), actions: actions.map(e => e.id), width, clipped};
"""
CLICK = """
const el = document.querySelector(arguments[0]), r = el.getBoundingClientRect();
const x = r.x + r.width / 2, y = r.y + r.height / 2;
if (!el.contains(document.elementFromPoint(x, y))) return false;
window.synthesizeMouseEvent("mousemove", x, y, {}, {});
for (const type of ["mousedown", "mouseup"]) {
  window.synthesizeMouseEvent(type, x, y, {button: 0, clickCount: 1}, {});
}
return true;
"""


@unittest.skipUnless(harness.nulavio_engine(), "the profile selector needs the Nulavio build")
class ProfilePopupTest(unittest.TestCase):
    def check_opening(self, m, entry):
        # Reveal the immersive toolbar before clicking the action at its live position.
        m.chrome("window.synthesizeMouseEvent('mousemove', innerWidth / 2, 2, {}, {});")
        self.assertTrue(harness.wait_until(lambda: m.chrome(CLICK, [entry])), "selector control was not reachable")
        state = None

        def fits():
            nonlocal state
            result = chrome_async(
                m,
                OPEN_POPUP
                + """
                if (!browser?.getBoundingClientRect().width) return null;
                const actor = browser.browsingContext.currentWindowGlobal.getActor("MarionetteCommands");
                const page = await actor.executeScript(args[0], [], {});
                return page && {hostWidth: browser.getBoundingClientRect().width, ...page};
                """,
                [CONTENTS],
            )
            self.assertNotIn("error", result)
            state = result["ok"]
            return state and 240 <= state["width"] <= state["hostWidth"] + 1 and not state["clipped"]

        try:
            self.assertTrue(harness.wait_until(fits, 5), f"popup did not fit its names and actions: {state}")
            self.assertEqual(state["names"], ["Personal", "Work"])
            self.assertCountEqual(state["actions"], ["new-profile", "new-temporary", "manage", "settings"])
        finally:
            m.chrome(OPEN_POPUP + 'browser?.closest("panel").hidePopup();')
            self.assertTrue(harness.wait_until(lambda: m.chrome(OPEN_POPUP + "return !browser;")))

    def test_first_open_and_reopen_from_both_controls(self):
        session = harness.GeckoProfileSession(name="Personal")
        self.addCleanup(session.cleanup)
        session.env["MOZ_GTK_TITLEBAR_DECORATION"] = "client"
        m = session.start()
        created = chrome_async(m, f"await {LAYOUT}.apply(window, 'lateral'); return {MODULE}.create({{name:'Work'}});")
        self.assertIn("ok", created, created)
        m.navigate("about:newtab")
        m.chrome("""
            Services.prefs.setBoolPref("nulavio.layout.immersive", true);
            Services.prefs.setIntPref("ui.systemUsesDarkTheme", 1);
        """)
        for width, entries in ((1280, (BAND, ACTION)), (740, (ACTION, BAND))):
            m.chrome("window.resizeTo(arguments[0], 800);", [width])
            self.assertTrue(harness.wait_until(lambda w=width: m.chrome("return window.outerWidth") == w))
            for entry in entries:
                for opening in range(2):
                    with self.subTest(width=width, entry=entry, opening=opening):
                        self.check_opening(m, entry)
