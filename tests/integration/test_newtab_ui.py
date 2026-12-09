"""The new tab says where you are (UX4, audit SPA-14/23). Nulavio build only.

"Você está em {perfil}" with its state in words, one line of facts (what needs attention, by
name), the rules that open sites here, and the rest one click away in "Detalhes" and "Atalhos
e ajuda". Nothing on the page is a live region at load. Captures go to the test artifacts.
"""

from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import harness

PROFILES = 'ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioProfiles.sys.mjs").NulavioProfiles'
ROUTING = 'ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioRouting.sys.mjs").NulavioRouting'
SEARCH = 'ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioSearch.sys.mjs").NulavioSearch'
UBLOCK = "uBlock0@raymondhill.net"
# #934: the line under the search field that says where an engine that is not curated sends searches.
SEARCH_TO = """
const input = document.getElementById('search-input');
const to = document.getElementById('search-to');
return {
  text: to.hidden ? null : to.textContent,
  shown: !to.hidden && to.getBoundingClientRect().height > 0,
  cut: to.scrollWidth > to.clientWidth,
  describedBy: input.getAttribute('aria-describedby'),
  error: document.getElementById('search-error').textContent,
};
"""

STATE = """
const who = document.getElementById('here-who');
const facts = [...document.querySelectorAll('#status [data-status]')].filter(d => !d.closest('[hidden]'));
const summary = document.getElementById('here-summary');
return {
  painted: document.documentElement.dataset.painted,
  who: who.hidden ? null : {
    label: who.querySelector('.here__label')?.textContent,
    name: who.querySelector('.here__name')?.textContent,
    states: [...who.querySelectorAll('.badge--security')].map(b => b.dataset.state),
    text: who.textContent,
  },
  summary: {level: summary.dataset.level, text: summary.textContent},
  mark: getComputedStyle(summary, '::before').content,
  warn: facts.filter(d => d.dataset.level === 'warn').map(d => d.previousElementSibling.textContent),
  detailsOpen: document.getElementById('here-details').open,
  helpOpen: document.getElementById('help').open,
  live: [...document.querySelectorAll('#here [aria-live], #here [role=status], #here [role=alert]')]
    .map(e => ({id: e.id, text: e.textContent})),
  filterLine: document.querySelector('#status [data-status=filter]').textContent,
  routes: document.getElementById('here-routes').hidden ? null : document.getElementById('here-routes').textContent,
  sites: [...document.querySelectorAll('#here-sites li')].map(li => li.textContent),
  settings: !document.getElementById('open-settings').hidden && document.getElementById('open-settings').getAttribute('href'),
  headline: document.querySelector('h1').className,
};
"""


@unittest.skipUnless(harness.nulavio_engine(), "the Nulavio build's Shell (NULAVIO_ENGINE)")
class NewTabHereTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.session = harness.GeckoProfileSession(name="Pessoal")
        cls.m = cls.session.start()
        cls.url = cls.m.chrome("return WebExtensionPolicy.getByID('shell@nulavio.net').getURL('newtab/newtab.html');")
        cls.shots = harness.artifacts_dir() / "newtab-ux4"
        cls.shots.mkdir(parents=True, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        cls.m.chrome("Services.prefs.clearUserPref('ui.systemUsesDarkTheme');")
        cls.session.cleanup()

    def chrome_async(self, body: str, *args):
        script = (
            "const done = arguments[arguments.length - 1]; const args = Array.from(arguments).slice(0, -1);"
            f"(async () => {{ const P = {PROFILES}; const R = {ROUTING}; {body} }})()"
            ".then(done, e => done({error: String(e)}));"
        )
        self.m.set_context("chrome")
        try:
            return self.m.execute_async(script, list(args))
        finally:
            self.m.set_context("content")

    def open(self) -> dict:
        self.m.navigate(self.url)
        self.assertTrue(
            harness.wait_until(lambda: self.m.execute("return document.documentElement?.dataset.ready === 'true';"), 15)
        )
        return self.m.execute(STATE)

    def message(self, key: str, *args: str) -> str:
        return self.m.execute("return browser.i18n.getMessage(arguments[0], arguments[1]);", [key, list(args)])

    def shoot(self, name: str) -> None:
        for dark in (0, 1):
            self.m.chrome("Services.prefs.setIntPref('ui.systemUsesDarkTheme', arguments[0]);", [dark])
            time.sleep(0.4)
            (self.shots / f"{name}-{'dark' if dark else 'light'}.png").write_bytes(self.m.screenshot_png(full=True))
        self.m.chrome("Services.prefs.clearUserPref('ui.systemUsesDarkTheme');")

    def test_01_says_where_you_are_in_one_line(self):
        here = self.chrome_async("return P.here();")
        state = self.open()
        self.assertEqual(state["painted"], "true")
        self.assertEqual(state["who"]["label"], self.message("whereLabel"))
        self.assertEqual(state["who"]["name"], here["name"])
        self.assertEqual(state["who"]["states"], [])  # a plain profile: no state badge, the words instead…
        self.assertIn(self.message("profileUnprotected"), state["who"]["text"])
        self.assertEqual(here["protection"], "plain")
        self.assertEqual(state["headline"], "visually-hidden")  # …and no slogan
        self.assertEqual(state["settings"], "../settings/settings.html")
        if state["warn"]:
            # What needs attention is named in the line, and the details open by themselves.
            self.assertEqual(state["summary"]["level"], "warn")
            self.assertEqual(state["summary"]["text"], self.message("protectionsAttention", ", ".join(state["warn"])))
            self.assertTrue(state["detailsOpen"])
        else:
            self.assertEqual(state["summary"], {"level": "ok", "text": self.message("protectionsOn")})
            # Closed when it started healthy. A filter that was still loading its lists when the page opened has
            # opened them and said its change since (#898): they stay open, as the person may be reading them.
            if not [e["text"] for e in state["live"] if e["id"] == "filter-now" and e["text"]]:
                self.assertFalse(state["detailsOpen"])
            # "Proteções ativas" is a state, not a seal: no check mark before it (audit 2026-11 S-02).
            self.assertEqual(state["mark"], "none")
        # What needs attention, or could not be read, keeps its mark before the words.
        marks = self.m.execute(
            "const s = document.getElementById('here-summary'), was = s.dataset.level, out = {};"
            "for (const level of ['warn', 'unknown']) {"
            "  s.dataset.level = level; out[level] = getComputedStyle(s, '::before').content; }"
            "s.dataset.level = was; return out;"
        )
        self.assertEqual(marks, {"warn": '""', "unknown": '""'})
        self.assertFalse(state["helpOpen"])
        # A live region at load would read the whole status aloud. The one there is the content filter's (#898): empty
        # at load, it says only a change of that one line after the first reading (uBlock Origin may finish loading
        # its lists meanwhile).
        self.assertEqual([e["id"] for e in state["live"]], ["filter-now"], "a live region at load would read the status")
        said = state["live"][0]["text"]
        self.assertTrue(said == "" or said.endswith(f": {state['filterLine']}"), f"more than the filter's change: {said!r}")
        self.shoot("here")

    def test_02_rules_that_open_sites_here(self):
        # A rule needs the profile group (the first extra profile creates it); this also gives
        # this profile its id, which the cached summary must pick up at once.
        current = self.chrome_async("await P.ensureStore(); return (await P.list()).profiles.find(p => p.isCurrent).id;")
        self.assertIsInstance(current, int)
        rule = self.chrome_async(
            "return await R.addRule({site: 'docs.example.org', match: 'host', action: 'open-in', profileId: args[0]});",
            current,
        )
        self.assertIsInstance(rule, str, rule)
        try:
            state = self.open()
            self.assertEqual(state["routes"], self.message("routesHere", "1"))
            self.assertEqual(state["sites"], ["docs.example.org"])
            self.m.execute("document.getElementById('here-details').open = true;")
            self.shoot("routes")
        finally:
            self.chrome_async("await R.removeRule(args[0]);", rule)
        self.assertIsNone(self.open()["routes"])

    def test_03_help_keeps_the_engine_note_one_click_away(self):
        self.open()
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#help > summary")})
        self.assertTrue(self.m.execute("return document.getElementById('help').open;"))
        footer = self.m.execute("return document.querySelector('#help .footer').innerText;")
        self.assertIn(self.message("footer"), footer)  # the engine is named together with "not affiliated"
        self.assertTrue(self.m.execute("return document.querySelectorAll('#help .keys li').length;") >= 5)
        # Each line says the engine's own key (159 moved Add-ons to Ctrl+Shift+F; Ctrl+Shift+A searches tabs).
        shown = self.m.execute(
            "return [...document.querySelectorAll('#help .keys li[data-key]')]"
            ".map(li => [li.dataset.key, [...li.querySelectorAll('kbd')].map(k => k.textContent)]);"
        )
        names = {"accel": "Ctrl", "control": "Ctrl", "shift": "Shift", "alt": "Alt"}
        for key_id, kbds in shown:
            engine = self.m.chrome(
                "const k = document.getElementById(arguments[0]);"
                "return k && [k.getAttribute('modifiers') || '', k.getAttribute('key') || ''];",
                [key_id],
            )
            self.assertIsNotNone(engine, key_id)
            said = [names[m.strip()] for m in engine[0].split(",") if m.strip()] + [engine[1].upper()]
            self.assertEqual(kbds, said, key_id)
        # Nulavio's own keys (UX6) come from the engine's commands, so a changed key shows here too.
        nulavio = self.m.execute(
            "return [...document.querySelectorAll('#nulavio-keys li:not([hidden])')]"
            ".map(li => [li.dataset.command, [...li.querySelectorAll('kbd')].map(k => k.textContent).join('+')]);"
        )
        self.assertEqual(
            sorted(map(tuple, nulavio)),
            [
                ("_execute_action", "Alt+Shift+P"),
                ("lock-profile", "Ctrl+Alt+B"),
                ("open-assistant", "Alt+Shift+A"),
                ("toggle-focus", "Ctrl+Alt+F"),
                ("toggle-immersive", "Ctrl+Alt+I"),
            ],
        )
        self.shoot("help")

    def test_04_a_private_window_says_so(self):
        main = self.m.send("WebDriver:GetWindowHandle")["value"]
        harness.open_private_window(self.m)
        try:
            state = self.open()
            self.assertEqual(state["who"]["states"], ["private"])
            self.assertNotIn("null", state["who"]["text"])
            self.assertNotIn(self.message("profileUnprotected"), state["who"]["text"])  # one state: private
            self.shoot("private")
        finally:
            self.m.send("WebDriver:CloseWindow")
            self.m.switch_to(main)

    # -- first run (audit 2026-11 FR-01) ---------------------------------------------------------

    FIRSTRUN = """
const shown = id => { const e = document.getElementById(id); return e && !e.hidden && !e.hasAttribute('data-gated'); };
const ids = ['firstrun-welcome', 'layout-choice', 'dns-choice', 'firstrun-passwords', 'firstrun-default', 'firstrun-profile',
  'firstrun-done'];
return {
  cards: ids.filter(shown),
  progress: document.getElementById('firstrun-progress').hidden ? null : document.getElementById('firstrun-progress').textContent,
  search: document.querySelector('#search .button').className,
  focused: document.activeElement?.id ?? null,
  done: null,
};
"""

    def first_run(self, done: str = "") -> None:
        """A genuinely new profile's first run, from the step `done` leaves (the harness turns it off)."""
        self.m.chrome(
            "Services.prefs.setStringPref('nulavio.firstrun.done', arguments[0]);"
            "Services.prefs.setBoolPref('nulavio.startpage.shellFirstTab', true);"
            "Services.prefs.setBoolPref('nulavio.layout.choicePending', true);"
            "Services.prefs.setBoolPref('nulavio.dns.chosen', false);",
            [done],
        )
        self.addCleanup(self.m.chrome, "Services.prefs.setStringPref('nulavio.firstrun.done', 'finished,filter-private');")

    def cards(self) -> dict:
        return self.m.execute(self.FIRSTRUN)

    def click(self, element_id: str) -> None:
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element(f"#{element_id}")})

    def wait_card(self, card: str) -> dict:
        found = harness.wait_until(lambda: (lambda c: c if c["cards"] == [card] else None)(self.cards()), 15)
        self.assertTrue(found, self.cards())
        return found

    def test_05_first_run_asks_one_thing_at_a_time_and_never_again(self):
        self.first_run()
        self.open()
        state = self.wait_card("firstrun-welcome")
        self.assertIsNone(state["progress"])
        self.assertIn("button--secondary", state["search"])  # the search waits while the page asks
        facts = self.m.execute("return [...document.querySelectorAll('#firstrun-facts li')].map(li => li.textContent);")
        self.assertIn(self.message("firstrunNothingSent"), facts)
        self.shoot("firstrun-welcome")
        self.click("firstrun-start")
        state = self.wait_card("layout-choice")
        total = int(state["progress"].split()[-1])
        self.assertEqual(state["progress"], self.message("firstrunProgress", "1", str(total)))
        self.assertEqual(state["focused"], "layout-choice-done")  # the next step's first control
        self.shoot("firstrun-layout")
        self.click("layout-choice-done")
        state = self.wait_card("dns-choice")
        self.assertEqual(state["progress"], self.message("firstrunProgress", "2", str(total)))
        # The keyboard follows to the new step, not to the search (QA R6-1).
        self.assertTrue(harness.wait_until(lambda: self.cards()["focused"] == "dns-choice-heading", 5), self.cards())
        self.click("dns-later")
        self.wait_card("firstrun-passwords")
        now = self.m.execute("return document.getElementById('firstrun-passwords-now').textContent;")
        self.assertTrue(now.startswith(self.message("firstrunPasswordsNow", "")[:5]), now)
        self.shoot("firstrun-passwords")
        # A tab opened now resumes at the first step not answered, with the same numbers.
        resumed = self.open() and self.wait_card("firstrun-passwords")
        self.assertEqual(resumed["progress"], self.message("firstrunProgress", "3", str(total)))
        self.click("firstrun-passwords-next")
        # Asked only where they apply: the default browser (xdg-settings answered) and a protected profile
        # (this profile has no password and the Vault can make one).
        for _ in range(total - 3):
            card = harness.wait_until(lambda: next((c for c in self.cards()["cards"] if c != "firstrun-passwords"), None), 15)
            self.assertIn(card, ("firstrun-default", "firstrun-profile"), self.cards())
            self.click(f"{card}-later")
            self.assertTrue(harness.wait_until(lambda card=card: self.cards()["cards"] != [card], 15), self.cards())
        self.wait_card("firstrun-done")
        summary = self.m.execute("return [...document.querySelectorAll('#firstrun-summary dt')].map(dt => dt.textContent);")
        self.assertIn(self.message("firstrunSummaryTabs"), summary)
        self.shoot("firstrun-done")
        self.click("firstrun-finish")
        self.assertTrue(harness.wait_until(lambda: self.cards()["cards"] == [], 10))
        self.assertIn("button--primary", self.cards()["search"])
        self.assertEqual(self.cards()["focused"], "search-input")
        done = self.m.chrome("return Services.prefs.getStringPref('nulavio.firstrun.done');")
        self.assertIn("finished", done.split(","))
        self.assertFalse(self.m.chrome("return Services.prefs.getBoolPref('nulavio.layout.choicePending');"))
        self.assertTrue(self.m.chrome("return Services.prefs.getBoolPref('nulavio.dns.chosen');"))
        self.open()
        self.assertEqual(self.cards()["cards"], [])  # never again

    def test_06_skip_keeps_everything_and_asks_nothing(self):
        self.first_run()
        self.open()
        self.wait_card("firstrun-welcome")
        layout = self.m.chrome("return Services.prefs.getStringPref('sidebar.visibility');")
        self.click("firstrun-skip")
        self.assertTrue(harness.wait_until(lambda: self.cards()["cards"] == [], 10))
        self.assertEqual(self.m.chrome("return Services.prefs.getStringPref('sidebar.visibility');"), layout)
        self.assertFalse(self.m.chrome("return Services.prefs.getBoolPref('nulavio.layout.choicePending');"))
        self.assertTrue(self.m.chrome("return Services.prefs.getBoolPref('nulavio.dns.chosen');"))
        self.assertFalse(self.m.chrome("return Services.prefs.getBoolPref('nulavio.layout.immersive', false);"))  # #240
        self.open()
        self.assertEqual(self.cards()["cards"], [])

    IMMERSIVE = """
const row = document.getElementById('layout-choice-immersive-row');
const input = document.getElementById('layout-choice-immersive');
return { shown: !row.hidden && row.checkVisibility(), checked: input.checked, disabled: input.disabled,
         role: input.getAttribute('role'), text: row.textContent,
         hint: document.getElementById(input.getAttribute('aria-describedby'))?.textContent };
"""

    def test_08_the_layout_step_offers_immersive_with_the_side_tab_list(self):
        """#240: Imersivo next to the arrangements, off, with how to bring the toolbar back; the same pref as Settings;
        not offered with the tabs on top; in the "Tudo pronto" summary when on."""
        pref = "return Services.prefs.getBoolPref('nulavio.layout.immersive', false);"
        self.addCleanup(self.m.chrome, "Services.prefs.clearUserPref('nulavio.layout.immersive');")
        self.first_run()
        self.open()
        self.wait_card("firstrun-welcome")
        self.click("firstrun-start")
        self.wait_card("layout-choice")
        now = harness.wait_until(lambda: (lambda r: r if r["shown"] else None)(self.m.execute(self.IMMERSIVE)), 10)
        self.assertTrue(now, self.m.execute(self.IMMERSIVE))
        self.assertEqual((now["checked"], now["disabled"], now["role"]), (False, False, "switch"))
        self.assertIn(self.message("keyImmersive"), now["text"])
        self.assertIn("Ctrl+L", now["hint"])
        self.assertFalse(self.m.chrome(pref))
        self.click("layout-choice-immersive")
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(pref), 10))
        self.assertTrue(harness.wait_until(lambda: self.m.execute(self.IMMERSIVE)["checked"], 10))
        self.shoot("firstrun-layout-immersive")
        # With the tabs on top the mode is not built (#118): the switch goes, and comes back with the side tab list.
        self.m.execute("const r = document.querySelector('input[name=newtab-layout][value=top]'); r.click();")
        self.assertTrue(
            harness.wait_until(lambda: not self.m.execute(self.IMMERSIVE)["shown"], 15), self.m.execute(self.IMMERSIVE)
        )
        self.m.execute("const r = document.querySelector('input[name=newtab-layout][value=lateral]'); r.click();")
        self.assertTrue(harness.wait_until(lambda: self.m.execute(self.IMMERSIVE)["shown"], 15), self.m.execute(self.IMMERSIVE))
        self.click("layout-choice-done")
        self.wait_card("dns-choice")
        self.click("dns-later")
        self.wait_card("firstrun-passwords")
        self.click("firstrun-passwords-next")
        for _ in range(4):
            if harness.wait_until(lambda: "firstrun-done" in self.cards()["cards"], 3):
                break
            card = next((c for c in self.cards()["cards"] if c in ("firstrun-default", "firstrun-profile")), None)
            if card:
                self.click(f"{card}-later")
        self.wait_card("firstrun-done")
        rows = self.m.execute(
            "return [...document.querySelectorAll('#firstrun-summary div')].map(d => [d.querySelector('dt').textContent,"
            " d.querySelector('dd').textContent]);"
        )
        tabs = dict(rows)[self.message("firstrunSummaryTabs")]
        self.assertEqual(tabs, f"{self.message('layoutLateral')} · {self.message('keyImmersive')}")
        self.click("firstrun-finish")
        self.assertTrue(self.m.chrome(pref))

    def test_07_no_first_run_in_an_ai_workspace_or_a_temporary_profile(self):
        for pref, value in (("nulavio.profile.temporary", True), ("nulavio.ai.workspace", "ag-0123456789ab")):
            with self.subTest(pref=pref):
                self.first_run()
                setter = "setBoolPref" if isinstance(value, bool) else "setStringPref"
                self.m.chrome(f"Services.prefs.{setter}(arguments[0], arguments[1]);", [pref, value])
                try:
                    self.open()
                    self.assertNotIn("firstrun-welcome", self.cards()["cards"])
                finally:
                    self.m.chrome("Services.prefs.clearUserPref(arguments[0]);", [pref])

    def test_09_the_search_box_names_an_engine_that_is_not_curated_with_its_host(self):
        """#828: an engine names itself, so two engines can have names that read the same (here one holds a U+200B ZERO
        WIDTH SPACE) while their searches go to different hosts. The search box names a curated provider alone and any
        other engine with its host; tests/unit/test_engine_in_sentence.py fills the same sentence in both locales."""
        placeholder = "return document.getElementById('search-input').placeholder;"
        # The Shell's page first: its messages are read from it, in the session's language (review of #927).
        self.open()
        empty = self.message("searchPlaceholder")

        def shown() -> str:
            self.open()
            harness.wait_until(lambda: self.m.execute(placeholder) != empty, 10)
            return self.m.execute(placeholder)

        engines = f"return {SEARCH}.list();"
        before = self.m.chrome(engines)
        normal = next(e for e in before if e["isDefault"])
        private = next(e for e in before if e["isDefaultPrivate"])
        # A new profile starts with a curated provider: its name alone, and no line under the field.
        self.assertTrue(normal["provider"], normal)
        self.assertEqual(shown(), self.message("searchWith", f"\u2068{normal['name']}\u2069"))
        line = self.m.execute(SEARCH_TO)
        self.assertEqual((line["text"], line["describedBy"]), (None, None))
        add = f"return {SEARCH}.addCustom({{name: arguments[0], url: arguments[1]}});"
        one = self.m.chrome(add, ["Busca Igual", "https://busca.example/?q=%s"])
        self.addCleanup(self.m.chrome, f"return {SEARCH}.remove(arguments[0]);", [one])
        two = self.m.chrome(add, ["Busca\u200b Igual", "https://other.example/?q=%s"])
        self.addCleanup(self.m.chrome, f"return {SEARCH}.remove(arguments[0]);", [two])
        self.addCleanup(
            self.m.chrome,
            f"return {SEARCH}.setDefault(arguments[0]).then(() => {SEARCH}.setDefault(arguments[1], {{private: true}}));",
            [normal["id"], private["id"]],
        )
        choose = f"return {SEARCH}.choose({{id: arguments[0], privateToo: true}}).then(() => true);"
        seen = {}
        for engine, name, host in ((one, "Busca Igual", "busca.example"), (two, "Busca\u200b Igual", "other.example")):
            with self.subTest(engine=engine):
                self.assertTrue(self.m.chrome(choose, [engine]))
                seen[engine] = shown()
                words = self.message("engineNamedHost", f"\u2068{name}\u2069", host)
                self.assertEqual(seen[engine], self.message("searchWith", words))
                # Both locales put the host after the isolated name.
                self.assertIn(f"\u2068{name}\u2069 ({host})", seen[engine])
                # #934: and on a line of its own under the field, tied to it, which typing does not hide.
                line = self.m.execute(SEARCH_TO)
                self.assertEqual(
                    (line["text"], line["shown"], line["cut"], line["describedBy"]),
                    (self.message("chooseEngineHost", host), True, False, "search-to"),
                )
                self.m.execute(
                    "const i = document.getElementById('search-input'); i.value = 'gatos';"
                    "i.dispatchEvent(new Event('input', {bubbles: true}));"
                )
                self.assertTrue(self.m.execute(SEARCH_TO)["shown"])
        self.assertNotEqual(seen[one].replace("\u200b", ""), seen[two].replace("\u200b", ""))
        self.shoot("search-host")

    def test_11_a_search_goes_only_to_the_engine_shown(self):
        """#934, item 4: the page names the default engine from a read of the list. Replaced in another window (removed
        and added again under the same name, elsewhere) before the page reads it again, a search made then is not sent:
        the line says the new host and the words say nothing was sent; the next search goes to the engine shown.
        tests/unit/test_search_alias.py (NewTabSearchTest) runs the module's check under Node."""
        add = f"return {SEARCH}.addCustom({{name: arguments[0], url: arguments[1]}});"
        before = self.m.chrome(f"return {SEARCH}.list();")
        normal = next(e for e in before if e["isDefault"])
        private = next(e for e in before if e["isDefaultPrivate"])
        self.addCleanup(
            self.m.chrome,
            f"return {SEARCH}.setDefault(arguments[0]).then(() => {SEARCH}.setDefault(arguments[1], {{private: true}}));",
            [normal["id"], private["id"]],
        )
        old = self.m.chrome(add, ["Busca Trocada", "https://antiga.example/?q=%s"])
        self.assertIsInstance(old, str, old)
        self.assertTrue(self.m.chrome(f"return {SEARCH}.choose({{id: arguments[0], privateToo: true}}).then(() => true);", [old]))
        self.open()
        said = self.message("chooseEngineHost", "antiga.example")
        self.assertTrue(harness.wait_until(lambda: self.m.execute(SEARCH_TO)["text"] == said, 10))
        # The page's next read of the list is held back, as when it comes after the search: it gets the list as it was.
        held = (
            f"const S = {SEARCH}; const state = S.state.bind(S); const stale = await state();"
            "S.heldReads = 0; S.state = async () => { S.heldReads++; return stale; }; return true;"
        )
        self.assertIs(self.chrome_async(held), True)
        self.addCleanup(self.m.chrome, f"delete {SEARCH}.state; delete {SEARCH}.heldReads;")
        self.addCleanup(self.m.chrome, f"return {SEARCH}.remove(arguments[0]).catch(() => null);", [old])
        # Replaced in another window: removed, and added again under the same name at another host.
        self.m.chrome(f"return {SEARCH}.remove(arguments[0]);", [old])
        new = self.m.chrome(add, ["Busca Trocada", "https://nova.example/?q=%s"])
        self.assertIsInstance(new, str, new)
        self.addCleanup(self.m.chrome, f"return {SEARCH}.remove(arguments[0]);", [new])
        self.assertTrue(self.m.chrome(f"return {SEARCH}.choose({{id: arguments[0], privateToo: true}}).then(() => true);", [new]))
        # The page's reads after the change (nulavioSearch.onChanged) land, with the list as it was. They stay held until
        # the search is refused: a late read can only give the list as it was, so the page still shows the old engine
        # when the search is made. The refusal puts the live reads back before the page reads the engine again.
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(f"return {SEARCH}.heldReads;"), 10))
        self.assertEqual(self.m.execute(SEARCH_TO)["text"], said)
        refusing = (
            f"const S = {SEARCH}; const search = S.search.bind(S);"
            "S.search = async (...a) => { try { return await search(...a); } catch (e) { delete S.state; throw e; } };"
            "return true;"
        )
        self.assertIs(self.m.chrome(refusing), True)
        self.addCleanup(self.m.chrome, f"delete {SEARCH}.search;")
        submit = (
            "const i = document.getElementById('search-input'); i.value = 'gatos';"
            "document.getElementById('search').requestSubmit();"
        )
        self.m.execute(submit)
        refused = harness.wait_until(lambda: (lambda now: now if now["error"] else None)(self.m.execute(SEARCH_TO)), 10)
        self.assertTrue(refused, self.m.execute(SEARCH_TO))
        # Nothing was sent: the tab is still the new tab, the field keeps the text, and the line says the new host.
        self.assertEqual(self.m.chrome("return gBrowser.selectedBrowser.currentURI.spec;"), self.url)
        self.assertEqual(self.m.execute("return document.getElementById('search-input').value;"), "gatos")
        self.assertEqual(refused["text"], self.message("chooseEngineHost", "nova.example"))
        words = self.message("engineNamedHost", "\u2068Busca Trocada\u2069", "nova.example")
        self.assertEqual(refused["error"], self.message("searchEngineChanged", words))
        self.shoot("search-engine-changed")
        # Searched again, the search goes to the engine the page shows now.
        self.m.execute("document.getElementById('search').requestSubmit();")
        self.assertTrue(
            harness.wait_until(lambda: self.m.chrome("return gBrowser.selectedBrowser.currentURI.host;") == "nova.example", 15)
        )

    def test_12_an_ordinary_search_goes_to_the_default_engine(self):
        """#934: the search typed in the new tab goes to the default engine, in the page's own tab. On Firefox 161 the
        page's tab was not found (an element's window is `documentGlobal` there) and every search was refused with
        "Essa pesquisa não pôde ser enviada."; test_11 only reaches the refusal for another engine."""
        add = f"return {SEARCH}.addCustom({{name: arguments[0], url: arguments[1]}});"
        before = self.m.chrome(f"return {SEARCH}.list();")
        normal = next(e for e in before if e["isDefault"])
        private = next(e for e in before if e["isDefaultPrivate"])
        self.addCleanup(
            self.m.chrome,
            f"return {SEARCH}.setDefault(arguments[0]).then(() => {SEARCH}.setDefault(arguments[1], {{private: true}}));",
            [normal["id"], private["id"]],
        )
        engine = self.m.chrome(add, ["Busca Comum", "https://comum.example/?q=%s"])
        self.assertIsInstance(engine, str, engine)
        self.addCleanup(self.m.chrome, f"return {SEARCH}.remove(arguments[0]).catch(() => null);", [engine])
        choose = f"return {SEARCH}.choose({{id: arguments[0], privateToo: true}}).then(() => true);"
        self.assertTrue(self.m.chrome(choose, [engine]))
        self.open()
        said = self.message("chooseEngineHost", "comum.example")
        self.assertTrue(harness.wait_until(lambda: self.m.execute(SEARCH_TO)["text"] == said, 10))
        self.m.execute(
            "const i = document.getElementById('search-input'); i.value = 'gatos';"
            "document.getElementById('search').requestSubmit();"
        )
        here = "return gBrowser.selectedBrowser.currentURI.spec;"
        landed = harness.wait_until(lambda: (lambda spec: spec if spec != self.url else None)(self.m.chrome(here)), 15)
        if not landed:  # still the new tab: what it says (read only then, as the page is gone once the search went)
            self.fail(self.m.execute(SEARCH_TO))
        self.assertEqual(self.m.chrome("return gBrowser.selectedBrowser.currentURI.host;"), "comum.example")
        self.assertIn("q=gatos", landed)

    # As the person does in about:addons: uBlock Origin is installed by the policy as normal_installed, so it can be
    # disabled; the test puts it back on (#945).
    UBLOCK_ON = (
        'const {AddonManager} = ChromeUtils.importESModule("resource://gre/modules/AddonManager.sys.mjs");'
        "const a = await AddonManager.getAddonByID(args[0]); if (!a) return null;"
        "await (args[1] ? a.enable() : a.disable()); return a.isActive;"
    )
    FILTER = """
const line = document.querySelector('#status [data-status=filter]');
const row = document.querySelector('#firstrun-facts [data-fact=filter]');
return {
  line: line.textContent, level: line.dataset.level ?? null,
  row: row && {text: row.textContent, level: row.dataset.level, mark: getComputedStyle(row, '::before').backgroundColor},
  said: document.getElementById('firstrun-filter-now').textContent,
  summary: document.getElementById('here-summary').dataset.level ?? null,
};
"""

    UBLOCK_THERE = (
        'const {AddonManager} = ChromeUtils.importESModule("resource://gre/modules/AddonManager.sys.mjs");'
        "return Boolean(await AddonManager.getAddonByID(args[0]));"
    )

    def ublock_there(self) -> bool:
        # A probe that fails (an error object) is a failure with its error, never "not installed" and a skip (#977).
        there = self.chrome_async(self.UBLOCK_THERE, UBLOCK)
        if isinstance(there, dict) and "error" in there:
            self.fail(f"the add-on manager probe failed: {there['error']}")
        return there is True

    def ublock_back_on(self) -> None:
        # Only an exact `true` (active again) ends the wait; an error object or a timeout fails the cleanup (#977).
        back = harness.wait_until(lambda: self.chrome_async(self.UBLOCK_ON, UBLOCK, True) is True, 30)
        self.assertIs(back, True, "uBlock Origin was not enabled again: later tests would run unfiltered")

    def filter_until(self, done, timeout: float) -> dict:
        found = harness.wait_until(lambda: (lambda now: now if done(now) else None)(self.m.execute(self.FILTER)), timeout)
        self.assertTrue(found, self.m.execute(self.FILTER))
        return found

    def test_10_the_welcome_row_follows_a_content_filter_turned_off(self):
        """#945: the welcome lists the content filter once it filters. Disabled from another window while the welcome
        is shown, the row says so with the warning mark, as the line and the summary do; on again, it says active."""
        self.open()
        name = self.message("statusFilter")  # on the Shell page: run alone, the tab may be elsewhere before (#977)
        # Installed by the policy on this profile's first start from addons.mozilla.org: without the network it is
        # not, a skip unless the run requires the network (as test_content_filter.py does). Once it is there, it
        # must come to filter: it may still be loading its lists (#898).
        if not harness.wait_until(self.ublock_there, 120, 1.0):
            message = "uBlock Origin was not installed by the policy in two minutes (no network?)"
            if os.environ.get("NULAVIO_REQUIRE_NETWORK") == "1":
                self.fail(message)
            self.skipTest(message)
        self.filter_until(lambda now: now["level"] == "ok", 120)
        self.first_run()
        self.open()
        self.wait_card("firstrun-welcome")
        on = self.m.execute(self.FILTER)
        self.assertEqual(on["row"] and on["row"]["level"], "ok", on)
        self.assertEqual(on["row"]["text"], f"{name}: {on['line']}")
        self.addCleanup(self.ublock_back_on)
        self.assertIs(self.chrome_async(self.UBLOCK_ON, UBLOCK, False), False)
        disabled = self.message("filterDisabled")
        off = self.filter_until(lambda now: now["line"] == disabled, 15)
        self.assertEqual((off["level"], off["summary"]), ("warn", "warn"), off)
        self.assertEqual((off["row"]["text"], off["row"]["level"]), (f"{name}: {disabled}", "warn"), off)
        self.assertNotEqual(off["row"]["mark"], on["row"]["mark"], "the warning mark, not the positive one")
        self.assertEqual(off["said"], f"{name}: {disabled}")
        self.shoot("firstrun-welcome-filter-off")
        self.assertIs(self.chrome_async(self.UBLOCK_ON, UBLOCK, True), True)
        back = self.filter_until(lambda now: now["level"] == "ok", 60)
        self.assertEqual((back["row"]["text"], back["row"]["level"]), (f"{name}: {back['line']}", "ok"), back)
        self.assertEqual(back["row"]["mark"], on["row"]["mark"])


if __name__ == "__main__":
    unittest.main()
