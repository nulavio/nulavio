"""#156: web services used on a click, for translation.

Translation stays on the device by default; a web service is used only after the person adds it, from a menu item
that names it, and only on that click (page summaries, #154, are After 1.0). The tests check the addresses
each known service gets, what is refused, that the menu offers nothing before a service is added and sends nothing
before the click, private windows, and the settings page. Every request that is not to the local fixture server is
recorded and cancelled, so nothing reaches a real service. On-device translation needs the engine's models from
Mozilla's servers: that test runs only with NULAVIO_NETWORK_TESTS=1.
"""

from __future__ import annotations

import json
import os
import time
import unittest
from pathlib import Path
from urllib.parse import quote, urlsplit

import harness
from marionette import MarionetteError

SV = 'const SV = ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioServices.sys.mjs");'
# The services' hosts and the linked page's: what a click could send to. The engine's own background traffic
# (Remote Settings and the like, docs/security/new-profile-connections.md) is left alone.
WATCHED = ("deepl.com", "translate.google.com", "kagi.com", "lt.example.org", "tr.example.net", "r.example.net", "example.org")
GUARD_START = """
const watched = arguments[0];
const seen = [];
const observer = { observe(subject) {
  try {
    const channel = subject.QueryInterface(Ci.nsIHttpChannel);
    const host = channel.URI.host;
    if (watched.some(h => host === h || host.endsWith('.' + h))) {
      seen.push(channel.URI.spec);
      channel.cancel(Cr.NS_BINDING_ABORTED);
    }
  } catch (e) {}
} };
Services.obs.addObserver(observer, "http-on-modify-request");
window.nulavioServicesNet = { seen, observer };
"""
GUARD_SEEN = "return window.nulavioServicesNet.seen.slice();"
GUARD_STOP = (
    "const net = window.nulavioServicesNet; Services.obs.removeObserver(net.observer, 'http-on-modify-request');"
    "delete window.nulavioServicesNet; return net.seen;"
)
MENU = """
const open = [...Services.wm.getEnumerator('navigator:browser')].map(w => w.document)
  .find(d => d.getElementById('contentAreaContextMenu').state === 'open');
if (!open) return null;
return [...open.querySelectorAll("#contentAreaContextMenu [id*='-menuitem-_nulavio-svc-']")].map(item => ({
  label: item.getAttribute('label'), disabled: item.disabled,
  shown: !item.hidden && item.ownerDocument.defaultView.getComputedStyle(item).display !== 'none' }));
"""
# For a failure's message (#543): every service item the engine holds in a window's page menu, its element id (which
# carries the background page's drawing number) and label, and whether the Shell's event page is running.
DRAWN = """
return { background: WebExtensionPolicy.getByID('shell@nulavio.net').extension.backgroundState,
  items: [...Services.wm.getEnumerator('navigator:browser')].flatMap(w =>
    [...w.document.querySelectorAll("#contentAreaContextMenu [id*='-menuitem-_nulavio-svc-']")]
      .map(item => [item.id.replace(/^.*-menuitem-_/, ''), item.getAttribute('label'), item.hidden])) };
"""
# Where the Shell's items on a selection are (#483): the assistant's item, and whether it sits in the menu itself or in
# the submenu the engine makes, named after the add-on, once the Shell has more than one item there.
ARRANGEMENT = """
const d = [...Services.wm.getEnumerator('navigator:browser')].map(w => w.document)
  .find(d => d.getElementById('contentAreaContextMenu').state === 'open');
if (!d) return null;
const drawn = i => !i.hidden && i.ownerDocument.defaultView.getComputedStyle(i).display !== 'none';
const shell = [...d.querySelectorAll("#contentAreaContextMenu [id*='-menuitem-_nulavio-']")].filter(drawn);
const ask = shell.find(i => i.id.endsWith('-menuitem-_nulavio-ask-selection'));
if (!ask) return null;
const popup = ask.parentNode;
return { submenu: popup.id === 'contentAreaContextMenu' ? null : popup.parentNode.getAttribute('label'),
         items: shell.filter(i => i.parentNode === popup).map(i => i.getAttribute('label')) };
"""
ACTIVATE = """
const d = [...Services.wm.getEnumerator('navigator:browser')].map(w => w.document)
  .find(d => d.getElementById('contentAreaContextMenu').state === 'open');
// The drawn one: after a refresh of the menu the engine may keep a hidden copy of an item next to the new one.
// With more than one item of the Shell in the menu, the engine puts them in a submenu named after the Shell (as a
// person sees it): open that submenu first, then click the item. False until the item can be clicked.
const item = [...d.querySelectorAll("#contentAreaContextMenu [id*='-menuitem-_nulavio-svc-']")]
  .find(i => i.getAttribute('label') === arguments[0] && !i.hidden && !i.disabled);
if (!item) return false;
const popup = item.parentNode;
const submenu = popup.parentNode?.localName === 'menu' ? popup.parentNode : null;
if (submenu && popup.state !== 'open') {
  submenu.openMenu(true);
  return false;
}
try {
  popup.activateItem(item);
} catch (e) {
  return false;
}
return true;
"""
CLOSE_MENU = (
    "for (const w of Services.wm.getEnumerator('navigator:browser')) {"
    " const m = w.document.getElementById('contentAreaContextMenu'); if (m.state === 'open') m.hidePopup(); }"
)


def enc(value: str) -> str:
    """As encodeURIComponent."""
    return quote(value, safe="-_.!~*'()")


@unittest.skipUnless(harness.nulavio_engine(), "the Nulavio build's Shell (NULAVIO_ENGINE)")
class WebServicesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.session = harness.GeckoProfileSession(name="Pessoal")
        cls.m = cls.session.start()
        cls.server = harness.FixtureServer()
        cls.server.__enter__()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.server.__exit__(None, None, None)
        finally:
            cls.session.cleanup()

    def setUp(self):
        self.addCleanup(
            self.m.chrome,
            "for (const p of ['nulavio.services.translate', 'nulavio.services.translate.language',"
            " 'nulavio.services.private']) Services.prefs.clearUserPref(p);",
        )

    def sv(self, body: str, *args):
        self.m.set_context("chrome")
        try:
            script = "const done = arguments[arguments.length - 1]; const args = Array.from(arguments).slice(0, -1);" + SV
            return self.m.execute_async(
                script
                + "(async () => {"
                + body
                + "})().then(v => done({ok: v ?? null}), e => done({error: e?.code ?? String(e)}));",
                list(args),
            )
        finally:
            self.m.set_context("content")

    def ok(self, body: str, *args):
        result = self.sv(body, *args)
        self.assertNotIn("error", result, result)
        return result["ok"]

    def error(self, body: str, *args):
        return self.sv(body, *args).get("error")

    def show(self, path: str) -> None:
        """The fixture page in this window's tab, with its text there. A new window's own first page can replace one
        navigated to while it still loads (as in test_routing): under the sanitiser a private window's tab showed its
        first page, with no `#text`, after the navigation to the fixture (#544). So the page is navigated to again
        until it is the one shown and nothing loads in the tab, and a failure says what the tab holds."""
        url = self.server.url(path)
        self.m.navigate(url)
        idle = "return !gBrowser.selectedBrowser.webProgress?.isLoadingDocument;"

        def shown() -> bool:
            try:
                if self.m.current_url() != url:
                    self.m.navigate(url)
                    return False
                return bool(self.m.chrome(idle)) and bool(self.m.execute("return !!document.getElementById('text');"))
            except MarionetteError:
                return False  # a script run while the tab changes page

        def holds() -> object:
            try:
                return self.m.execute("return [location.href, document.readyState, document.body?.textContent ?? null];")
            except MarionetteError as error:
                return str(error)

        self.assertTrue(harness.wait_until(shown, 30), holds())

    def open_menu_on_text(
        self, path: str = "/service-links", expect: str | None = None, services: list[str] | None = None
    ) -> list[dict]:
        """The menu on the selected text. With `expect`, the item with that label; with `services`, exactly these
        services' items, no more: the background page draws its items a moment after the settings change (one drawing
        for changes that come together, but two for changes a slow machine spaces out, #543), so a menu opened before
        the last drawing is closed and opened again, a few times. A menu from an earlier drawing can still show an
        earlier test's service, and its items stop answering once the next drawing replaces them."""

        def ready(items: list[dict]) -> bool:
            labels = [i["label"] for i in items]
            if services is not None:
                return sorted(labels) == sorted(services)
            return expect is None or expect in labels

        self.show(path)
        self.m.execute(
            "const p = document.getElementById('text'); const r = document.createRange(); r.selectNodeContents(p);"
            "getSelection().removeAllRanges(); getSelection().addRange(r);"
        )
        self.addCleanup(self.m.chrome, CLOSE_MENU)
        for _ in range(5):
            self.m.context_click("#text")
            self.assertTrue(harness.wait_until(self.m.menu_open, 10))
            harness.wait_until(lambda: self.m.chrome(MENU) is not None, 5)
            if harness.wait_until(lambda: ready(self.m.chrome(MENU) or []), 2):
                break
            self.m.chrome(CLOSE_MENU)
        return self.m.chrome(MENU)

    def open_menu_on_page(self, path: str = "/service-links") -> list[dict]:
        """The page's own menu: nothing selected, the pointer on the page's text (the engine's "page" context
        excludes a selection)."""
        self.show(path)
        self.m.execute("getSelection().removeAllRanges();")
        self.m.context_click("#text")
        self.assertTrue(harness.wait_until(self.m.menu_open, 10))
        self.addCleanup(self.m.chrome, CLOSE_MENU)
        harness.wait_until(lambda: self.m.chrome(MENU) is not None, 5)
        return self.m.chrome(MENU)

    def activate(self, label: str, reopen) -> None:
        """Click the item with this label in the open menu. The background page draws its items again a moment after
        the settings change; if that happened while the menu was open, the item is gone from it: open it again once."""
        for attempt in (1, 2):
            if harness.wait_until(lambda: self.m.chrome(ACTIVATE, [label]), 5):
                return
            if attempt == 2:
                self.fail(f"{label!r} could not be activated: {self.m.chrome(MENU)}")
            self.m.chrome(CLOSE_MENU)
            reopen()
            ready = lambda: any(i["label"] == label and i["shown"] for i in self.m.chrome(MENU) or [])  # noqa: E731
            self.assertTrue(harness.wait_until(ready, 5), self.m.chrome(MENU))

    def test_01_nothing_is_offered_before_a_service_is_chosen(self):
        state = self.ok("return SV.NulavioServices.state();")
        self.assertEqual((state["translators"], state["privateToo"]), ([], False))
        names = [service["name"] for service in state["known"]]
        self.assertEqual(names, sorted(names))
        self.assertEqual(self.open_menu_on_text(), [])

    def test_02_addresses_and_templates_are_checked(self):
        refused = {
            "https://example.org/": None,
            "http://example.org/x": None,
            "https://93.184.216.34/": None,
            "https://[2606:4700::1111]/": None,
            "https://[2001:4860::8888]/": None,
            "http://localhost:8080/": "private-address",
            "http://app.localhost/": "private-address",
            "http://127.0.0.1/": "private-address",
            "http://10.1.2.3/": "private-address",
            "http://172.20.0.1/": "private-address",
            "http://192.168.1.1/": "private-address",
            "http://169.254.1.1/": "private-address",
            "http://100.64.0.1/": "private-address",
            "http://[::1]/": "private-address",
            "http://[fd00::1]/": "private-address",
            "http://[fe80::1]/": "private-address",
            "http://printer.local/": "private-address",
            "http://intranet/": "private-address",
            "http://nas.home.arpa/": "private-address",
            "http://fritz.box/": "private-address",
            "http://server.localdomain/": "private-address",
            "http://[::127.0.0.1]/": "private-address",
            "http://[::ffff:10.0.0.1]/": "private-address",
            "http://[64:ff9b::a00:1]/": "private-address",
            "http://[2002:a00:1::]/": "private-address",
            "http://[fec0::1]/": "private-address",
            "http://[ff02::1]/": "private-address",
            "http://[2001:db8::1]/": "private-address",
            "http://[2001::a00:1]/": "private-address",
            "http://[2001:2::1]/": "private-address",
            "http://abcdefghijklmnop.onion/": "private-address",
            "http://192.0.0.8/": "private-address",
            "http://198.18.0.1/": "private-address",
            "http://203.0.113.5/": "private-address",
            "https://user:pass@example.org/": "private-address",
            "file:///etc/passwd": "not-web",
            "about:preferences": "not-web",
            "not an address": "not-web",
        }
        self.assertEqual(self.ok("return args[0].map(u => SV.refusedAddress(u));", list(refused)), list(refused.values()))
        cases = [
            ("https://t.example.org/?q={text}&to={lang}", "selection", None),
            ("https://t.example.org/?q=%s", "selection", None),
            ("https://t.example.org/page?u={url}", "page", None),
            ("http://t.example.org/?q={text}", "selection", "service-needs-https"),
            ("https://u:p@t.example.org/?q={text}", "selection", "credentials-in-url"),
            ("https://t.example.org/?q=", "selection", "missing-text"),
            ("https://t.example.org/?u=", "page", "missing-url"),
            ("https://t.example.org/?q={text}&u={url}", "selection", "bad-placeholder"),
            ("https://t.example.org/?q={text}&x={other}", "selection", "bad-placeholder"),
            ("https://s.example.org/?url={url}", "summary", "invalid-kind"),
            ("https://{url}", "page", "invalid-url"),
            ("https://t.example.org/ {text}", "selection", "invalid-url"),
            ("not a url {text}", "selection", "invalid-url"),
        ]
        for template, kind, code in cases:
            with self.subTest(template=template):
                got = self.error("return SV.validateServiceTemplate(args[0], args[1]);", template, kind)
                self.assertEqual(got, code)
        for bad, code in (("http://lt.example.org/", "service-needs-https"), ("https://lt.example.org/?x=1", "invalid-url")):
            self.assertEqual(self.error("return SV.validateInstance(args[0]);", bad), code)
        self.assertEqual(self.ok("return SV.validateInstance('https://lt.example.org');"), "https://lt.example.org/")
        # Saved names with a lone surrogate (a hand edit) and with U+FFFD where it was: two services, each item goes to
        # its own, and removing one keeps the other (#1145 round 2). Results cross as JSON text, which escapes the
        # lone surrogate, so nothing on the way can make it U+FFFD.
        saved = json.dumps(
            [
                {"key": "custom", "name": "Mine \ud800", "selection": "https://a.example.org/?q={text}"},
                {"key": "custom", "name": "Mine \ufffd", "selection": "https://b.example.org/?q={text}"},
                {"key": "deepl"},
            ]
        )
        got = json.loads(
            self.ok(
                "const S = SV.NulavioServices; Services.prefs.setStringPref('nulavio.services.translate', args[0]);"
                " const ids = S.menu().map(item => item.id);"
                " const hosts = ids.map(id => new URL(S.build(id, {text: 'x'}).open).host);"
                " S.removeTranslator('custom:Mine \\ud800');"
                " return JSON.stringify([ids, hosts, S.translators().map(t => t.id)]);",
                saved,
            )
        )
        self.assertEqual(
            got,
            [
                ["translate-selection|custom:Mine \ud800", "translate-selection|custom:Mine \ufffd", "translate-selection|deepl"],
                ["a.example.org", "b.example.org", "www.deepl.com"],
                ["custom:Mine \ufffd", "deepl"],
            ],
        )

    def test_03_each_service_gets_its_own_address(self):
        text = "Olá & mundo/?#"
        page = "https://example.org/a%20b?x=1#y"
        sent = "https://example.org/a%20b?x=1"  # the fragment never goes to a service
        S = "const S = SV.NulavioServices;"
        for key in ("deepl", "google", "kagi-translate"):
            self.ok(S + "return S.addTranslator({key: args[0]});", key)
        self.ok(S + "return S.addTranslator({key: 'libretranslate', base: 'https://lt.example.org'});")
        self.ok(
            S
            + "return S.addTranslator({key: 'custom', name: 'Meu tradutor', selection: 'https://tr.example.net/?q={text}&to={lang}'});"
        )
        build = S + "return S.build(args[0], {text: args[1], target: args[2]});"
        lang = self.ok("return Services.locale.appLocaleAsBCP47;")
        self.assertEqual(lang, "pt-BR")
        expected = {
            "translate-selection|deepl": f"https://www.deepl.com/translator#xx/pt-BR/{enc(text)}",
            "translate-selection|google": f"https://translate.google.com/?sl=auto&tl=pt&text={enc(text)}&op=translate",
            "translate-page|google": f"https://translate.google.com/translate?sl=auto&tl=pt&u={enc(sent)}",
            "translate-selection|kagi-translate": f"https://translate.kagi.com/?from=auto&to=pt&text={enc(text)}",
            "translate-page|kagi-translate": "https://translate.kagi.com/example.org/a%20b%3Fx=1?to=pt",
            "translate-selection|libretranslate:https://lt.example.org/": f"https://lt.example.org/?source=auto&target=pt#q={enc(text)}",
            "translate-selection|custom:Meu tradutor": f"https://tr.example.net/?q={enc(text)}&to=pt-BR",
        }
        menu = self.ok(S + "return S.menu();")
        self.assertEqual(sorted(item["id"] for item in menu), sorted(expected))
        self.assertEqual(
            {item["id"]: item["name"] for item in menu}["translate-selection|libretranslate:https://lt.example.org/"],
            "LibreTranslate (lt.example.org)",
        )
        for item, address in expected.items():
            with self.subTest(item=item):
                self.assertEqual(self.ok(build, item, text, page), {"open": address})
        # A selection cut at the limit inside an emoji: the half that would not encode is left out (review of #443).
        long = "a" * 4999 + "\U0001f600"
        self.assertEqual(
            self.ok(build, "translate-selection|google", long, page)["open"],
            f"https://translate.google.com/?sl=auto&tl=pt&text={'a' * 4999}&op=translate",
        )
        # A page address with "$" patterns stays as it is in Kagi's path (String.replace would expand them).
        self.assertEqual(
            self.ok(build, "translate-page|kagi-translate", text, "https://example.org/a$'b/$&")["open"],
            "https://translate.kagi.com/example.org/a$'b/$&?to=pt",
        )
        # Another target language, chosen in the setting: each service in its own form of it.
        self.ok(S + "return S.setLanguage('en-US');")
        self.assertEqual(
            self.ok(build, "translate-selection|deepl", text, page)["open"],
            f"https://www.deepl.com/translator#xx/en-US/{enc(text)}",
        )
        self.assertEqual(
            self.ok(build, "translate-page|google", text, page)["open"],
            f"https://translate.google.com/translate?sl=auto&tl=en&u={enc(sent)}",
        )
        self.assertEqual(self.error(S + "return S.setLanguage('xx');"), "unknown-language")
        # A page this computer or a local network serves is never handed to a service that fetches it.
        self.assertEqual(self.error(build, "translate-page|google", "", "http://192.168.0.10/doc"), "private-address")
        self.assertEqual(self.error(build, "translate-selection|deepl", "   ", page), "nothing-selected")
        # A hand-edited entry that the module would not have written is dropped, never used.
        self.m.chrome(
            "Services.prefs.setStringPref('nulavio.services.translate', JSON.stringify("
            "[{key: 'custom', name: 'X', selection: 'http://evil.example/?q={text}'}, {key: 'deepl'}]));"
        )
        self.assertEqual([t["id"] for t in self.ok(S + "return S.translators();")], ["deepl"])
        # A preference that holds no list at all: read as none, and a service can still be added.
        self.m.chrome("Services.prefs.setStringPref('nulavio.services.translate', '{}');")
        self.assertEqual(self.ok(S + "return S.translators();"), [])
        self.ok(S + "return S.addTranslator({key: 'deepl'});")
        # A name with "|" in it: the item's id is cut at its first "|" only, so the click opens that service.
        self.ok(S + "return S.addTranslator({key: 'custom', name: 'Tradutor|B', selection: 'https://tr.example.net/?q={text}'});")
        self.assertEqual(
            self.ok(build, "translate-selection|custom:Tradutor|B", text, page),
            {"open": f"https://tr.example.net/?q={enc(text)}"},
        )

    def test_04_a_menu_item_opens_its_address_and_nothing_goes_before_the_click(self):
        self.ok("return SV.NulavioServices.addTranslator({key: 'deepl'});")
        self.ok("return SV.NulavioServices.addTranslator({key: 'google'});")
        self.m.chrome(GUARD_START, [list(WATCHED)])
        self.addCleanup(self.m.chrome, GUARD_STOP)
        tabs = self.m.chrome("return gBrowser.tabs.length;")
        # Both services drawn: the item clicked below is the last drawing's, which the click handler knows (#543).
        items = self.open_menu_on_text(services=["Traduzir seleção com DeepL", "Traduzir seleção com Google Translate"])
        by_label = {item["label"]: item for item in items}
        self.assertIn("Traduzir seleção com DeepL", by_label, items)
        self.assertTrue(
            by_label["Traduzir seleção com DeepL"]["shown"] and not by_label["Traduzir seleção com DeepL"]["disabled"]
        )
        self.assertEqual(self.m.chrome(GUARD_SEEN), [], "something left before the click")
        self.activate("Traduzir seleção com DeepL", self.open_menu_on_text)
        want = f"https://www.deepl.com/translator#xx/pt-BR/{enc('Olá & mundo/?#')}"
        self.assertTrue(
            harness.wait_until(lambda: self.m.chrome("return gBrowser.tabs.length;") == tabs + 1, 10), self.m.chrome(DRAWN)
        )
        # Whatever else fails below, the service's tab goes (the next tests read the page's tab).
        self.addCleanup(
            self.m.chrome, "while (gBrowser.tabs.length > arguments[0]) gBrowser.removeTab(gBrowser.tabs.at(-1));", [tabs]
        )
        opened = self.m.chrome("return [gBrowser.selectedBrowser.currentURI.spec, gBrowser.tabs.indexOf(gBrowser.selectedTab)];")
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(GUARD_SEEN), 10))
        seen = self.m.chrome(GUARD_SEEN)
        # The request carries what the address does (the text is in the fragment, which a request never carries).
        self.assertEqual([url.split("#")[0] for url in seen], [want.split("#")[0]], seen)
        self.assertIn(opened[0], (want, "about:blank"), opened)
        self.assertEqual(opened[1], 1, "the service's tab opens next to the page's")
        self.m.chrome("gBrowser.removeTab(gBrowser.selectedTab);")
        # The page is on this computer: its translation by address is offered and refused, with the reason in its words.
        self.m.chrome(CLOSE_MENU)
        self.open_menu_on_page()
        refused = "Traduzir página com Google Translate — não para endereços deste computador ou da rede local"
        self.assertTrue(
            harness.wait_until(lambda: any(i["label"] == refused for i in self.m.chrome(MENU) or []), 5), self.m.chrome(MENU)
        )
        self.assertTrue(next(i for i in self.m.chrome(MENU) if i["label"] == refused)["disabled"])
        google = [url for url in self.m.chrome(GUARD_SEEN) if urlsplit(url).hostname == "translate.google.com"]
        self.assertEqual(google, [], "the page went to a service without a click")
        # On a public page the same item is offered and usable: the page's address is the tab's own (the menu's data
        # has none for a page the Shell holds no host permission for). A public name, answered here by the fixture
        # (as test_immersive does), with the HTTPS-Only exception a person gives on the engine's warning.
        self.m.chrome(CLOSE_MENU)
        public = "artigo.example.com"  # not one of WATCHED: the request guard would cancel it
        site = "Services.scriptSecurityManager.createContentPrincipalFromOrigin(`http://${arguments[0]}:${arguments[1]}`)"
        self.m.chrome(
            "Services.prefs.setStringPref('network.dns.localDomains', arguments[0]);"
            f"Services.perms.addFromPrincipal({site}, 'https-only-load-insecure', Ci.nsIPermissionManager.ALLOW_ACTION);",
            [public, self.server.port],
        )
        self.addCleanup(
            self.m.chrome,
            f"Services.prefs.clearUserPref('network.dns.localDomains'); Services.perms.removeFromPrincipal({site},"
            " 'https-only-load-insecure');",
            [public, self.server.port],
        )
        page = f"http://{public}:{self.server.port}/service-links"
        self.m.navigate(page)
        here = "return gBrowser.selectedBrowser.currentURI.spec;"
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(here) == page, 10), self.m.chrome(here))
        usable = "Traduzir página com Google Translate"
        shown = self.menu_until(lambda items: any(i["label"] == usable and not i["disabled"] for i in items), on="body")
        self.assertTrue(any(i["label"] == usable and not i["disabled"] for i in shown), shown)

    def menu_until(self, wanted, tries: int = 5, on: str = "#text") -> list[dict]:
        """Open the menu on `on` until what it shows satisfies `wanted` (the background page draws again a moment after
        a setting changes), and return what it showed last."""
        for _ in range(tries):
            self.m.context_click(on)
            self.assertTrue(harness.wait_until(self.m.menu_open, 10))
            if harness.wait_until(lambda: wanted(self.m.chrome(MENU) or []), 2):
                return self.m.chrome(MENU)
            self.m.chrome(CLOSE_MENU)
        return self.m.chrome(MENU) or []

    def private_window(self) -> list[str]:
        """A private window, Marionette switched to it; returns the handles before it."""
        handles = self.m.window_handles()
        self.m.chrome("OpenBrowserWindow({private: true});")
        self.assertTrue(harness.wait_until(lambda: len(self.m.window_handles()) > len(handles), 10))
        self.m.switch_to(next(h for h in self.m.window_handles() if h not in handles))
        started = "return window.gBrowserInit?.delayedStartupFinished === true;"
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(started), 30), "the private window has not started")
        return handles

    def test_04c_the_menus_arrangement_with_zero_one_and_two_services(self):
        """#483: with no service the assistant's item is in the page's menu itself. With one or more services the
        engine groups the Shell's items in a submenu named after the add-on: that name is "Nulavio", the product's, not
        "Nulavio Shell". The add-on is hidden from the add-ons manager; the name also shows in the engine's extension
        shortcuts view (test_shortcuts 07), where "Nulavio" reads right too."""
        ask = "Perguntar ao assistente sobre a seleção"
        deepl, google = "Traduzir seleção com DeepL", "Traduzir seleção com Google Translate"
        cases = ((None, None, [ask]), ("deepl", "Nulavio", [ask, deepl]), ("google", "Nulavio", [ask, deepl, google]))
        for key, submenu, items in cases:
            with self.subTest(service=key):
                expect = None
                if key:
                    self.ok("return SV.NulavioServices.addTranslator({key: args[0]});", key)
                    expect = {"deepl": "Traduzir seleção com DeepL", "google": "Traduzir seleção com Google Translate"}[key]
                # The background page draws its items a moment after the services change (open_menu_on_text): the
                # menu is opened again until it shows what is expected, the services' items included or gone.
                seen = None
                for _ in range(6):
                    self.open_menu_on_text(expect=expect)
                    seen = harness.wait_until(lambda: self.m.chrome(ARRANGEMENT), 5)
                    if seen and (seen["submenu"] is None) == (submenu is None):
                        break
                    self.m.chrome(CLOSE_MENU)
                    time.sleep(0.5)
                self.assertTrue(seen, "the assistant's item is not in the menu")
                self.assertEqual(seen["submenu"], submenu, seen)
                self.assertEqual(sorted(seen["items"]), sorted(items), seen)
                self.m.chrome(CLOSE_MENU)
        shell = "const {AddonManager} = ChromeUtils.importESModule('resource://gre/modules/AddonManager.sys.mjs');"
        shell += " const a = await AddonManager.getAddonByID('shell@nulavio.net');"
        addon = self.sv(shell + " return {name: a.name, hidden: a.hidden};")
        self.assertEqual(addon, {"ok": {"name": "Nulavio", "hidden": True}})

    def test_06_private_windows_offer_them_only_when_allowed(self):
        self.ok("return SV.NulavioServices.addTranslator({key: 'deepl'});")
        label = "Traduzir seleção com DeepL"
        # Drawn first, as a normal window shows, with no service of an earlier test left (#543): what follows is about
        # private windows, not about a late drawing.
        self.assertEqual([i["label"] for i in self.open_menu_on_text(services=[label])], [label])
        self.m.chrome(CLOSE_MENU)
        handles = self.private_window()
        self.addCleanup(self.m.switch_to, handles[0])
        self.addCleanup(self.m.chrome, "window.close();")
        self.open_menu_on_text()
        # Hidden: the engine does not draw an item that is not visible, so none is shown.
        self.assertTrue(
            harness.wait_until(lambda: not any(i["shown"] for i in self.m.chrome(MENU) or []), 5), self.m.chrome(DRAWN)
        )
        self.m.chrome(CLOSE_MENU)
        self.ok("return SV.NulavioServices.setPrivateToo(true);")
        shown = self.menu_until(lambda items: any(i["label"] == label and i["shown"] and not i["disabled"] for i in items))
        self.assertTrue(any(i["label"] == label and i["shown"] for i in shown), shown)

    def test_06b_an_item_hidden_in_a_private_window_is_back_in_a_normal_one(self):
        """The engine draws no item that is not visible: one hidden in a private window (test 06) is drawn again in a
        normal window's menu."""
        self.ok("return SV.NulavioServices.addTranslator({key: 'deepl'});")
        label = "Traduzir seleção com DeepL"
        self.assertEqual([i["label"] for i in self.open_menu_on_text(services=[label])], [label])
        self.m.chrome(CLOSE_MENU)
        handles = self.private_window()
        self.open_menu_on_text()
        self.assertTrue(
            harness.wait_until(lambda: not any(i["shown"] for i in self.m.chrome(MENU) or []), 5), self.m.chrome(DRAWN)
        )
        self.m.chrome(CLOSE_MENU)
        self.m.chrome("window.close();")
        self.m.switch_to(handles[0])
        self.open_menu_on_text()
        shown = lambda: any(i["label"] == label and i["shown"] for i in self.m.chrome(MENU) or [])  # noqa: E731
        self.assertTrue(harness.wait_until(shown, 5), self.m.chrome(MENU))

    def test_07_the_settings_page_adds_and_removes(self):
        DOC = "const d = gBrowser.selectedBrowser.contentDocument;"
        self.m.navigate("about:preferences#languages")
        rows = DOC + (
            "if (!d) return null; const g = d.getElementById(arguments[0]);"
            "if (!g || !g.getBoundingClientRect().height) return null;"
            "return [...g.querySelectorAll('moz-box-item')].map(r => [r.dataset.service ?? null, r.label]);"
        )
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(rows, ["nulavio-translate-known"]), 20))
        known = self.m.chrome(rows, ["nulavio-translate-known"])
        self.assertEqual([name for _, name in known], sorted(name for _, name in known))
        self.assertEqual(
            self.m.chrome(rows, ["nulavio-translate-added"]),
            [[None, "Nenhum serviço na web: a tradução fica no seu computador."]],
        )
        click = DOC + "const el = d.querySelector(arguments[0]); if (!el) return false; el.click(); return true;"
        self.assertTrue(self.m.chrome(click, ['#nulavio-translate-known moz-button[data-service="google"]']))
        self.assertTrue(
            harness.wait_until(
                lambda: ["google", "Google Translate"] in (self.m.chrome(rows, ["nulavio-translate-added"]) or []), 10
            )
        )
        self.assertEqual([t["id"] for t in self.ok("return SV.NulavioServices.translators();")], ["google"])
        self.assertTrue(self.m.chrome(click, ['#nulavio-translate-added moz-button[data-service="google"]']))
        self.assertTrue(harness.wait_until(lambda: self.ok("return SV.NulavioServices.translators();") == [], 10))

    def test_08_after_the_shell_page_was_suspended_an_item_sends_only_to_the_service_it_names(self):
        """#1145: the Shell's background is an event page, which the engine suspends when idle and keeps the menu items
        of meanwhile; Settings writes the list without waking it. The list was [DeepL, Google Translate] when the page
        drew it; DeepL is removed in Settings while the page is suspended; the menu then wakes a fresh page. On main
        (54e313bd) "Traduzir seleção com DeepL" kept its label and sent the selection to Google Translate."""
        # The engine's own idle suspension, called now: it declines while a listener's answer is pending, once.
        stopped = "return WebExtensionPolicy.getByID('shell@nulavio.net').extension.backgroundState;"
        stop = (
            "const ext = WebExtensionPolicy.getByID('shell@nulavio.net').extension;"
            " if (ext.backgroundState !== 'stopped') { await ext.terminateBackground(); } return ext.backgroundState;"
        )

        def suspend() -> None:
            self.assertTrue(harness.wait_until(lambda: self.sv(stop).get("ok") == "stopped", 20), self.sv(stop))

        # Each page below starts afresh, so both draw their first drawing: on main its items had the same ids
        # (`nulavio-svc-1-<i>`), and the second page's map gave the first page's items to other services.
        # No service left from an earlier test, drawn by the page that lives now, before it is suspended.
        self.assertEqual(self.open_menu_on_text(services=[]), [], self.m.chrome(DRAWN))
        self.m.chrome(CLOSE_MENU)
        suspend()
        self.ok("return SV.NulavioServices.addTranslator({key: 'deepl'});")
        self.ok("return SV.NulavioServices.addTranslator({key: 'google'});")
        deepl, google = "Traduzir seleção com DeepL", "Traduzir seleção com Google Translate"
        self.assertEqual(sorted(i["label"] for i in self.open_menu_on_text(services=[deepl, google])), [deepl, google])
        first = self.m.chrome(DRAWN)  # for a failure's message: the first page's items
        self.m.chrome(CLOSE_MENU)
        self.m.chrome(GUARD_START, [list(WATCHED)])
        self.addCleanup(self.m.chrome, GUARD_STOP)
        tabs = self.m.chrome("return gBrowser.tabs.length;")
        self.addCleanup(
            self.m.chrome, "while (gBrowser.tabs.length > arguments[0]) gBrowser.removeTab(gBrowser.tabs.at(-1));", [tabs]
        )
        suspend()
        # DeepL removed with Settings' own button.
        DOC = "const d = gBrowser.selectedBrowser.contentDocument;"
        self.m.navigate("about:preferences#languages")
        click = DOC + "const el = d?.querySelector(arguments[0]); if (!el) return false; el.click(); return true;"
        remove = '#nulavio-translate-added moz-button[data-service="deepl"]'
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(click, [remove]), 20))
        listed = lambda: [t["id"] for t in self.ok("return SV.NulavioServices.translators();")]  # noqa: E731
        self.assertTrue(harness.wait_until(lambda: listed() == ["google"], 10), listed())
        # Otherwise the change reached a live page, and this test would check nothing.
        self.assertEqual(self.m.chrome(stopped), "stopped", "the change woke the Shell's page")
        # The menu wakes the page, which draws the list as it is now: this same open menu is drawn again, without the
        # item the earlier page drew for DeepL and with Google Translate's (CodeRabbit on #1153). A stale item's click
        # sends nothing either way: tests/unit/test_service_menu.py.
        self.show("/service-links")
        self.m.execute(
            "const p = document.getElementById('text'); const r = document.createRange(); r.selectNodeContents(p);"
            "getSelection().removeAllRanges(); getSelection().addRange(r);"
        )
        self.addCleanup(self.m.chrome, CLOSE_MENU)
        self.m.context_click("#text")
        self.assertTrue(harness.wait_until(self.m.menu_open, 10))
        shown = (first, self.m.chrome(DRAWN))  # for a failure's message: what the menus showed

        def labels() -> list[str]:
            return sorted(label for _, label, hidden in self.m.chrome(DRAWN)["items"] if not hidden)

        redrawn = harness.wait_until(lambda: self.m.menu_open() and labels() == [google], 10)
        self.assertTrue(redrawn, (shown, self.m.menu_open(), self.m.chrome(DRAWN)))
        self.assertFalse(
            harness.wait_until(lambda: self.m.chrome(GUARD_SEEN), 2),
            f"the menu sent to {self.m.chrome(GUARD_SEEN)}; shown: {shown}; now: {self.m.chrome(DRAWN)}",
        )
        clicked = (shown, self.m.chrome(DRAWN))
        self.assertEqual(self.m.chrome("return gBrowser.tabs.length;"), tabs, clicked)
        # The woken page drew the list as it is now: Google Translate's item only, which sends to Google Translate.
        self.m.chrome(CLOSE_MENU)
        drawn = self.open_menu_on_text(services=[google]) or self.m.chrome(DRAWN)
        self.assertEqual([i["label"] for i in drawn if isinstance(i, dict)], [google], (drawn, clicked))
        self.activate(google, self.open_menu_on_text)
        self.assertTrue(
            harness.wait_until(lambda: self.m.chrome("return gBrowser.tabs.length;") == tabs + 1, 10), self.m.chrome(DRAWN)
        )
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(GUARD_SEEN), 10))
        seen = self.m.chrome(GUARD_SEEN)
        want = f"https://translate.google.com/?sl=auto&tl=pt&text={enc('Olá & mundo/?#')}&op=translate"
        self.assertEqual(seen, [want], seen)

    def test_09_a_saved_long_libretranslate_instance_can_be_opened(self):
        # Simulate a preference saved before the fix. The escaped path makes its item ID exceed 300 characters.
        path = "é" * 60
        base = "https://lt.invalid/" + path
        saved = [{"key": "libretranslate", "base": base}]
        self.m.chrome("Services.prefs.setStringPref('nulavio.services.translate', JSON.stringify(arguments[0]));", [saved])
        canonical = f"https://lt.invalid/{enc(path)}/"
        item_id = f"translate-selection|libretranslate:{canonical}"
        self.assertGreater(len(item_id), 300)
        self.assertEqual([item["id"] for item in self.ok("return SV.NulavioServices.menu();")], [item_id])

        self.m.chrome(GUARD_START, [["lt.invalid"]])
        self.addCleanup(self.m.chrome, GUARD_STOP)
        # Catch the handoff to the browser before it creates a tab or attempts any network request.
        self.m.chrome(
            "window.originalServicesOpen = window.openTrustedLinkIn;"
            "window.servicesOpened = []; window.openTrustedLinkIn = (url, where) => window.servicesOpened.push([url, where]);"
        )
        self.addCleanup(
            self.m.chrome,
            "window.openTrustedLinkIn = window.originalServicesOpen; delete window.originalServicesOpen;"
            "delete window.servicesOpened;",
        )
        label = "Traduzir seleção com LibreTranslate (lt.invalid)"

        def usable(items: list[dict]) -> bool:
            return any(i["label"] == label and i["shown"] and not i["disabled"] for i in items)

        self.assertTrue(usable(self.open_menu_on_text(services=[label])), self.m.chrome(DRAWN))
        opened = "return window.servicesOpened.slice();"
        self.assertEqual(self.m.chrome(opened), [])
        self.activate(label, self.open_menu_on_text)
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(opened), 10), self.m.chrome(DRAWN))
        self.assertEqual(
            self.m.chrome(opened),
            [[f"{canonical}?source=auto&target=pt#q={enc('Olá & mundo/?#')}", "tab"]],
        )
        self.assertEqual(self.m.chrome(GUARD_SEEN), [])


@unittest.skipUnless(
    harness.nulavio_engine() and os.environ.get("NULAVIO_NETWORK_TESTS") == "1",
    "on-device translation downloads its models from Mozilla's servers (NULAVIO_NETWORK_TESTS=1)",
)
class OnDeviceTranslationTest(unittest.TestCase):
    """#156: the engine's own translation, on the device, works on the Nulavio build, English to Portuguese and back,
    and what it downloads comes from the hosts docs/security/new-profile-connections.md lists."""

    def test_01_english_to_portuguese_and_back(self):
        session = harness.GeckoProfileSession(name="Pessoal")
        self.addCleanup(session.cleanup)
        m = session.start()
        server = harness.FixtureServer()
        server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        m.chrome(
            "window.nulavioHosts = new Set(); Services.obs.addObserver({ observe(s) {"
            " try { window.nulavioHosts.add(s.QueryInterface(Ci.nsIChannel).URI.host); } catch (e) {} } },"
            " 'http-on-modify-request');"
        )
        m.navigate(server.url("/english-page"))
        before = m.execute("return document.getElementById('text').textContent;")
        translate = (
            "gBrowser.selectedBrowser.browsingContext.currentWindowGlobal.getActor('Translations')"
            ".translate({sourceLanguage: arguments[0], targetLanguage: arguments[1]}, false); return true;"
        )
        m.chrome(translate, ["en", "pt"])
        changed = harness.wait_until(lambda: m.execute("return document.getElementById('text').textContent;") != before, 240)
        self.assertTrue(changed, "the page was not translated")
        print("pt:", m.execute("return document.getElementById('text').textContent;"))
        hosts = set(m.chrome("return [...window.nulavioHosts];")) - {"127.0.0.1", "localhost"}
        # The models come from Remote Settings; the engine's other background traffic of the same minutes (the
        # content filter's lists, for one) is on the documented list too. Nothing else may appear.
        doc = Path(__file__).resolve().parents[2] / "docs" / "security" / "new-profile-connections.json"
        listed = {host for c in json.loads(doc.read_text(encoding="utf-8"))["connections"] for host in c["hosts"]}
        self.assertIn("firefox-settings-attachments.cdn.mozilla.net", hosts, "the models did not come from Remote Settings")
        self.assertLessEqual(hosts, listed, hosts - listed)


if __name__ == "__main__":
    unittest.main()
