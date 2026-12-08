"""uBlock Origin in private windows, on a new profile of the Nulavio build (#1275).

The build's policy installs uBlock Origin with `private_browsing: true` in its `ExtensionSettings` entry
(scripts/build/make_distribution.py), and the engine grants it the private-window permission from that entry at
every start; while the policy sets it, the Add-ons page offers no switch for it (docs/architecture/extension-model.md,
Track B mechanics). This module starts a new profile as a person does, first run on, and checks what follows from
that, so that it fails if the policy drops `private_browsing`:

- `test_01`: the engine says uBlock Origin may run in private windows, by the policy, with no switch for it in the
  Add-ons page, and the Shell's reading (`NulavioPrivacy.filter()`, `private`) says "policy";
- `test_02`: once a normal window is filtered, a private window is filtered too: the image the default lists block
  by its address (`/adbanners/*`, as `test_engine_slice.py` 08) never reaches the local server, the control image does;
- `test_03`: the first run's welcome shows, under its facts, the line that says uBlock Origin runs in private windows
  too and where it is turned off (`firstrunFilterPrivate`), also when it was drawn before the filter was active and
  does not list it; a welcome drawn once it is active lists the content filter among its facts, with the line.

It needs the network, as a first start does: the policy downloads uBlock Origin from addons.mozilla.org. When it could
not be installed the module is skipped and says so, or fails where the run requires the network
(NULAVIO_REQUIRE_NETWORK=1), as test_content_filter.py does. No pref that guards a protection is written: the fixture
is on 127.0.0.1, which HTTPS-Only leaves alone.
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import harness

UBLOCK = "uBlock0@raymondhill.net"
PRIVACY = 'ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioPrivacy.sys.mjs").NulavioPrivacy'
NEWTAB = "return WebExtensionPolicy.getByID('shell@nulavio.net').getURL('newtab/newtab.html');"

# What the engine says of uBlock Origin and private windows: the add-on manager's state and its permission to switch
# private-window access in the Add-ons page, the running extension's permission, and the policy's entry for it.
ENGINE = f"""
const {{AddonManager}} = ChromeUtils.importESModule("resource://gre/modules/AddonManager.sys.mjs");
const addon = await AddonManager.getAddonByID(args[0]);
if (!addon) return null;
const policy = WebExtensionPolicy.getByID(args[0]);
const settings = Services.policies.getExtensionSettings(args[0]) ?? {{}};
return {{
  active: addon.isActive,
  allowed: policy ? policy.privateBrowsingAllowed : null,
  switch_in_addons: Boolean(addon.permissions & AddonManager.PERM_CAN_CHANGE_PRIVATEBROWSING_ACCESS),
  policy: "private_browsing" in settings ? settings.private_browsing : "absent",
  shell: {PRIVACY}.filter(),
}};
"""
# A private window that has finished starting: its first page loaded, so it cannot replace a navigation after it
# (test_fingerprinting.py, test_08c).
PRIVATE_READY = (
    "return Boolean(window.gBrowserInit && gBrowserInit.delayedStartupFinished)"
    " && gBrowser.selectedBrowser.currentURI?.spec === 'about:privatebrowsing'"
    " && !gBrowser.selectedBrowser.webProgress.isLoadingDocument;"
)
# The fixture page once both images are done (loaded or refused): what each one shows.
IMAGES = """
if (document.readyState !== "complete" || ![...document.images].every(image => image.complete)) return null;
const width = id => document.getElementById(id)?.naturalWidth ?? null;
return {control: width("control"), ad: width("ad")};
"""
# The welcome: the content filter's row among its facts, and the line under them. The line keeps its room while it is
# hidden where the policy grants private windows (`visibility: hidden`, pages.css): shown is not hidden and visible.
WELCOME = """
const welcome = document.getElementById("firstrun-welcome");
if (!welcome || welcome.hidden || welcome.hasAttribute("data-gated")) return null;
const row = document.querySelector("#firstrun-facts [data-fact=filter]");
const note = document.getElementById("firstrun-filter-private");
return {
  row: row ? {level: row.dataset.level, text: row.textContent} : null,
  note: {text: note.textContent, shown: !note.hidden && note.checkVisibility({visibilityProperty: true})},
  line: document.querySelector("#status [data-status=filter]").dataset.level ?? null,
};
"""


def chrome_async(m, body: str, args=()):
    script = (
        "const done = arguments[arguments.length - 1]; const args = Array.from(arguments).slice(0, -1);"
        "(async () => {" + body + "})().then(v => done({ok: v ?? null}), e => done({error: String(e)}));"
    )
    m.set_context("chrome")
    try:
        result = m.execute_async(script, list(args))
    finally:
        m.set_context("content")
    if "error" in result:
        raise AssertionError(result["error"])
    return result["ok"]


@unittest.skipUnless(harness.nulavio_engine(), "uBlock Origin's private-window policy is the Nulavio build's (NULAVIO_ENGINE)")
class FilterPrivateWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = harness.FixtureServer().__enter__()
        cls.session = harness.GeckoProfileSession(name="Pessoal")
        cls.m = cls.session.start(first_run=True)
        cls.main = cls.m.window_handles()[0]
        cls.counter = 0
        # Installed by the policy on this first start: without the network it is not, a skip unless the run requires
        # the network. Installed and never active is a failure.
        if not harness.wait_until(lambda: cls.engine() is not None, timeout=120, interval=1.0):
            cls.tearDownClass()
            message = "uBlock Origin was not installed by the policy in two minutes (no network?)"
            if os.environ.get("NULAVIO_REQUIRE_NETWORK") == "1":
                raise AssertionError(message)
            raise unittest.SkipTest(message)
        if not harness.wait_until(lambda: cls.engine()["active"], timeout=60, interval=1.0):
            state = cls.engine()
            cls.tearDownClass()
            raise AssertionError(f"uBlock Origin is installed and not active: {state}")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.session.cleanup()
        finally:
            cls.server.__exit__(None, None, None)

    @classmethod
    def engine(cls):
        return chrome_async(cls.m, ENGINE, [UBLOCK])

    def load(self) -> tuple[int, int, dict]:
        """Load the fixture with new image addresses, in the current window, and say what reached the server
        (control, ad) and what the page shows, once both images are done."""
        type(self).counter += 1
        n = self.counter
        self.m.navigate(self.server.url(f"/ads-fixture?n={n}"))
        shown = harness.wait_until(lambda: self.m.execute(IMAGES), timeout=20)
        self.assertTrue(shown, "the fixture's images never finished")
        control = harness.wait_until(lambda: self.server.count(f"/assets/control.png?n={n}"), timeout=10)
        return control, self.server.count(f"/adbanners/nulavio-test.png?n={n}"), shown

    def filtered(self) -> bool:
        control, ad, shown = self.load()
        return (control, ad) == (1, 0) and (shown["control"] or 0) > 0 and shown["ad"] == 0

    def test_01_the_policy_runs_it_in_private_windows_with_no_switch_for_it(self):
        state = self.engine()
        self.assertIs(state["policy"], True, f"the build's policy no longer sets private_browsing: {state}")
        self.assertIs(state["allowed"], True, f"the engine did not grant uBlock Origin private windows: {state}")
        self.assertIs(state["switch_in_addons"], False, f"the Add-ons page offers a private-window switch: {state}")
        self.assertEqual(state["shell"]["private"], "policy", state)

    def test_02_a_private_window_is_filtered_as_a_normal_one(self):
        # uBlock Origin loads its lists after a first start: wait until a normal window is filtered, so that what the
        # private window shows is about private windows and not about lists still loading (R91).
        self.assertTrue(harness.wait_until(self.filtered, timeout=120, interval=1.0), f"never filtered: {self.server.hits[-6:]}")
        before = set(self.m.window_handles())
        self.m.chrome("OpenBrowserWindow({ private: true });")
        self.assertTrue(harness.wait_until(lambda: len(set(self.m.window_handles()) - before) == 1, 20))
        private = next(iter(set(self.m.window_handles()) - before))
        self.m.switch_to(private)
        try:
            self.assertTrue(harness.wait_until(lambda: self.m.chrome(PRIVATE_READY), 20), "the private window never started")
            self.assertTrue(self.m.chrome("return PrivateBrowsingUtils.isWindowPrivate(window);"))
            control, ad, shown = self.load()
            self.assertEqual(control, 1, f"the control image never reached the server: {self.server.hits[-6:]}")
            self.assertEqual(ad, 0, "uBlock Origin did not filter the private window: the blocked image reached the server")
            self.assertEqual(shown["ad"], 0, shown)
            self.assertGreater(shown["control"], 0, shown)
        finally:
            self.m.chrome("window.close();")
            self.m.switch_to(self.main)

    def test_03_the_welcome_says_it_runs_in_private_windows_too(self):
        self.m.navigate(self.m.chrome(NEWTAB))
        said = self.m.execute("return browser.i18n.getMessage('firstrunFilterPrivate');")
        self.assertTrue(said)
        # Shown under the welcome's facts once the line says uBlock Origin is active, also when the welcome was drawn
        # before that and does not list the filter's row (test_filter_status, LATE); it may still be loading (#898).
        welcome = harness.wait_until(lambda: (lambda w: w if w and w["line"] == "ok" else None)(self.m.execute(WELCOME)), 120)
        self.assertTrue(welcome, self.m.execute(WELCOME))
        self.assertEqual(welcome["note"], {"text": said, "shown": True}, welcome)
        if welcome["row"] is None:  # drawn while the filter still loaded: a new tab draws it again, now with the row
            self.m.navigate(self.m.chrome(NEWTAB))
            welcome = harness.wait_until(lambda: self.m.execute(WELCOME), 20)
        self.assertEqual(welcome["row"] and welcome["row"]["level"], "ok", welcome)
        self.assertEqual(welcome["note"], {"text": said, "shown": True}, welcome)


if __name__ == "__main__":
    unittest.main()
