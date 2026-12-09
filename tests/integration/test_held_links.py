"""Pages for a held-back link act only on what the Shell's modules hold. Nulavio build only.

Another installed extension can open any Shell page as a top-level tab, with any query string
(the engine allows a tab to load another extension's page). So the routing pages (ask, blocked)
and the unlock page take no link, rule or site from their address, and the look-alike warning
only the address it checks: the routing and unlock pages get an id the routing module made when
it held the link, and the look-alike page has the passwords module check the address again.

Each test installs a throwaway extension that opens one Shell page with its own parameters, the
way such an extension would, and checks that the page offers nothing it did not get from a module.
The module calls that would open another profile are replaced by recorders, so nothing is started.

Tests 08 to 10 (#670): a link another program sends that routing holds or lets stay, and the page shown for it, open
in a normal window of the profile, a new one when only private windows are open, also when the window used last is a
private one. The command line goes through the routing handler as one from the remote service does (an instance
cannot send one to itself).
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import harness

from marionette import MarionetteError

SHELL = "resource://builtin-addons/nulavio-shell/modules"
PRELUDE = (
    f'const R = ChromeUtils.importESModule("{SHELL}/NulavioRouting.sys.mjs").NulavioRouting;'
    f'const P = ChromeUtils.importESModule("{SHELL}/NulavioProfiles.sys.mjs").NulavioProfiles;'
    f'const W = ChromeUtils.importESModule("{SHELL}/NulavioPasswords.sys.mjs").NulavioPasswords;'
)
ELSEWHERE = "https://elsewhere.example/landing?id=from-the-other-extension"

PAGE = """
if (document.documentElement?.dataset.ready !== 'true') {
  return {ready: false};
}
const seen = e => e && !e.hidden && e.checkVisibility();
return {
  ready: true,
  state: document.body.dataset.state ?? null,
  title: document.title,
  text: document.querySelector('main').textContent,
  url: (seen(document.getElementById('url')) && document.getElementById('url').textContent) || null,
  buttons: [...document.querySelectorAll('button')].filter(seen).map(b => [b.id || b.className, b.textContent.trim()]),
};
"""
PBU = 'const PBU = ChromeUtils.importESModule("resource://gre/modules/PrivateBrowsingUtils.sys.mjs").PrivateBrowsingUtils;'
BROWSER_WINDOWS = "[...Services.wm.getEnumerator('navigator:browser')].filter(w => !w.closed && w.gBrowser)"
WINDOWS = (
    PBU + f"return {BROWSER_WINDOWS}.map(w => ({{private: PBU.isWindowPrivate(w),"
    " tabs: w.gBrowser.browsers.map(b => b.currentURI.spec)}));"
)
TOP_IS_PRIVATE = PBU + "return PBU.isWindowPrivate(Services.wm.getMostRecentBrowserWindow());"
# The routing pages' buttons that name the link's destination (page.js marks them; routing/blocked.html, ask.html).
TARGETS = "return document.querySelectorAll('#actions button[data-target]').length;"


def chrome_async(m, body: str, args=()):
    script = (
        "const done = arguments[arguments.length - 1]; const args = Array.from(arguments).slice(0, -1);"
        f"(async () => {{ {PRELUDE} {body} }})().then(v => done({{ok: v ?? null}}), e => done({{error: e?.code ?? String(e)}}));"
    )
    m.set_context("chrome")
    try:
        return m.execute_async(script, list(args))
    finally:
        m.set_context("content")


@unittest.skipUnless(harness.nulavio_engine(), "the Nulavio build's Shell (NULAVIO_ENGINE)")
class HeldLinksTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.session = harness.GeckoProfileSession(name="Pessoal")
        cls.m = cls.session.start()
        cls.base = cls.m.chrome("return WebExtensionPolicy.getByID('shell@nulavio.net').getURL('');")
        cls.home = cls.m.window_handles()[0]
        cls.other = cls.call("return P.create({name: 'Bancos'});")
        cls.current = cls.call("return (await P.current()).id;")
        # Each profile's directory: a held link names its profile by id and directory (#1105).
        cls.paths = {p["id"]: p["path"] for p in cls.call("return (await P.list()).profiles;")}
        cls.addons = tempfile.TemporaryDirectory(prefix="nulavio-held-")
        cls.count = 0

    @classmethod
    def tearDownClass(cls):
        try:
            cls.session.cleanup()
        finally:
            cls.addons.cleanup()

    @classmethod
    def call(cls, body: str, *args):
        result = chrome_async(cls.m, body, args)
        if "error" in result:
            raise AssertionError(f"call failed: {result['error']}")
        return result["ok"]

    def setUp(self):
        # Recorders instead of what would open another profile or switch to one.
        self.call(
            "R.__calls = []; R.openIn = async (...a) => { R.__calls.push(['openIn', ...a]); return {action: 'delivered'}; };"
            "P.__calls = []; P.switchTo = async (...a) => { P.__calls.push(['switchTo', ...a]); return {action: 'delivered'}; };"
        )

    def tearDown(self):
        self.m.switch_to(self.home)
        self.call("delete R.openIn; delete R.__calls; delete P.switchTo; delete P.__calls;")

    def message(self, key: str) -> str:
        return self.m.execute("return browser.i18n.getMessage(arguments[0]);", [key])

    def calls(self) -> list:
        return self.call("return [...R.__calls, ...P.__calls];")

    def open_from_another_extension(self, page: str) -> dict:
        """Install an extension that opens `page` (a Shell path with its query) in a new tab, and go to that tab."""
        type(self).count += 1
        directory = Path(self.addons.name) / f"opener-{self.count}"
        directory.mkdir()
        (directory / "manifest.json").write_text(
            json.dumps(
                {
                    "manifest_version": 2,
                    "name": "Opener",
                    "version": "1.0",
                    "browser_specific_settings": {"gecko": {"id": f"opener-{self.count}@example.invalid"}},
                    "background": {"scripts": ["background.js"]},
                }
            )
        )
        (directory / "background.js").write_text(f"browser.tabs.create({{url: {json.dumps(self.base + page)}}});\n")
        before = set(self.m.window_handles())
        self.m.install_addon(str(directory), temporary=True)
        opened = harness.wait_until(lambda: set(self.m.window_handles()) - before, timeout=20)
        self.assertTrue(opened, "the other extension opened no tab")
        self.m.switch_to(next(iter(opened)))
        path = page.split("?", 1)[0]
        # The engine loads the Shell's page for the other extension: the scenario these pages must withstand.
        self.assertTrue(harness.wait_until(lambda: self.m.current_url().startswith(self.base + path), 20), self.m.current_url())
        state = harness.wait_until(lambda: (s := self.m.execute(PAGE))["ready"] and s, timeout=20)
        self.assertTrue(state, self.m.execute(PAGE))
        return state

    def press_every_button(self) -> None:
        """Click each button that could open something elsewhere (not "open here", "don't open" or "close"). A page
        that closes its tab after a click has done what the click asked: what it called is in the recorders."""
        for index in range(len(self.m.execute(PAGE)["buttons"])):
            try:
                self.m.execute(
                    "const b = [...document.querySelectorAll('#actions button, #alternatives button, #go-real')]"
                    ".filter(e => !e.hidden && e.checkVisibility() && !e.disabled"
                    " && !/Abrir aqui|Open here|Não abrir|Don.t open|Fechar|Close/.test(e.textContent))[arguments[0]];"
                    "b?.click();",
                    [index],
                )
            except MarionetteError:
                return  # the tab was closed

    def test_00_the_page_snapshot_waits_for_the_document(self):
        early_states = self.m.execute(
            "const page = document.implementation.createHTMLDocument();"
            "const root = page.documentElement;"
            "root.remove();"
            f"const snapshot = function(document) {{ {PAGE} }};"
            "const withoutRoot = snapshot(page);"
            "page.append(root);"
            "root.replaceChildren();"
            "return [withoutRoot, snapshot(page)];"
        )
        self.assertEqual(early_states, [{"ready": False}, {"ready": False}])

    def test_01_the_blocked_page_offers_no_other_profile_from_its_address(self):
        page = self.open_from_another_extension(
            f"routing/blocked.html?by=default&why=launch&p={self.other}&u={ELSEWHERE.replace('&', '%26')}"
        )
        self.press_every_button()
        self.assertFalse(harness.wait_until(self.calls, timeout=3), self.calls())
        self.assertNotIn("Bancos", page["text"], page)
        self.assertIsNone(page["url"], page)

    def test_02_the_ask_page_takes_no_rule_and_address_from_its_address(self):
        rule = self.call(
            "return R.addRule({site: 'banco.example', match: 'host', action: 'ask', profileId: args[0]});", self.other
        )
        try:
            page = self.open_from_another_extension(f"routing/ask.html?u={ELSEWHERE.replace('&', '%26')}&r={rule}")
            self.press_every_button()
            self.assertFalse(harness.wait_until(self.calls, timeout=3), self.calls())
            self.assertNotIn("Bancos", page["text"], page)
            self.assertIsNone(page["url"], page)
            rules = self.call("return (await R.state()).rules;")
            self.assertEqual([r["action"] for r in rules if r["id"] == rule], ["ask"], "the rule was changed")
        finally:
            self.call("await R.removeRule(args[0]);", rule)

    def test_03_the_unlock_page_opens_no_address_from_its_address(self):
        page = self.open_from_another_extension(f"vault/unlock.html?p={self.other}&u={ELSEWHERE.replace('&', '%26')}")
        self.press_every_button()
        harness.wait_until(self.calls, timeout=3)
        self.assertEqual([c for c in self.calls() if c[0] == "openIn"], [], "an address from the page's own address was opened")
        self.assertNotIn("elsewhere.example", page["text"], page)
        self.assertIsNone(page["url"], page)

    def test_04_the_look_alike_warning_names_only_what_the_module_finds(self):
        page = self.open_from_another_extension(
            "passwords/lookalike.html?url=https%3A%2F%2Fbanco.example%2Flogin&site=banco.example&similar=elsewhere.example"
        )
        self.assertEqual(page["state"], "invalid", page)  # no saved login in this profile: nothing to compare
        self.assertNotIn("elsewhere.example", page["text"], page)
        # The tab's title is the page's one title, as with a pair: another extension can read a tab's title.
        self.assertEqual(page["title"], self.message("lookalikeTitle"), page)
        self.assertEqual(self.call("return W.listConfirmed();"), [])

    def test_05_a_held_link_is_shown_only_on_its_own_page_and_for_its_own_profile(self):
        path = self.paths[self.current]
        held = self.call(
            "return R.hold('vault/unlock.html', {u: args[0], p: args[1], path: args[2]});",
            "https://held.example/page",
            self.current,
            path,
        )
        # The unlock page's own `p` names another profile: the held record decides, and its send names the directory.
        page = self.open_from_another_extension(f"vault/unlock.html?p={self.other}&h={held}")
        self.assertEqual(page["url"], "https://held.example/page", page)
        self.assertEqual(page["state"], "not-locked", page)
        self.m.execute("document.querySelector('#alternatives button').click();")
        self.assertTrue(harness.wait_until(self.calls, timeout=10))
        self.assertEqual(self.calls(), [["openIn", self.current, "https://held.example/page", path]])
        self.m.switch_to(self.home)
        self.call("R.__calls.length = 0;")
        # The same id on another kind of page shows nothing it could act on.
        page = self.open_from_another_extension(f"routing/blocked.html?h={held}")
        self.assertIsNone(page["url"], page)
        self.press_every_button()
        self.assertFalse(harness.wait_until(self.calls, timeout=3), self.calls())

    def test_06_with_a_saved_login_the_warning_shows_and_remembers_only_the_modules_pair(self):
        real, fake = "https://paypal.example", "https://paypa1.example/login"  # the pair test_passwords uses
        self.call(
            "const info = Cc['@mozilla.org/login-manager/loginInfo;1'].createInstance(Ci.nsILoginInfo);"
            "info.init(args[0], args[0], null, 'tester', 'artificial-pass-1', 'username', 'password');"
            "await Services.logins.addLoginAsync(info);",
            real,
        )
        try:
            self.assertEqual(
                self.call("return W.checkLogin(args[0]);", fake),
                {"suspicious": True, "site": "paypa1.example", "similar": "paypal.example"},
            )
            # The page's own `site` and `similar` name another pair.
            page = self.open_from_another_extension(
                f"passwords/lookalike.html?url={quote(fake, safe='')}&site=elsewhere.example&similar=elsewhere.example"
            )
            self.assertEqual(page["state"], "ready", page)
            self.assertIn("paypal.example", page["text"], page)
            self.assertNotIn("elsewhere.example", page["text"], page)
            self.assertEqual(page["title"], self.message("lookalikeTitle"), page)  # the same title as with nothing to compare
            self.m.execute("document.getElementById('continue').click();")
            self.m.switch_to(self.home)  # the tab goes on to the address it was opened for
            confirmed = harness.wait_until(lambda: self.call("return W.listConfirmed();"), timeout=10)
            self.assertEqual(confirmed, [{"site": "paypa1.example", "similar": "paypal.example"}])
        finally:
            self.m.switch_to(self.home)
            self.call(
                "W.removeConfirmed('paypa1.example', 'paypal.example');"
                "for (const login of await Services.logins.getAllLogins()) { await Services.logins.removeLoginAsync(login); }"
            )

    def test_07_the_default_destination_page_tries_again_only_the_profile_it_held(self):
        path = self.paths[self.other]
        held = self.call(
            "return R.hold('routing/blocked.html', {u: args[0], p: args[1], path: args[2], why: 'launch', by: 'default'});",
            "https://held.example/default",
            self.other,
            path,
        )
        page = self.open_from_another_extension(f"routing/blocked.html?h={held}&p={self.current}")
        self.assertEqual(page["url"], "https://held.example/default", page)
        self.assertIn("Bancos", page["buttons"][0][1], page)  # "try again" names the held link's profile
        self.m.execute("document.querySelector('#actions button').click();")
        self.m.switch_to(self.home)  # the page closes its tab after the call
        self.assertTrue(harness.wait_until(self.calls, timeout=10))
        self.assertEqual(self.calls(), [["openIn", self.other, "https://held.example/default", path]])

    def test_07b_a_rules_try_again_is_bound_to_the_profile_the_link_was_held_for(self):
        """#1130 review: the blocked page looked the rule's profile up by the rule alone, so a profile that got the id
        after the link was held there (or a rule stored without a directory) was offered "Try again" with the link.
        Held for another directory than the rule's profile has now, the page offers no profile; held for it, "Try
        again" sends with that directory."""
        rule = self.call(
            "return R.addRule({site: 'banco.example', match: 'host', action: 'open-in', profileId: args[0]});", self.other
        )
        hold = "return R.hold('routing/blocked.html', {u: args[0], r: args[1], p: args[2], path: args[3], why: 'launch'});"
        try:
            url = "https://banco.example/replaced"
            held = self.call(hold, url, rule, self.other, self.paths[self.other] + "-deleted")
            page = self.open_from_another_extension(f"routing/blocked.html?h={held}")
            self.assertEqual(page["url"], url, page)
            self.assertNotIn("Bancos", page["text"], page)
            self.assertEqual([b[0] for b in page["buttons"]], ["button button--secondary", "button button--quiet"], page)
            # No button names a destination: the two left open the link here or close the tab, so none is clicked
            # (OpenCodeReview round 2: clicking "Open in Pessoal anyway" loaded the address in the test's profile).
            self.assertEqual(self.m.execute(TARGETS), 0, page)
            self.m.switch_to(self.home)
            url = "https://banco.example/held"
            held = self.call(hold, url, rule, self.other, self.paths[self.other])
            page = self.open_from_another_extension(f"routing/blocked.html?h={held}")
            self.assertIn("Bancos", page["buttons"][0][1], page)  # "try again"
            self.assertEqual(self.m.execute(TARGETS), 1, page)
            self.m.execute("document.querySelector('#actions button').click();")
            self.m.switch_to(self.home)
            self.assertTrue(harness.wait_until(self.calls, timeout=10))
            self.assertEqual(self.calls(), [["openIn", self.other, url, self.paths[self.other]]])
        finally:
            self.m.switch_to(self.home)
            self.call("await R.removeRule(args[0]);", rule)

    def test_07d_a_link_held_for_a_refusal_at_the_staging_path_says_it(self):
        """#1389: routing holds a rule's or the default destination's link as "launch" (could not be opened) when its
        profile is refused at `P.plaintext-migrating`, and the page said only that: the refusal's words came only from
        "Try again", which fails the same way. The held link keeps the code of that refusal now (only the three codes
        of the staging path), and the page says its words after its own lead."""
        rule = self.call(
            "return R.addRule({site: 'refused.example', match: 'host', action: 'open-in', profileId: args[0]});", self.other
        )
        hold = (
            "return R.hold('routing/blocked.html',"
            " {u: args[0], r: args[1], p: args[2], path: args[3], why: 'launch', by: args[4], code: args[5]});"
        )
        explain = "return document.getElementById('explain').textContent;"
        word = "return browser.i18n.getMessage(arguments[0], arguments[1]);"
        try:
            path = self.paths[self.other]
            for by, code, lead in (
                (None, "staging-refused", "routingBlockedRefused"),
                ("default", "staging-unproven", "routingBlockedRefusedDefault"),
                (None, "migrating", "routingBlockedLaunch"),  # not kept: "could not be opened", as before
            ):
                with self.subTest(by=by, code=code):
                    url = "https://refused.example/held"
                    held = self.call(hold, url, None if by else rule, self.other, path, by, code)
                    page = self.open_from_another_extension(f"routing/blocked.html?h={held}")
                    words = self.m.execute(word, [lead, ["refused.example", "Bancos"]])
                    if code != "migrating":
                        words += " " + self.m.execute(word, [f"err_{code.replace('-', '_')}", []])
                    self.assertEqual(self.m.execute(explain), words, page)
                    self.assertIn("Bancos", page["buttons"][0][1], page)  # "Try again" stays
                    self.m.switch_to(self.home)
            self.assertEqual(self.calls(), [], "nothing was sent")
        finally:
            self.m.switch_to(self.home)
            self.call("await R.removeRule(args[0]);", rule)

    def test_07c_remember_is_kept_only_for_a_link_that_went(self):
        """#1130 review: "Remember" made the rule "open in" before the send, so a send refused as "invalid-profile" (its
        profile replaced since) still left a rule that sent the next links unasked."""
        rule = self.call(
            "return R.addRule({site: 'banco.example', match: 'host', action: 'ask', profileId: args[0]});", self.other
        )
        self.call(
            "R.openIn = async (...a) => { R.__calls.push(['openIn', ...a]);"
            " throw Object.assign(new Error('invalid-profile'), {code: 'invalid-profile'}); };"
        )
        try:
            held = self.call("return R.hold('routing/ask.html', {u: args[0], r: args[1]});", "https://banco.example/ask", rule)
            page = self.open_from_another_extension(f"routing/ask.html?h={held}")
            self.assertIn("Bancos", page["buttons"][0][1], page)  # "Open in Bancos"
            self.m.execute("document.getElementById('remember').checked = true;")
            self.m.execute("document.querySelector('#actions button').click();")
            self.assertTrue(harness.wait_until(self.calls, timeout=10))
            self.assertEqual(self.calls(), [["openIn", self.other, "https://banco.example/ask", self.paths[self.other]]])
            # The click is over once the page shows the refusal and gives its buttons back: "Remember" was saved
            # before the send on `main`, so by then a remembered rule would read "open in".
            refused = (
                "const s = document.getElementById('status');"
                " return s?.dataset.level === 'error' && s.textContent === arguments[0]"
                " && !document.querySelector('#actions button').disabled;"
            )
            gone = self.message("err_invalid_profile")
            self.assertTrue(harness.wait_until(lambda: self.m.execute(refused, [gone]), timeout=10), self.m.execute(PAGE))
            rules = self.call("return (await R.state()).rules;")
            self.assertEqual([r["action"] for r in rules if r["id"] == rule], ["ask"], "a refused send was remembered")
            # OpenCodeReview round 2: the refusal says the profile is gone, so the button that names it goes too and
            # a click cannot repeat the refusal; "open here" and "don't open" stay.
            page = self.m.execute(PAGE)
            self.assertEqual(self.m.execute(TARGETS), 0, page)
            self.assertFalse([b for b in page["buttons"] if "Bancos" in b[1]], page)
            self.assertEqual([b[0] for b in page["buttons"]], ["button button--secondary", "button button--quiet"], page)
            # #1170: the rest of the page stops naming it too, as for a missing destination: no route card, "why" or
            # "Remember" (unchecked, so "open here" saves nothing), and the explanation says the profile is gone.
            missing = self.m.execute("return browser.i18n.getMessage('routingAskMissing', ['banco.example']);")
            drawn = (
                "const id = n => document.getElementById(n);"
                " return {explain: id('explain').textContent, route: id('route').hidden, why: id('why').hidden,"
                " remember: id('remember-field').hidden, checked: id('remember').checked,"
                " names: document.querySelector('main').textContent.includes('Bancos')};"
            )
            self.assertEqual(
                self.m.execute(drawn),
                {"explain": missing, "route": True, "why": True, "remember": True, "checked": False, "names": False},
            )
        finally:
            self.m.switch_to(self.home)
            self.call("await R.removeRule(args[0]);", rule)

    def test_07d_a_choice_not_saved_after_the_link_went_is_said_as_such(self):
        """OpenCodeReview round 2 on #1130: "Remember" is saved after the send, so a rule removed meanwhile made the
        page show "not found" for a link that had gone, and leave only "Don't open". It now says the link went and
        the choice was not saved, and its one button left closes the tab."""
        rule = self.call(
            "return R.addRule({site: 'banco.example', match: 'host', action: 'ask', profileId: args[0]});", self.other
        )
        self.call("R.setRuleAction = async () => { throw Object.assign(new Error('not-found'), {code: 'not-found'}); };")
        try:
            held = self.call("return R.hold('routing/ask.html', {u: args[0], r: args[1]});", "https://banco.example/ask", rule)
            page = self.open_from_another_extension(f"routing/ask.html?h={held}")
            self.assertIn("Bancos", page["buttons"][0][1], page)  # "Open in Bancos"
            self.m.execute("document.getElementById('remember').checked = true;")
            self.m.execute("document.querySelector('#actions button').click();")
            self.assertTrue(harness.wait_until(self.calls, timeout=10))
            self.assertEqual(self.calls(), [["openIn", self.other, "https://banco.example/ask", self.paths[self.other]]])
            said = self.m.execute("return browser.i18n.getMessage('routingRememberNotSaved', ['Bancos', 'banco.example']);")
            close = self.message("warnCloseTab")
            shown = (
                "const s = document.getElementById('status');"
                " const open = [...document.querySelectorAll('#actions button')].filter(b => !b.disabled);"
                " return s?.dataset.level === 'error' && s.textContent === arguments[0]"
                " && open.length === 1 && open[0].textContent === arguments[1];"
            )
            self.assertTrue(harness.wait_until(lambda: self.m.execute(shown, [said, close]), timeout=10), self.m.execute(PAGE))
        finally:
            self.m.switch_to(self.home)
            self.call("delete R.setRuleAction;")
            self.call("await R.removeRule(args[0]);", rule)

    # -- #670: never in a private window -------------------------------------------------------------

    def windows(self) -> list[dict]:
        return self.m.chrome(WINDOWS)

    def open_private_window(self) -> None:
        """Open a private window and leave it the window used last, where the link once opened."""
        before = set(self.m.window_handles())
        self.m.chrome("OpenBrowserWindow({private: true});")
        opened = harness.wait_until(lambda: set(self.m.window_handles()) - before, timeout=20)
        self.assertTrue(opened, "no private window opened")
        self.m.switch_to(next(iter(opened)))
        self.assertTrue(harness.wait_until(lambda: self.m.current_url() == "about:privatebrowsing", timeout=20))
        self.m.chrome("window.focus();")
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(TOP_IS_PRIVATE), timeout=10), self.windows())

    def close_private_windows(self) -> None:
        self.m.switch_to(self.home)
        self.m.chrome(PBU + f"for (const w of {BROWSER_WINDOWS}) {{ if (PBU.isWindowPrivate(w)) {{ w.close(); }} }}")
        self.assertTrue(harness.wait_until(lambda: not any(w["private"] for w in self.windows()), timeout=20))

    def from_another_app(self, url: str, state: str = "STATE_REMOTE_EXPLICIT") -> int:
        """A command line with one link, through the routing handler; what is left of it for the browser."""
        return self.call(
            f"const line = Cu.createCommandLine([args[0]], null, Ci.nsICommandLine.{state});"
            "R.handleCommandLine(line); return line.length;",
            url,
        )

    def tabs_showing(self, needle: str) -> list[tuple[bool, str]]:
        """(private, address) of every tab whose address contains `needle`."""
        return [(w["private"], u) for w in self.windows() for u in w["tabs"] if needle in u]

    def test_08_an_asked_link_from_another_app_is_asked_in_a_normal_window(self):
        rule = self.call(
            "return R.addRule({site: 'pedido.example', match: 'host', action: 'ask', profileId: args[0]});", self.other
        )
        try:
            self.open_private_window()
            earlier = self.tabs_showing("/routing/ask.html")  # the pages test 02 had another extension open
            self.assertEqual(self.from_another_app("https://pedido.example/asked"), 0, "the link was left to the browser")
            new = lambda: [tab for tab in self.tabs_showing("/routing/ask.html") if tab not in earlier]  # noqa: E731
            shown = harness.wait_until(new, timeout=20)
            self.assertTrue(shown, self.windows())
            self.assertEqual([private for private, _ in shown], [False], self.windows())
            held = shown[0][1].split("h=", 1)[1]
            self.assertEqual(
                self.call("const h = R.held(args[0], 'routing/ask.html'); return [h.u, h.src];", held),
                ["https://pedido.example/asked", "app"],
            )
            self.assertFalse([u for w in self.windows() for u in w["tabs"] if "//pedido.example" in u], "the site was loaded")
        finally:
            self.close_private_windows()
            self.call("await R.removeRule(args[0]);", rule)

    def test_09_a_held_link_that_stays_opens_in_a_normal_window(self):
        """A link that arrives with the start of the browser waits for the rules; with none for it, it opens here."""
        with harness.FixtureServer() as server:
            url = server.url("/page/held-stays")
            try:
                self.open_private_window()
                self.assertEqual(self.from_another_app(url, "STATE_INITIAL_LAUNCH"), 0, "the link was not held")
                self.assertTrue(harness.wait_until(lambda: self.tabs_showing("/page/held-stays"), timeout=20), self.windows())
                self.assertEqual(self.tabs_showing("/page/held-stays"), [(False, url)], self.windows())
                time.sleep(1)
                self.assertEqual(len(server.requests_to("/page/held-stays")), 1)
            finally:
                self.close_private_windows()

    def test_10_with_only_private_windows_a_normal_window_is_opened(self):
        """The last test of the class: it closes the window the session started with."""
        rule = self.call(
            "return R.addRule({site: 'banco.example', match: 'host', action: 'ask', profileId: args[0]});", self.other
        )
        try:
            self.open_private_window()
            self.m.chrome(PBU + f"for (const w of {BROWSER_WINDOWS}) {{ if (!PBU.isWindowPrivate(w)) {{ w.close(); }} }}")
            self.assertTrue(harness.wait_until(lambda: all(w["private"] for w in self.windows()), timeout=20), self.windows())
            before = set(self.m.window_handles())
            self.assertEqual(self.from_another_app("https://banco.example/alone"), 0)
            opened = harness.wait_until(lambda: [w for w in self.windows() if not w["private"]], timeout=30)
            self.assertTrue(opened, self.windows())
            self.assertEqual(len(opened), 1, self.windows())
            self.assertTrue(harness.wait_until(lambda: self.tabs_showing("/routing/ask.html"), timeout=20), self.windows())
            self.assertEqual([private for private, _ in self.tabs_showing("/routing/ask.html")], [False], self.windows())
            # The window opened for the page shows only the page, as the engine's own handler opens one for a link.
            self.assertEqual(len(next(w for w in self.windows() if not w["private"])["tabs"]), 1, self.windows())
            # The session goes on from the new window.
            type(self).home = next(iter(set(self.m.window_handles()) - before))
        finally:
            handles = self.m.window_handles()
            if self.home in handles:
                self.close_private_windows()
            elif handles:  # it failed after closing the first window: tearDown needs one that is still open
                type(self).home = handles[0]
            self.call("await R.removeRule(args[0]);", rule)


if __name__ == "__main__":
    unittest.main()
