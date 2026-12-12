"""The parameters Nulavio adds to the engine's clean links (#158, docs/research/clean-links.md).

"Copy Clean Link to Highlight" on a local page whose address carries every
parameter of `privacy.query_stripping.strip_list` and the page's own `id=7`:
the link keeps `id=7` and drops the rest. The same address opened directly
still shows the page, and the request carries only `id=7`: Strict mode's query
stripping takes them off a navigation too. Runs on the Nulavio build, with its own defaults.

That navigation stripping is why test_02 does not open the address with every parameter: the engine strips one opened
from outside the site (Marionette's navigation is such a load), so the page would carry only `id=7` and its menu
would have nothing to clean. It opens `?id=7` and puts the full address on the page with `history.replaceState`,
as a link within the site keeps it (#1371).
"""

from __future__ import annotations

import re
import sys
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import harness

BASELINE = Path(__file__).resolve().parents[2] / "browser" / "config" / "prefs" / "baseline.js"
ADDED = re.search(r'"privacy\.query_stripping\.strip_list", "([^"]*)"', BASELINE.read_text(encoding="utf-8")).group(1).split()

# The clean item, and for a failure's message the other copy item (both stay disabled when no text directive was
# built) and the address the tab has loaded.
MENU = """
const item = document.getElementById("context-copy-clean-link-to-highlight");
const copy = document.getElementById("context-copy-link-to-highlight");
return { open: document.getElementById("contentAreaContextMenu").state === "open",
         shown: item ? !item.hidden : false, disabled: item ? item.disabled : true,
         copy: copy ? { shown: !copy.hidden, disabled: copy.disabled } : null,
         address: gBrowser.selectedBrowser.currentURI.spec };
"""

LOADED = "return gBrowser.selectedBrowser.currentURI.spec;"

# The engine reads its query-stripping lists a moment after start-up, from the prefs and from Remote Settings, and
# hands them to the stripper on their own. The navigation list (STRIP_LIST): until it holds the parameters, a
# navigation keeps them; once it does, one from outside the site loses them.
STRIP_LIST = """
const stripper = Cc["@mozilla.org/url-query-string-stripper;1"].getService(Ci.nsIURLQueryStringStripper);
return stripper.testGetStripList();
"""
# The strip-on-share list (CAN_CLEAN), on the address the tab has loaded: a page menu opened before it can clean that
# address keeps its clean-link item disabled for as long as it is open.
CAN_CLEAN = """
const stripper = Cc["@mozilla.org/url-query-string-stripper;1"].getService(Ci.nsIURLQueryStringStripper);
try { return stripper.canStripForShare(gBrowser.selectedBrowser.currentURI); } catch (e) { return false; }
"""

CLIPBOARD = """
const trans = Cc["@mozilla.org/widget/transferable;1"].createInstance(Ci.nsITransferable);
trans.init(null);
trans.addDataFlavor("text/plain");
Services.clipboard.getData(trans, Ci.nsIClipboard.kGlobalClipboard, null);
const data = {};
try { trans.getTransferData("text/plain", data); } catch (e) { return null; }
return data.value.QueryInterface(Ci.nsISupportsString).data;
"""


@unittest.skipUnless(harness.nulavio_engine(), "the Nulavio build's defaults (NULAVIO_ENGINE)")
class CleanLinksTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = harness.FixtureServer().__enter__()
        cls.session = harness.GeckoProfileSession(name="Pessoal")
        cls.m = cls.session.start()
        query = urllib.parse.urlencode([("id", "7"), *((name, f"t{i}") for i, name in enumerate(ADDED))])
        cls.page = cls.server.url(f"/highlight?{query}")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.session.cleanup()
        finally:
            cls.server.__exit__(None, None, None)

    def strip_list_read(self) -> None:
        """Wait until the engine's navigation stripping holds every added parameter, so that whether a navigation
        keeps them never depends on how soon the lists arrive."""
        wanted = {name.lower() for name in ADDED}
        harness.wait_until(lambda: wanted <= set(self.m.chrome(STRIP_LIST).split()), 30)
        held = self.m.chrome(STRIP_LIST)
        self.assertLessEqual(wanted, set(held.split()), f"the engine's query stripping never held the list: {held!r}")

    def test_01_the_build_has_the_list(self):
        value = self.m.chrome("return Services.prefs.getStringPref('privacy.query_stripping.strip_list', '');")
        self.assertEqual(value.split(), ADDED)

    def test_02_a_clean_link_drops_each_added_parameter_and_keeps_the_pages_own(self):
        self.strip_list_read()
        # Opened directly, the address loses the added parameters once the lists are in (test_03 shows the stripping
        # later in the run), and the clean item then stays disabled with nothing to clean. That is most likely how a
        # 160.0-0.6 release run and the #1371 rehearsal ended with the item disabled, though not shown: their logs
        # would read the same if no text directive had been built, which leaves both copy items disabled. MENU now
        # reports the copy item and the loaded address, which tell the two apart. #381's wait for the lists checked
        # the address asked for, not the one loaded, so it could not tell. The page's own address goes through the
        # stripper untouched; the full one is then put on it within the site, where no stripping applies.
        self.m.navigate(self.server.url("/highlight?id=7"))
        self.m.execute("history.replaceState(null, '', arguments[0]);", [self.page])
        harness.wait_until(lambda: self.m.chrome(LOADED) == self.page, 10)
        self.assertEqual(self.m.chrome(LOADED), self.page)
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(CAN_CLEAN), 30), "the engine never read its clean-link lists")
        self.m.chrome("Services.clipboard.emptyClipboard(Ci.nsIClipboard.kGlobalClipboard);")
        self.m.execute(
            "const r = document.createRange(); r.selectNodeContents(document.getElementById('target'));"
            "getSelection().removeAllRanges(); getSelection().addRange(r);"
            "document.getElementById('target').scrollIntoView({block: 'center'});"
        )
        self.m.context_click("#target")
        try:
            usable = lambda state: state["open"] and state["shown"] and not state["disabled"]  # noqa: E731
            ready = harness.wait_until(lambda: usable(self.m.chrome(MENU)), 10)
            self.assertTrue(ready, self.m.chrome(MENU))
            self.m.chrome(
                "document.getElementById('contentAreaContextMenu')"
                ".activateItem(document.getElementById('context-copy-clean-link-to-highlight'));"
            )
            copied = harness.wait_until(lambda: self.m.chrome(CLIPBOARD) or None, 10)
        finally:
            self.m.chrome("document.getElementById('contentAreaContextMenu').hidePopup();")
        self.assertTrue(copied, "nothing reached the clipboard")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(copied).query)
        self.assertEqual(query, {"id": ["7"]}, copied)

    def test_03_the_address_with_them_still_opens_the_same_page(self):
        self.strip_list_read()  # or the navigation could run before the engine strips anything
        before = len(self.server.hits)  # test_02 asks for /highlight?id=7 itself: only this navigation's request counts
        self.m.navigate(self.page)
        self.assertEqual(self.m.title(), "highlight")
        self.assertIn("frase sem igual", self.m.execute("return document.getElementById('target').textContent;"))
        # What reached the server: the page's own parameter, and none of the added ones. Strict mode's query
        # stripping (qps) takes them off the navigation too, as docs/research/clean-links.md says.
        asked = [hit for hit in self.server.hits[before:] if hit.startswith("/highlight?")][-1]
        print(f"asked: {asked}", file=sys.stderr)
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlsplit(asked).query), {"id": ["7"]}, asked)


if __name__ == "__main__":
    unittest.main()
