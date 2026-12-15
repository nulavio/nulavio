"""Nulavio Search (docs/adr/0002-nulavio-search.md).

What typing in the address bar sends, measured on the real engine: every HTTP
request the browser starts is recorded (``http-on-modify-request``) while
keys are typed into the address bar with real key events. A local fixture
engine is the positive control: it receives suggestion requests only after
the user opts in for it, which proves the measurement sees them.

Track A (distribution Firefox + launcher) gets the seed prefs only, so only
the "nothing is sent" tests run there; the per-provider consent, the curated
providers, the private default and the settings page need the Nulavio build.
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import harness
import settings_page
from nulavio_launcher.vault import sodium, storage


MODULE = 'ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioSearch.sys.mjs").NulavioSearch'
NET_START = """
const seen = [];
const observer = { observe(subject) {
  try { seen.push(subject.QueryInterface(Ci.nsIChannel).URI.spec); } catch (e) {}
} };
Services.obs.addObserver(observer, "http-on-modify-request");
window.nulavioTestNet = { seen, observer };
"""
NET_STOP = """
const net = window.nulavioTestNet;
Services.obs.removeObserver(net.observer, "http-on-modify-request");
delete window.nulavioTestNet;
return net.seen;
"""
ENTER = "\n"
TYPE_JS = """
const [text, select] = arguments;
if (select) {
  gURLBar.select();
}
const tip = Cc["@mozilla.org/text-input-processor;1"].createInstance(Ci.nsITextInputProcessor);
if (!tip.beginInputTransactionForTests(window)) {
  throw new Error("could not start an input transaction");
}
for (const ch of text) {
  const event = ch === "\\n"
    ? new KeyboardEvent("", {key: "Enter", code: "Enter", keyCode: 13})
    : new KeyboardEvent("", {key: ch});
  tip.keydown(event);
  tip.keyup(event);
}
"""
SEARCH_HOSTS = (
    "google.com",
    "bing.com",
    "duckduckgo.com",
    "search.brave.com",
    "mojeek.com",
    "perplexity.ai",
    "wikipedia.org",
    "kagi.com",
    "kagisuggest.com",
    "ecosia.org",
    "qwant.com",
    "startpage.com",
    "mercadolivre.com.br",
)


def chrome_async(m, body: str, args=()):
    """Run privileged async JS; returns {"ok": value} or {"error": code}."""
    script = (
        "const done = arguments[arguments.length - 1]; const args = Array.from(arguments).slice(0, -1);"
        "(async () => {" + body + "})().then(v => done({ok: v ?? null}), e => done({error: e?.code ?? String(e)}));"
    )
    m.set_context("chrome")
    try:
        return m.execute_async(script, list(args))
    finally:
        m.set_context("content")


@unittest.skipUnless(harness.engine_available(), "no supported Gecko engine installed")
class SearchPrivacyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = harness.FixtureServer().__enter__()
        cls.session = harness.Session(profile="search")
        cls.m = cls.session.start()
        cls.nulavio = harness.nulavio_engine() is not None
        if cls.nulavio:
            # The Shell migrates search after first paint; wait for it.
            harness.wait_until(lambda: cls.pref("nulavio.search.migration", 0) == 1, timeout=30)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.session.cleanup()
        finally:
            cls.server.__exit__(None, None, None)

    # -- helpers -----------------------------------------------------------

    @classmethod
    def pref(cls, name, default=None):
        return cls.m.chrome(
            "const [n, d] = arguments; const t = Services.prefs.getPrefType(n);"
            "return t === 128 ? Services.prefs.getBoolPref(n) : t === 64 ? Services.prefs.getIntPref(n)"
            " : t === 32 ? Services.prefs.getStringPref(n) : d;",
            [name, default],
        )

    def search(self, body: str, *args):
        result = chrome_async(self.m, f"const S = {MODULE}; {body}", args)
        if "error" in result:
            raise AssertionError(f"NulavioSearch failed: {result['error']}")
        return result["ok"]

    def search_error(self, body: str, *args) -> str | None:
        return chrome_async(self.m, f"const S = {MODULE}; {body}", args).get("error")

    def type_keys(self, keys: str, select: bool = True) -> None:
        """Type into the address bar with trusted key events (as Firefox's own tests do).

        nsITextInputProcessor dispatches keydown/keypress/keyup to the focused
        field, so the address bar handles them exactly like a user's typing.
        WebDriver's element typing is not used: it refuses the address bar in
        some headless setups ("not reachable by keyboard").
        """
        if select:
            self.focus_urlbar()
        self.m.chrome(TYPE_JS, [keys, select])

    def focus_urlbar(self) -> None:
        # Mozilla's own builds open a first-run modal (Terms of Use) that holds
        # the window's focus; a user closes it before typing, and so do we.
        self.m.chrome("if (window.gDialogBox?.isOpen) { window.gDialogBox.dialog?.close(); }")
        focused = harness.wait_until(lambda: self.m.chrome("gURLBar.focus(); return gURLBar.focused;"), timeout=10)
        self.assertTrue(focused, "the address bar did not take focus")

    def type_in_urlbar(self, text: str, settle: float = 2.0) -> list[str]:
        """Type `text` as a search; return every HTTP request the browser started meanwhile."""
        self.m.chrome("gURLBar.blur();")
        self.m.chrome(NET_START)
        try:
            self.type_keys(text)
            time.sleep(settle)  # remote suggestions time out after 500 ms upstream
            typed = self.m.chrome("return [gURLBar.value, gURLBar.searchMode?.engineName ?? null];")
        finally:
            seen = self.m.chrome(NET_STOP)
            self.m.chrome("gURLBar.searchMode = null; gURLBar.view.close(); gURLBar.handleRevert(); gURLBar.blur();")
        # An alias puts the address bar in that engine's search mode and keeps only the terms.
        expected = text.split(" ", 1)[1] if text.startswith("@") else text
        self.assertEqual(typed[0], expected, "the keys did not land in the address bar as typed")
        if text.startswith("@"):
            self.assertTrue(typed[1], f"{text.split()[0]} did not select its engine")
        return seen

    def assert_nothing_about(self, seen: list[str], marker: str, hosts=SEARCH_HOSTS):
        carrying = [u for u in seen if marker in u]
        self.assertEqual(carrying, [], "typed text left the browser")

        def host(url: str) -> str:
            return (urlsplit(url).hostname or "").lower()

        to_search = [u for u in seen if any(host(u) == h or host(u).endswith(f".{h}") for h in hosts)]
        self.assertEqual(to_search, [], "a search provider was contacted while typing")

    # -- tests -------------------------------------------------------------

    def test_01_seed_prefs(self):
        self.assertIs(self.pref("browser.search.suggest.enabled"), False)
        self.assertIs(self.pref("browser.urlbar.suggest.trending"), False)
        self.assertIs(self.pref("browser.search.separatePrivateDefault.enabled"), True)
        self.assertIs(self.pref("browser.search.separatePrivateDefault.featureGate"), True)

    def test_02_typing_and_focus_send_nothing(self):
        seen = self.type_in_urlbar("nvtypedmarker")
        self.assert_nothing_about(seen, "nvtypedmarker")

    def test_03_aliases_send_nothing_while_typing(self):
        for alias in ("@google", "@bing") + (("@ddg", "@brave") if self.nulavio else ()):
            with self.subTest(alias=alias):
                marker = f"nvalias{alias[1:]}marker"
                self.assert_nothing_about(self.type_in_urlbar(f"{alias} {marker}"), marker)

    # -- Nulavio build only --------------------------------------------------

    def require_nulavio(self):
        if not self.nulavio:
            self.skipTest("per-provider consent and curated providers need the Nulavio build")

    def test_04_first_run_defaults_and_providers(self):
        self.require_nulavio()
        state = self.search("return S.state();")
        by_name = {e["name"]: e for e in state["engines"]}
        self.assertTrue(by_name["DuckDuckGo"]["isDefault"])
        self.assertTrue(by_name["DuckDuckGo"]["isDefaultPrivate"])
        self.assertIn("@ddg", by_name["DuckDuckGo"]["aliases"])
        self.assertEqual(by_name["Brave Search"]["alias"], "@brave")
        self.assertEqual(by_name["Mojeek"]["alias"], "@mojeek")
        self.assertNotIn("Kagi", by_name, "Kagi is added only on request")
        self.assertFalse(any(e["name"].startswith("SearXNG") for e in state["engines"]), "no public SearXNG instance")
        self.assertFalse(any(e["suggestOptIn"] for e in state["engines"]))
        self.assertEqual(self.pref("nulavio.search.suggest.optin", ""), "")
        submissions = self.search(
            "const {SearchService} = ChromeUtils.importESModule('moz-src:///toolkit/components/search/SearchService.sys.mjs');"
            "const out = {}; for (const a of ['@ddg', '@brave', '@mojeek']) {"
            " out[a] = (await SearchService.getEngineByAlias(a)).getSubmission('nulavio').uri.host; } return out;"
        )
        self.assertEqual(submissions, {"@ddg": "duckduckgo.com", "@brave": "search.brave.com", "@mojeek": "www.mojeek.com"})

    def test_05_consent_is_per_provider(self):
        """Positive control: a local engine gets typed text only after opting in, and only it."""
        self.require_nulavio()
        fixture = self.search(
            "return S.addCustom({name: 'Fixture', url: args[0], suggestUrl: args[1], alias: '@fixture'});",
            self.server.url("/search?q=%s"),
            self.server.url("/suggest?q=%s"),
        )
        previous = self.search("return (await S.list()).find(e => e.isDefault).id;")
        self.search("await S.setDefault(args[0]);", fixture)
        try:
            seen = self.type_in_urlbar("nvbeforeoptin")
            self.assertEqual(self.server.requests_to("/suggest"), [], "suggestions without consent")
            self.assert_nothing_about(seen, "nvbeforeoptin", hosts=SEARCH_HOSTS)

            self.search("await S.setSuggestOptIn(args[0], true);", fixture)
            self.assertIs(self.pref("browser.search.suggest.enabled"), True)
            self.type_in_urlbar("nvafteroptin")
            hits = self.server.requests_to("/suggest")
            self.assertTrue(any("nvafteroptin" in h for h in hits), f"positive control failed: {hits}")

            # Consent for one engine does not cover the others, even through an alias.
            self.assert_nothing_about(self.type_in_urlbar("@brave nvotherengine"), "nvotherengine")
            self.assert_nothing_about(self.type_in_urlbar("@google nvotherengine2"), "nvotherengine2")

            self.search("await S.setSuggestOptIn(args[0], false);", fixture)
            self.assertIs(self.pref("browser.search.suggest.enabled"), False)
            before = len(self.server.requests_to("/suggest"))
            self.type_in_urlbar("nvafteroptout")
            self.assertEqual(len(self.server.requests_to("/suggest")), before, "suggestions after opting out")
        finally:
            self.search("await S.setDefault(args[0]);", previous)
            self.search("await S.remove(args[0]);", fixture)

    def test_05b_text_after_the_assistant_keyword_never_reaches_suggestions(self):
        """UX5-H gate: with remote suggestions allowed for the default engine, what follows "@ia" (the
        Nulavio Assistant's keyword) never reaches a suggestion service or any other request. The engine
        skips suggestions for "@" text that names no engine (bug 1551049); this pins it. The same setup
        does send ordinary typing, which proves the measurement sees it.

        #663: nor once an engine is given "@ia" as its alias, which would make "@ia" name that engine. Nulavio
        Search refuses it, and the engine's own dialogs, which write the alias themselves (as here), lose it at once."""
        self.require_nulavio()
        fixture = self.search(
            "return S.addCustom({name: 'Fixture', url: args[0], suggestUrl: args[1], alias: '@fixture'});",
            self.server.url("/search?q=%s"),
            self.server.url("/suggest?q=%s"),
        )
        previous = self.search("return (await S.list()).find(e => e.isDefault).id;")
        self.search("await S.setDefault(args[0]);", fixture)
        self.search("await S.setSuggestOptIn(args[0], true);", fixture)
        try:
            self.m.chrome("gURLBar.blur();")
            self.m.chrome(NET_START)
            try:
                self.type_keys("@ia nvassistantsecret")
                time.sleep(2.0)
                typed = self.m.chrome("return gURLBar.value;")
            finally:
                seen = self.m.chrome(NET_STOP)
                self.m.chrome("gURLBar.view.close(); gURLBar.handleRevert(); gURLBar.blur();")
            self.assertEqual(typed, "@ia nvassistantsecret")
            self.assertFalse([h for h in self.server.requests_to("/suggest") if "nvassistantsecret" in h])
            self.assert_nothing_about(seen, "nvassistantsecret")
            # #663: the same engine, with its consent, given the assistant's keyword.
            self.assertEqual(self.search_error("return S.setAlias(args[0], 'ia');", fixture), "alias-reserved")
            self.search(
                "const {SearchService} = ChromeUtils.importESModule("
                "'moz-src:///toolkit/components/search/SearchService.sys.mjs');"
                "SearchService.getEngineById(args[0]).alias = '@IA'; return true;",
                fixture,
            )
            alias_now = "return (await S.list()).find(e => e.id === args[0]).alias;"
            self.assertTrue(harness.wait_until(lambda: self.search(alias_now, fixture) == "", 10), "the engine kept @ia")
            # Each by name, with its host and provider key, for Settings to name it with its host (#828).
            released = self.search("return S.releasedAliases();")
            self.assertEqual([(e["name"], e["provider"]) for e in released], [("Fixture", None)])
            self.assertTrue(released[0]["host"], released)
            self.m.chrome(NET_START)
            try:
                self.type_keys("@ia nvcollisionsecret")
                time.sleep(2.0)
                typed = self.m.chrome("return gURLBar.value;")
            finally:
                seen = self.m.chrome(NET_STOP)
                self.m.chrome("gURLBar.view.close(); gURLBar.handleRevert(); gURLBar.blur();")
            self.assertEqual(typed, "@ia nvcollisionsecret")
            self.assertFalse([h for h in self.server.requests_to("/suggest") if "nvcollisionsecret" in h])
            self.assert_nothing_about(seen, "nvcollisionsecret")
            self.type_in_urlbar("nvcontrolafteria")  # the positive control, with the same consent
            self.assertTrue(any("nvcontrolafteria" in h for h in self.server.requests_to("/suggest")))
        finally:
            self.search("await S.setSuggestOptIn(args[0], false);", fixture)
            self.search("await S.setDefault(args[0]);", previous)
            self.search("await S.remove(args[0]);", fixture)

    def test_05c_a_hand_added_plain_http_engine_sends_nothing_in_the_clear(self):
        """Issue #112: the engine's own "add search engine" dialog takes a plain-http address (it calls the search
        service's addUserEngine, as here), and Nulavio's old form, which refused one, is gone. What stands in the way
        is HTTPS-Only, on by default: the suggestion request is upgraded and the search stops at the engine's warning,
        so nothing typed reaches the http server. With the exception the person makes on that warning the search
        goes on in the clear, and what is typed while typing still does not."""
        self.require_nulavio()
        host = "nulavio-plain.test"  # not this computer by name: HTTPS-Only leaves loopback addresses alone
        self.m.chrome("Services.prefs.setStringPref('network.dns.localDomains', arguments[0]);", [host])
        self.addCleanup(self.m.chrome, "Services.prefs.clearUserPref('network.dns.localDomains');")
        base = f"http://{host}:{self.server.port}"
        added = self.search(
            'const { SearchService } = ChromeUtils.importESModule("moz-src:///toolkit/components/search/SearchService.sys.mjs");'
            'const engine = await SearchService.addUserEngine({ name: "Plain", url: args[0], suggestUrl: args[1] });'
            'return { id: engine.id, search: engine.getSubmission("nvplainsearch").uri.spec };',
            f"{base}/search?q={{searchTerms}}",
            f"{base}/suggest?q={{searchTerms}}",
        )
        self.assertEqual(added["search"], f"{base}/search?q=nvplainsearch", "the engine keeps the address as given")
        previous = self.search("return (await S.list()).find(e => e.isDefault).id;")
        self.search("await S.setDefault(args[0]);", added["id"])
        self.search("await S.setSuggestOptIn(args[0], true);", added["id"])
        try:
            self.assertTrue(self.pref("dom.security.https_only_mode"))
            seen = self.type_in_urlbar("nvplainsuggest")
            self.assertIn(f"https://{host}:{self.server.port}/suggest?q=nvplainsuggest", seen, "the request was not upgraded")
            self.m.chrome("openTrustedLinkIn(arguments[0], 'current');", [added["search"]])
            shown = "return gBrowser.selectedBrowser.documentURI?.spec.startsWith('about:httpsonlyerror') ?? false;"
            self.assertTrue(harness.wait_until(lambda: self.m.chrome(shown), 20), "the search did not stop at the warning")
            self.assertEqual([hit for hit in self.server.hits if "nvplain" in hit], [], "typed text reached the http server")
            # After the person goes on from that warning ("continue to HTTP site"), the engine keeps an exception for
            # that one site. It is for pages: what is typed still goes out upgraded, as the browser's own request,
            # and nothing reaches the server while typing. The search itself, once sent, goes in the clear, as the
            # person agreed on the warning; it is also the control that this server records what comes in the clear.
            # HTTPS-Only itself stays on throughout.
            exception = (
                "const p = Services.scriptSecurityManager.createContentPrincipalFromOrigin(arguments[0]);"
                " const type = 'https-only-load-insecure';"
                " if (arguments[1]) { Services.perms.addFromPrincipal(p, type, Ci.nsIPermissionManager.ALLOW_ACTION); }"
                " else { Services.perms.removeFromPrincipal(p, type); }"
            )
            self.m.chrome(exception, [base, True])
            try:
                seen = self.type_in_urlbar("nvplainexcepted")
                self.assertIn(f"https://{host}:{self.server.port}/suggest?q=nvplainexcepted", seen, "no longer upgraded")
                self.assertEqual([hit for hit in self.server.hits if "nvplain" in hit], [], "typed text reached the http server")
                self.m.chrome("openTrustedLinkIn(arguments[0], 'current');", [added["search"]])
                in_the_clear = lambda: any("nvplainsearch" in hit for hit in self.server.requests_to("/search"))  # noqa: E731
                self.assertTrue(harness.wait_until(in_the_clear, 20), "the search did not go on to the http site")
                self.assertEqual([hit for hit in self.server.requests_to("/suggest") if "nvplain" in hit], [])
                self.assertTrue(self.pref("dom.security.https_only_mode"))
            finally:
                self.m.chrome(exception, [base, False])
        finally:
            self.m.navigate("about:blank")
            self.search("await S.setSuggestOptIn(args[0], false);", added["id"])
            self.search("await S.setDefault(args[0]);", previous)
            self.search("await S.remove(args[0]);", added["id"])

    def test_05d_the_engines_own_dialog_takes_a_plain_http_address(self):
        """Issue #112, the dialog itself: "Adicionar mecanismo de pesquisa", opened as its button opens it, takes
        a plain-http search address and suggestion address with no word said, and the engine keeps them as given.
        What then happens to what is typed is 05c."""
        self.require_nulavio()
        settings_page.open_pane(self.m, "search")
        doc = (
            settings_page.DOC + "const dialog = w.gSubDialog._topDialog; const f = dialog?._frame;"
            "const dd = f?.contentDocument?.readyState === 'complete' ? f.contentDocument : null;"
        )
        self.m.chrome(
            settings_page.DOC + "w.gSubDialog.open('chrome://browser/content/search/addEngine.xhtml',"
            " { features: 'resizable=no, modal=yes' }, { mode: 'NEW' });"
        )
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(doc + "return Boolean(dd?.getElementById('engineUrl'));"), 15))
        base = "http://nulavio-plain.test"
        fill = (
            doc + "for (const [id, value] of arguments[0]) {"
            " const input = dd.getElementById(id); input.value = value;"
            " input.dispatchEvent(new f.contentWindow.Event('input', { bubbles: true })); }"
        )
        self.m.chrome(
            fill, [[["engineName", "Plain dialog"], ["engineUrl", f"{base}/search?q=%s"], ["suggestUrl", f"{base}/suggest?q=%s"]]]
        )
        state = (
            doc + "return { url: dd.getElementById('engineUrl').validationMessage,"
            " suggest: dd.getElementById('suggestUrl').validationMessage,"
            " errors: [...dd.querySelectorAll('.error-label')].map(e => e.textContent).filter(Boolean),"
            " accept: !dd.querySelector('dialog').getButton('accept').disabled };"
        )
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(state)["accept"], 10), self.m.chrome(state))
        self.assertEqual(self.m.chrome(state), {"url": "", "suggest": "", "errors": [], "accept": True})
        # A scheme other than http(s) is refused by the same check: the field is there and it does validate.
        self.m.chrome(fill, [[["engineUrl", "ftp://nulavio-plain.test/search?q=%s"]]])
        self.assertTrue(harness.wait_until(lambda: not self.m.chrome(state)["accept"], 10), self.m.chrome(state))
        self.m.chrome(fill, [[["engineUrl", f"{base}/search?q=%s"]]])
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(state)["accept"], 10), self.m.chrome(state))
        self.m.chrome(doc + "dd.querySelector('dialog').acceptDialog();")
        engine = (
            'const { SearchService } = ChromeUtils.importESModule("moz-src:///toolkit/components/search/SearchService.sys.mjs");'
            "const e = SearchService.getEngineByName('Plain dialog');"
            "if (!e) return null; const suggest = e.getSubmission('x', 'application/x-suggestions+json');"
            "return { id: e.id, search: e.getSubmission('nvdialog').uri.spec, suggest: suggest?.uri.spec ?? null };"
        )
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(engine), 10))
        added = self.m.chrome(engine)
        try:
            self.assertEqual(added["search"], f"{base}/search?q=nvdialog")
            self.assertEqual(added["suggest"], f"{base}/suggest?q=x")
        finally:
            self.search("await S.remove(args[0]);", added["id"])

    def test_06_alias_search_goes_straight_to_its_engine(self):
        self.require_nulavio()
        fixture = self.search(
            "return S.addCustom({name: 'Fixture Go', url: args[0], alias: '@fixgo'});", self.server.url("/search?q=%s")
        )
        try:
            self.m.chrome(NET_START)
            self.type_keys("@fixgo nvaliassearch")
            # The alias switches the address bar to that engine first; then Enter searches.
            harness.wait_until(lambda: self.m.chrome("return gURLBar.searchMode?.engineName ?? null;") == "Fixture Go", timeout=5)
            self.type_keys(ENTER, select=False)
            harness.wait_until(lambda: self.server.requests_to("/search"), timeout=15)
            seen = self.m.chrome(NET_STOP)
            self.assertTrue(any("q=nvaliassearch" in h for h in self.server.requests_to("/search")))
            elsewhere = [u for u in seen if "nvaliassearch" in u and f"127.0.0.1:{self.server.port}" not in u]
            self.assertEqual(elsewhere, [], "the search went somewhere else too")
        finally:
            self.search("await S.remove(args[0]);", fixture)

    def test_07_private_default_is_independent(self):
        self.require_nulavio()
        brave = self.search("return (await S.list()).find(e => e.alias === '@brave').id;")
        ddg = self.search("return (await S.list()).find(e => e.isDefault).id;")
        self.search("await S.setDefault(args[0], {private: true});", brave)
        try:
            state = self.search("return (await S.list()).map(e => [e.id, e.isDefault, e.isDefaultPrivate]);")
            self.assertIn([ddg, True, False], state)
            self.assertIn([brave, False, True], state)
            engines = self.m.chrome(
                "const {UrlbarSearchUtils} = ChromeUtils.importESModule('moz-src:///browser/components/urlbar/UrlbarSearchUtils.sys.mjs');"
                "return [UrlbarSearchUtils.getDefaultEngine(false).id, UrlbarSearchUtils.getDefaultEngine(true).id];"
            )
            self.assertEqual(engines, [ddg, brave])
        finally:
            self.search("await S.setDefault(args[0], {private: true});", ddg)

    def test_08_validation(self):
        self.require_nulavio()
        cases = {
            "needs-https": "return S.addSearxng({url: 'http://searx.example.org/'});",
            "credentials-in-url": "return S.addSearxng({url: 'https://u:p@searx.example.org/'});",
            "invalid-url": "return S.addSearxng({url: 'not a url'});",
            "missing-terms": "return S.addCustom({name: 'X', url: 'https://example.org/search'});",
            "suggest-other-host": "return S.addCustom({name: 'X', url: 'https://example.org/?q=%s', suggestUrl: 'https://other.example/?q=%s'});",
            "alias-taken": "return S.addCustom({name: 'X', url: 'https://example.org/?q=%s', alias: '@brave'});",
            "alias-reserved": "return S.addCustom({name: 'X', url: 'https://example.org/?q=%s', alias: 'IA'});",
            "invalid-alias": "return S.addCustom({name: 'X', url: 'https://example.org/?q=%s', alias: '@no spaces'});",
            "name-taken": "return S.addCustom({name: 'Mojeek', url: 'https://example.org/?q=%s'});",
            "no-suggestions": "return S.setSuggestOptIn((await S.list()).find(e => e.alias === '@mojeek').id, true);",
        }
        for code, body in cases.items():
            with self.subTest(code=code):
                self.assertEqual(self.search_error(body), code)
        names = [e["name"] for e in self.search("return S.list();")]
        self.assertNotIn("X", names, "a rejected engine was added")

    def test_09_searxng_kagi_add_and_remove(self):
        self.require_nulavio()
        searx = self.search("return S.addSearxng({url: 'https://searx.example.org/search'});")
        engine = self.search(
            "const e = (await S.list()).find(x => x.id === args[0]);"
            "const {SearchService} = ChromeUtils.importESModule('moz-src:///toolkit/components/search/SearchService.sys.mjs');"
            "const raw = SearchService.getEngineById(args[0]);"
            "return {...e, search: raw.getSubmission('q1').uri.spec,"
            " suggest: raw.getSubmission('q1', 'application/x-suggestions+json').uri.spec};",
            searx,
        )
        self.assertEqual(engine["name"], "SearXNG (searx.example.org)")
        self.assertEqual(engine["alias"], "@searx")
        self.assertEqual(engine["search"], "https://searx.example.org/search?q=q1")
        self.assertEqual(engine["suggest"], "https://searx.example.org/autocompleter?q=q1")
        self.assertFalse(engine["suggestOptIn"])

        self.search("await S.setSuggestOptIn(args[0], true);", searx)
        self.assertIn(searx, self.pref("nulavio.search.suggest.optin"))
        self.search("await S.remove(args[0]);", searx)
        self.assertNotIn(searx, [e["id"] for e in self.search("return S.list();")])
        self.assertNotIn(searx, self.pref("nulavio.search.suggest.optin", ""), "consent outlived the engine")
        self.assertIs(self.pref("browser.search.suggest.enabled"), False)

        kagi = self.search("return S.addProvider('kagi');")
        self.assertEqual(self.search("return (await S.list()).find(e => e.id === args[0]).alias;", kagi), "@kagi")
        self.search("await S.remove(args[0]);", kagi)

    def test_10_migration_runs_once_and_keeps_a_choice(self):
        self.require_nulavio()
        bing = "bing"
        ddg = self.search("return (await S.list()).find(e => e.isDefault).id;")
        self.search("await S.setDefault(args[0]);", bing)
        try:
            self.assertEqual(self.search("return S.migrate();"), {"migrated": False})
            self.m.chrome("Services.prefs.clearUserPref('nulavio.search.migration');")
            result = self.search("return S.migrate();")
            self.assertTrue(result["migrated"])
            self.assertFalse(result["defaultChanged"], "migration replaced a default the user chose")
            self.assertEqual(self.search("return (await S.list()).find(e => e.isDefault).id;"), bing)
            names = [e["name"] for e in self.search("return S.list();")]
            self.assertEqual(names.count("Brave Search"), 1, "migration duplicated a provider")
        finally:
            self.search("await S.setDefault(args[0]);", ddg)

    def test_11_upstream_switch_is_consent_for_the_default_only(self):
        self.require_nulavio()
        ddg = self.search("return (await S.list()).find(e => e.isDefault).id;")
        self.m.chrome("Services.prefs.setBoolPref('browser.search.suggest.enabled', true);")
        try:
            harness.wait_until(lambda: ddg in self.pref("nulavio.search.suggest.optin", ""), timeout=5)
            self.assertEqual(self.pref("nulavio.search.suggest.optin"), ddg)
        finally:
            self.search("await S.setSuggestOptIn(args[0], false);", ddg)
        self.assertIs(self.pref("browser.search.suggest.enabled"), False)

    def test_12_settings_page_adds_through_the_ui(self):
        self.require_nulavio()
        # ADR 0011: the engines Nulavio knows how to add are a list in the settings page's own Search pane.
        settings_page.open_pane(self.m, "search")
        each = "moz-box-item.nulavio-search-provider"
        offered = settings_page.wait_rows(self.m, "nulavio-search-providers", len, each)
        self.assertIn("kagi", [row["data"]["provider"] for row in offered])
        self.assertEqual(self.search("return (await S.list()).find(e => e.isDefault).name;"), "DuckDuckGo")
        self.assertGreaterEqual(len(self.search("return S.list();")), 7)

        settings_page.click_row(self.m, "nulavio-search-providers", "kagi", None, each)
        kagi = lambda: [e["id"] for e in self.search("return S.list();") if e["name"].startswith("Kagi")]  # noqa: E731
        self.assertTrue(harness.wait_until(kagi, timeout=10), "Kagi was not added")
        try:
            # It joined the engine's own list, so it is no longer offered here.
            settings_page.wait_rows(
                self.m, "nulavio-search-providers", lambda rows: "kagi" not in [row["data"]["provider"] for row in rows], each
            )
            # The settings page itself must not reach the network.
            loaded = settings_page.DOC + "return w.performance.getEntriesByType('resource').map(e => e.name);"
            external = [name for name in self.m.chrome(loaded) if name.startswith(("http:", "https:", "ws:", "wss:"))]
            self.assertEqual(external, [])
        finally:
            # Removing an engine is the engine's own list in this pane; the service does what its button does.
            for engine in kagi():
                self.search("await S.remove(args[0]);", engine)
        self.assertNotIn("Kagi", [e["name"] for e in self.search("return S.list();")])

    def test_13_an_alias_is_stored_in_one_form(self):
        """Review UX7: an alias is kept as "@pato" however it was typed, and that is what every list shows."""
        self.require_nulavio()
        ddg = self.search("return (await S.list()).find(e => e.name.startsWith('DuckDuckGo')).id;")
        alias = lambda: self.search("return (await S.list()).find(e => e.id === args[0]).alias;", ddg)  # noqa: E731
        before = alias()
        try:
            for typed, stored in (("Pato", "@pato"), ("  @PATO ", "@pato"), (before, before)):
                self.search("await S.setAlias(args[0], args[1]); return true;", ddg, typed or "")
                self.assertEqual(alias() or "", stored or "")
        finally:
            self.search("await S.setAlias(args[0], args[1]); return true;", ddg, before or "")

    def test_14_a_provider_is_chosen_in_one_step_and_nothing_reaches_it_before(self):
        """#151: one call adds the provider when it is missing and makes it the default, for private windows too
        unless asked otherwise, and sends typed text to it only when that is chosen. Choosing contacts nobody."""
        self.require_nulavio()
        before = self.search("return (await S.list()).map(e => [e.id, e.isDefault, e.isDefaultPrivate]);")
        normal = next(e[0] for e in before if e[1])
        private = next(e[0] for e in before if e[2])
        restore = "await S.setDefault(args[0]); await S.setDefault(args[1], {private: true});"
        self.addCleanup(self.search, restore, normal, private)
        self.m.chrome(NET_START)
        try:
            # Listed by name, alphabetically, with the ones that have accounts marked.
            providers = self.search("return (await S.state()).providers.map(p => [p.name, p.account]);")
            self.assertEqual([name for name, _ in providers], sorted(name for name, _ in providers))
            self.assertEqual([name for name, account in providers if account], ["Kagi"])
            # A provider the profile does not have: added, and the default in both kinds of window.
            qwant = self.search("return S.choose({provider: 'qwant'});")
            self.addCleanup(self.search, "await S.remove(args[0]);", qwant)
            listed = self.search("return (await S.list()).find(e => e.id === args[0]);", qwant)
            seen_as = (listed["name"], listed["alias"], listed["isDefault"], listed["isDefaultPrivate"])
            self.assertEqual(seen_as, ("Qwant", "@qwant", True, True))
            self.assertFalse(listed["suggestOptIn"], "choosing a provider is not consent to send it typed text")
            # One the profile has, for normal windows only, with its suggestions: private windows keep theirs.
            mojeek = self.search("return (await S.list()).find(e => e.alias === '@mojeek').id;")
            brave = self.search(
                "return S.choose({provider: 'brave', privateToo: false, suggest: true, suggestHost: 'search.brave.com'});"
            )
            now = self.search("return (await S.list()).map(e => [e.id, e.isDefault, e.isDefaultPrivate, e.suggestOptIn]);")
            self.assertIn([brave, True, False, True], now)
            self.assertIn([qwant, False, True, False], now)
            self.assertTrue(self.pref("browser.search.suggest.enabled"))
            # Chosen again without suggestions: the consent is taken back, and the engine's own switch with it.
            self.search("return S.choose({id: args[0], privateToo: false, suggest: false});", brave)
            self.assertEqual(self.pref("nulavio.search.suggest.optin", ""), "")
            self.assertIs(self.pref("browser.search.suggest.enabled"), False)
            # An engine of the person's own (a SearXNG instance), chosen by its id.
            searx = self.search("return S.addSearxng({url: 'https://searx.example.org/'});")
            self.addCleanup(self.search, "await S.remove(args[0]);", searx)
            self.assertEqual(self.search("return S.choose({id: args[0]});", searx), searx)
            both = self.search("return (await S.list()).map(e => [e.id, e.isDefault, e.isDefaultPrivate]);")
            self.assertIn([searx, True, True], both)
            # Refused: no target, two targets, an unknown provider, suggestions from one that has none.
            for body, code in (
                ("return S.choose({});", "invalid-search-choice"),
                ("return S.choose({provider: 'brave', id: args[0]});", "invalid-search-choice"),
                ("return S.choose({provider: 'nope'});", "unknown-provider"),
                ("return S.choose({id: args[1], suggest: true});", "no-suggestions"),
                ("return S.choose({provider: 'brave', suggest: 'yes'});", "invalid-search-choice"),
            ):
                with self.subTest(code=code, body=body):
                    self.assertEqual(self.search_error(body, searx, mojeek), code)
        finally:
            seen = self.m.chrome(NET_STOP)
        self.assert_nothing_about(seen, "\u0000", hosts=(*SEARCH_HOSTS, "searx.example.org"))

    def test_14b_a_curated_provider_is_known_by_its_addresses_not_its_name(self):
        """An engine of the person's that has a curated provider's name but other addresses is its own engine: never
        listed, added or chosen as that provider. Consent to suggestions is given for the host that was shown, and a
        choice that names another host changes nothing."""
        self.require_nulavio()
        before = self.search("return (await S.list()).map(e => [e.id, e.isDefault, e.isDefaultPrivate]);")
        normal = next(e[0] for e in before if e[1])
        private = next(e[0] for e in before if e[2])
        restore = "await S.setDefault(args[0]); await S.setDefault(args[1], {private: true});"
        self.addCleanup(self.search, restore, normal, private)
        own = self.search(
            "return S.addCustom({name: 'Ecosia', url: 'https://other.example/?q=%s', suggestUrl: 'https://other.example/s?q=%s'});"
        )
        removed = []
        self.addCleanup(lambda: removed or self.search("await S.remove(args[0]);", own))
        listed = self.search("return (await S.list()).find(e => e.id === args[0]);", own)
        self.assertIsNone(listed["provider"], "an engine with a curated provider's name and other addresses is that provider")
        self.assertEqual(listed["suggestHost"], "other.example")
        for body in ("return S.choose({provider: 'ecosia', privateToo: false});", "return S.addProvider('ecosia');"):
            with self.subTest(body=body):
                self.assertEqual(self.search_error(body), "provider-name-taken")
        # Suggestions are allowed only for the host the person was shown, and only when one was shown.
        for body, code in (
            ("return S.choose({id: args[0], suggest: true, suggestHost: 'ac.ecosia.org'});", "suggest-host-changed"),
            ("return S.choose({id: args[0], suggest: true});", "invalid-search-choice"),
        ):
            with self.subTest(code=code):
                self.assertEqual(self.search_error(body, own), code)
        now = self.search("return (await S.list()).map(e => [e.id, e.isDefault, e.isDefaultPrivate]);")
        self.assertEqual([e[0] for e in now if e[1]], [normal], "a refused choice changed the default")
        self.assertEqual([e[0] for e in now if e[2]], [private], "a refused choice changed the private default")
        self.assertNotIn(own, self.pref("nulavio.search.suggest.optin", ""))
        chosen = self.search("return S.choose({id: args[0], suggest: true, suggestHost: 'other.example'});", own)
        self.assertEqual(chosen, own)
        self.assertIn(own, self.pref("nulavio.search.suggest.optin", ""))
        self.search("await S.setSuggestOptIn(args[0], false);", own)
        self.search(restore, normal, private)
        # Once that engine is gone, the provider is added with its own addresses and listed as that provider.
        self.search("await S.remove(args[0]);", own)
        removed.append(own)
        ecosia = self.search("return S.addProvider('ecosia');")
        self.addCleanup(self.search, "await S.remove(args[0]);", ecosia)
        listed = self.search("return (await S.list()).find(e => e.id === args[0]);", ecosia)
        self.assertEqual((listed["provider"], listed["suggestHost"]), ("ecosia", "ac.ecosia.org"))

    def test_15_signed_in_is_read_from_the_session_cookies_name_and_survives_a_restart(self):
        """#151: whether the profile is signed in to a provider with accounts is the presence of its session cookie
        (Kagi: kagi_session), never its value. A cookie of another name does not count, and a sign-in kept by the
        profile is still there after a restart. Stand-in cookies: the tests never sign in anywhere. A profile of the
        engine's own (the launcher's guard refuses to start this class's profile again, with the harness's
        automation preferences in it)."""
        self.require_nulavio()
        session = harness.GeckoProfileSession(name="Conta")
        self.addCleanup(session.cleanup)
        m = session.start()

        def run(body: str, *args):
            result = chrome_async(m, f"const S = {MODULE}; {body}", args)
            self.assertNotIn("error", result, result)
            return result["ok"]

        add = (
            "Services.cookies.add('kagi.com', '/', args[0], 'stand-in', true, true, false, Date.now() + 86400000, {},"
            " Ci.nsICookie.SAMESITE_LAX, Ci.nsICookie.SCHEME_HTTPS); return true;"
        )
        signed = "return S.accounts().kagi;"
        self.assertEqual(run(signed), {"signedIn": False, "signIn": "https://kagi.com/signin", "host": "kagi.com"})
        run(add, "kagi_search")  # Kagi's CSRF cookie, set before signing in
        self.assertFalse(run(signed)["signedIn"])
        run(add, "kagi_session")
        self.assertTrue(run(signed)["signedIn"])
        self.assertNotIn("accounts", run("return S.state();"), "the experiment's state carries nothing read from cookies")
        m = session.restart()
        self.assertTrue(harness.wait_until(lambda: run(signed)["signedIn"], 15), run(signed))

    def test_16_a_choice_left_by_another_profile_is_applied_once_at_start(self):
        """#151: another profile's Shell leaves a choice in this profile's folder; this profile applies it at its start
        (here: called as its first start does) and deletes the file. Only a provider Nulavio offers by name can be
        named, never with suggestion consent; any other file is deleted and changes nothing."""
        self.require_nulavio()
        before = self.search("return (await S.list()).map(e => [e.id, e.isDefault, e.isDefaultPrivate]);")
        normal = next(e[0] for e in before if e[1])
        private = next(e[0] for e in before if e[2])
        restore = "await S.setDefault(args[0]); await S.setDefault(args[1], {private: true});"
        self.addCleanup(self.search, restore, normal, private)
        leave = (
            "const path = PathUtils.join(PathUtils.profileDir, 'nulavio-search-choice.json');"
            "await IOUtils.writeUTF8(path, args[0]); return path;"
        )
        exists = "return IOUtils.exists(PathUtils.join(PathUtils.profileDir, 'nulavio-search-choice.json'));"
        mojeek = self.search("return (await S.list()).find(e => e.alias === '@mojeek').id;")
        self.search(leave, '{"provider": "mojeek", "privateToo": false}')
        self.assertEqual(self.search("return S.applyPending();"), mojeek)
        self.assertFalse(self.search(exists), "the file was left to be applied again")
        now = self.search("return (await S.list()).find(e => e.id === args[0]);", mojeek)
        self.assertEqual((now["isDefault"], now["isDefaultPrivate"], now["suggestOptIn"]), (True, False, False))
        self.assertIsNone(self.search("return S.applyPending();"), "nothing left: nothing applied")
        for bad in (
            '{"provider": "nope"}',
            '{"searxng": "https://searx.example.org/"}',  # only a provider Nulavio offers by name
            '{"engine": "google"}',
            '{"provider": "brave", "privateToo": "yes"}',
            "not json",
            '{"provider": "brave", "engine": "x"}',
            '{"provider": "brave", "suggest": true}',  # consent is never given by a file: one asking for it is refused whole
        ):
            with self.subTest(bad=bad):
                self.search(leave, bad)
                self.assertIsNone(self.search("return S.applyPending();"))
                self.assertFalse(self.search(exists))
                self.assertTrue(self.search("return (await S.list()).find(e => e.id === args[0]).isDefault;", mojeek))

    def test_17_a_session_never_goes_in_a_search_address(self):
        """#152 (ADR 0002, amendment of 2026-11-16): a search template that carries a session is refused, Kagi's
        Session Link first; the parameter's name decides, in the query or the fragment, whatever its case."""
        self.require_nulavio()
        refused = (
            "https://kagi.com/search?token=abc.def&q=%s",
            "https://kagi.com/search?q={searchTerms}&Token=abc",
            "https://example.org/?q=%s#session=abc",
            "https://example.org/?q=%s&access_token=abc",
            "https://example.org/?q=%s&sessionid=abc",
        )
        for url in refused:
            with self.subTest(url=url):
                self.assertEqual(
                    self.search_error("return S.addCustom({name: 'Com sessão', url: args[0]});", url), "session-in-template"
                )
        self.assertNotIn("Com sessão", [e["name"] for e in self.search("return S.list();")])
        # A parameter that only looks alike is not a session.
        kept = self.search("return S.addCustom({name: 'Sem sessão', url: 'https://example.org/?q=%s&tokens=1&lang=pt'});")
        self.search("await S.remove(args[0]);", kept)

    def test_18_a_search_from_a_private_window_carries_no_cookie_of_the_normal_session(self):
        """#152: an engine's cookie in the normal session (a stand-in for a provider's sign-in) goes with a search
        from a normal window and never with one from a private window."""
        self.require_nulavio()
        engine = self.search(
            "return S.addCustom({name: 'Fixture com conta', url: args[0]});", self.server.url("/search-cookie?q=%s")
        )
        self.addCleanup(self.search, "await S.remove(args[0]);", engine)
        self.m.chrome(
            "Services.cookies.add('127.0.0.1', '/', 'sid', 'normal-session', false, false, false, Date.now() + 86400000, {},"
            " Ci.nsICookie.SAMESITE_LAX, Ci.nsICookie.SCHEME_HTTP); return true;"
        )
        self.addCleanup(self.m.chrome, "Services.cookies.removeCookiesFromExactHost('127.0.0.1', '{}');")
        search = (
            "const { SearchService } = ChromeUtils.importESModule('moz-src:///toolkit/components/search/SearchService.sys.mjs');"
            "const url = SearchService.getEngineById(arguments[0]).getSubmission(arguments[1]).uri.spec;"
            "const win = arguments[2] ? [...Services.wm.getEnumerator('navigator:browser')].find(w =>"
            " PrivateBrowsingUtils.isWindowPrivate(w)) : window;"
            "win.openTrustedLinkIn(url, 'tab'); return url;"
        )
        self.m.chrome(search, [engine, "normal", False])
        self.assertTrue(harness.wait_until(lambda: self.server.requests_to("/search-cookie"), 15))
        self.assertEqual(self.server.cookies["/search-cookie"], "sid=normal-session", "the positive control: a normal search")
        self.m.chrome("gBrowser.removeTab(gBrowser.selectedTab);")
        before = len(self.server.requests_to("/search-cookie"))
        # Marionette goes back to a normal window's tab: the search below finds the private window itself, and the
        # cleanup closes it from there.
        normal = set(self.m.window_handles())
        harness.open_private_window(self.m)
        self.m.switch_to(next(iter(normal)))
        windows = "[...Services.wm.getEnumerator('navigator:browser')]"
        private = f"return {windows}.some(w => PrivateBrowsingUtils.isWindowPrivate(w) && w.gBrowser);"
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(private), 10))
        self.addCleanup(
            self.m.chrome,
            f"for (const w of {windows}) if (PrivateBrowsingUtils.isWindowPrivate(w)) w.close();",
        )
        self.m.chrome(search, [engine, "private", True])
        self.assertTrue(harness.wait_until(lambda: len(self.server.requests_to("/search-cookie")) > before, 15))
        self.assertIsNone(self.server.cookies["/search-cookie"], "a private window's search carried the normal session's cookie")

    def test_19_an_opensearch_description_that_declares_a_session_is_not_kept(self):
        """#152, review of #484: the addresses an OpenSearch description declares go through the session check once
        the engine has read them; an engine whose search, suggestion or search-form address carries one is removed again."""
        self.require_nulavio()
        names = "return (await S.state()).engines.map(e => e.name);"
        for name, param in (("Fixture OS busca", "search"), ("Fixture OS sugestao", "suggest"), ("Fixture OS form", "form")):
            with self.subTest(declared_in=param):
                url = self.server.url(f"/opensearch.xml?name={name.replace(' ', '+')}&{param}=token")
                self.assertEqual(self.search_error("return S.addOpenSearch({url: args[0]});", url), "session-in-template")
                self.assertNotIn(name, self.search(names))
        # The positive control: the same description without the parameter is kept.
        url = self.server.url("/opensearch.xml?name=Fixture+OS+limpo")
        engine = self.search("return S.addOpenSearch({url: args[0]});", url)
        self.addCleanup(self.search, "await S.remove(args[0]);", engine)
        self.assertIn("Fixture OS limpo", self.search(names))

    def test_19b_an_opensearch_description_with_a_curated_providers_name_is_its_own_engine(self):
        """A description that declares a curated provider's name: the engine is listed as its own, with its own
        suggestion host; the provider is not added under that name; and suggestions are allowed only for the host shown."""
        self.require_nulavio()
        url = self.server.url("/opensearch.xml?name=Ecosia")
        engine = self.search("return S.addOpenSearch({url: args[0]});", url)
        self.addCleanup(self.search, "await S.remove(args[0]);", engine)
        listed = self.search("return (await S.list()).find(e => e.id === args[0]);", engine)
        self.assertEqual((listed["name"], listed["provider"], listed["suggestHost"]), ("Ecosia", None, "127.0.0.1"))
        for body in ("return S.addProvider('ecosia');", "return S.choose({provider: 'ecosia', privateToo: false});"):
            with self.subTest(body=body):
                self.assertEqual(self.search_error(body), "provider-name-taken")
        self.assertEqual(self.search("return (await S.list()).filter(e => e.name === 'Ecosia').length;"), 1)
        # The switch in Settings passes the host it named: the provider's host is refused, and nothing changes.
        refused = self.search_error("return S.setSuggestOptIn(args[0], true, 'ac.ecosia.org');", engine)
        self.assertEqual(refused, "suggest-host-changed")
        self.assertNotIn(engine, self.pref("nulavio.search.suggest.optin", ""))
        self.search("await S.setSuggestOptIn(args[0], true, '127.0.0.1');", engine)
        self.addCleanup(self.search, "await S.setSuggestOptIn(args[0], false);", engine)
        self.assertIn(engine, self.pref("nulavio.search.suggest.optin", ""))


VAULT = "ChromeUtils.importESModule('resource://builtin-addons/nulavio-shell/modules/NulavioVault.sys.mjs')"
PROFILES = "ChromeUtils.importESModule('resource://builtin-addons/nulavio-shell/modules/NulavioProfiles.sys.mjs').NulavioProfiles"
STAND_IN_SESSION = (
    "Services.cookies.add('kagi.com', '/', 'kagi_session', 'stand-in', true, true, false, Date.now() + 86400000, {},"
    " Ci.nsICookie.SAMESITE_LAX, Ci.nsICookie.SCHEME_HTTPS); return true;"
)


@unittest.skipUnless(harness.nulavio_engine() and sodium.available() and storage.tools_available(), "needs Vault and Track B")
class ProtectedProfileSignInTest(unittest.TestCase):
    def test_a_sign_in_survives_the_lock_and_unlock_of_a_protected_profile(self):
        """#440 (#151's encrypted case): a protected profile keeps its cookie store inside its volume, so a provider's
        sign-in is still there after the profile is locked and unlocked; while it is locked, another profile's
        Settings say nothing about it. A stand-in session cookie: the test never signs in anywhere."""
        owner = harness.GeckoProfileSession(name="Owner")
        self.addCleanup(owner.cleanup)
        m = owner.start()
        password = "synthetic sign-in vault password"

        def ok(client, body: str, *args):
            result = chrome_async(client, body, args)
            self.assertNotIn("error", result, result)
            return result["ok"]

        made = ok(
            m,
            f"const {{id}} = await {VAULT}.NulavioVault.createProtected({{name: 'Conta protegida', avatar: 'diamond',"
            " color: 'sand', password: args[0]});"
            "const SPS = ChromeUtils.importESModule('resource:///modules/profiles/SelectableProfileService.sys.mjs')"
            ".SelectableProfileService; return {id, path: (await SPS.getProfile(id)).path};",
            password,
        )
        profile_id, path = made["id"], Path(made["path"])
        # A volume left mounted by a failure is unmounted (lazily, as test_vault_profiles does) before the home goes.
        self.addCleanup(lambda: storage.Container(path).mounted() and storage.Container(path).unmount(wait=30, lazy_after=True))
        signed = f"return {MODULE}.accounts().kagi.signedIn;"
        # #151: false when the profile is not signed in; null when its cookies could not be read, which is not "not".
        signed_out = {"signedIn": False, "signIn": "https://kagi.com/signin", "host": "kagi.com"}

        def open_protected():
            ok(m, f"await {VAULT}.vaultHelper({{op: 'unlock', path: args[0], method: 'password', secret: args[1]}});"
               " return true;", str(path), password)  # fmt: skip
            self.assertTrue(storage.Container(path).mounted())
            (path / "MarionetteActivePort").unlink(missing_ok=True)
            harness.GeckoProfileSession.enable_marionette(path)
            self.assertEqual(ok(m, f"return {PROFILES}.switchTo(args[0]);", profile_id), {"action": "launched"})
            child = harness.GeckoProfileSession.connect(path)
            # The instance Marionette reached is the protected profile's own (its port file is in the volume).
            self.assertEqual(Path(child.chrome("return Services.dirsvc.get('ProfD', Ci.nsIFile).path;")), path)
            return child

        def close(client):
            client.quit()
            return harness.wait_until(lambda: not storage.Container(path).mounted(), 30)

        child = open_protected()
        try:
            self.assertEqual(ok(child, f"return {MODULE}.accounts().kagi;"), signed_out)
            ok(child, STAND_IN_SESSION)
            self.assertIs(ok(child, signed), True)
        finally:
            locked = close(child)  # asserted after, so a failure above is the one reported
        self.assertTrue(locked, "it did not lock")
        self.assertEqual(list(path.iterdir()), [], "a locked profile's folder shows none of its files")
        # Locked: the owner's Settings read the owner's own accounts, signed out, and only the providers it knows.
        # By construction each profile has its own cookie store; this checks that nothing else is said.
        self.assertEqual(ok(m, f"return {MODULE}.accounts();"), {"kagi": signed_out})
        child = open_protected()
        try:
            self.assertTrue(harness.wait_until(lambda: ok(child, signed) is True, 15), "the sign-in was lost")
        finally:
            locked = close(child)
        self.assertTrue(locked, "it did not lock")


if __name__ == "__main__":
    unittest.main()
