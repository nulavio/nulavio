"""ADR 0011: what Nulavio adds to the engine's Search pane, inside the settings page.

Which engines may receive what the person types (suggestions, engine by engine) and the engines Nulavio knows
how to add. Every change goes through NulavioSearch; the tests act on the page and read the result from the
module and from the engine's own search service. Nothing is downloaded: adding from an OpenSearch description
is checked with the module's entry replaced.
"""

from __future__ import annotations

import unittest

import harness

DOC = "const d = gBrowser.selectedBrowser.contentDocument; const w = gBrowser.selectedBrowser.contentWindow;"
READY = DOC + 'return d?.documentURI.startsWith("about:") && d.readyState === "complete" && !!d.querySelector("setting-pane");'
S = 'const S = ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioSearch.sys.mjs").NulavioSearch;'
STATE = (
    S
    + """return S.state().then(state => ({
  engines: state.engines.map(e => ({
    id: e.id, name: e.name, can: e.canSuggest, on: e.suggestOptIn, host: e.suggestHost, provider: e.provider,
    searchHost: e.host,
  })),
  providers: state.providers.map(p => p.key), optIn: S.optInIds(),
  master: Services.prefs.getBoolPref("browser.search.suggest.enabled", false),
}));"""
)
PAGE = (
    DOC
    + """
const shown = el => !!el && !el.closest("setting-control")?.hidden && el.getBoundingClientRect().height > 0;
const el = id => d.getElementById(id);
const bar = id => (shown(el(id)) ? el(id).message : null);
const rows = (id, cls) => (shown(el(id)) ? [...el(id).querySelectorAll(`moz-box-item.${cls}`)] : []);
return {
  engines: rows("nulavio-suggest-engines", "nulavio-engine").map(row => {
    // By the engine's id, in the whole group: in a narrow page the switch is in a row of its own, under the name.
    const toggle = [...el("nulavio-suggest-engines").querySelectorAll("moz-toggle")]
      .find(t => t.dataset.engine === row.dataset.engine);
    return { id: row.dataset.engine, name: row.label, says: row.description, on: Boolean(toggle?.pressed),
             named: toggle?.ariaLabel ?? null,
             // #934: what the switch says as its description, on the button the keyboard reaches.
             described: toggle?.shadowRoot?.querySelector("button")?.getAttribute("aria-description") ?? null };
  }),
  providers: rows("nulavio-search-providers", "nulavio-search-provider").map(row => [row.dataset.provider, row.label,
    row.querySelector("moz-button")?.label ?? null,
    row.querySelector("moz-button")?.shadowRoot?.querySelector("button")?.getAttribute("aria-label") ?? null]),
  none: el("nulavio-search-providers")?.querySelector("moz-box-item.nulavio-search-provider-none")?.label ?? null,
  searxng: shown(el("nulavio-search-searxng-url")) ? el("nulavio-search-searxng-url").value : null,
  opensearch: shown(el("nulavio-search-opensearch-url")) ? el("nulavio-search-opensearch-url").value : null,
  said: bar("nulavio-search-said"), error: bar("nulavio-search-error"), aliasReserved: bar("nulavio-search-alias-reserved"),
  // #934: the engines that lost "@ia", one per item of a list under the warning.
  aliasEngines: rows("nulavio-search-alias-engines", "nulavio-alias-engine").map(row => ({
    id: row.dataset.engine, name: row.label, says: row.description || null })),
  aliasItems: shown(el("nulavio-search-alias-engines"))
    ? el("nulavio-search-alias-engines").shadowRoot?.querySelectorAll("ul > li").length ?? null : null,
  choices: rows("nulavio-search-choose", "nulavio-search-choice").map(row => ({ key: row.dataset.choice, name: row.label,
    says: row.description, buttons: [...row.querySelectorAll("moz-button")].map(b => [b.dataset.action, b.label]) })),
  privateToo: shown(el("nulavio-search-choose-privateToo")) ? el("nulavio-search-choose-privateToo").checked : null,
  suggest: shown(el("nulavio-search-choose-suggest")) ? el("nulavio-search-choose-suggest").checked : null,
  chose: bar("nulavio-search-choose-said"), choseError: bar("nulavio-search-choose-error"),
};
"""
)
TOGGLE = (
    DOC
    + """
const toggle = [...d.querySelectorAll("#nulavio-suggest-engines moz-toggle")].find(t => t.dataset.engine === arguments[0]);
if (!toggle) return false;
toggle.click();
return true;
"""
)
CLICK = DOC + "const el = d.querySelector(arguments[0]); if (!el) return false; el.click(); return true;"
CHANGE = (
    DOC
    + """
const el = d.getElementById(arguments[0]);
if (!el) return false;
el.value = arguments[1];
el.dispatchEvent(new Event("change", { bubbles: true }));
return true;
"""
)


OFF = "Desligado: nada é enviado até você pesquisar. Ligado, o que você digita vai para {host} enquanto você digita."
NORMAL_ONLY = "Ligado apenas nas janelas normais: o que você digita é enviado a {host} enquanto você digita."
# A chooser row with the suggestions box ticked, before a choice (#1256).
TICKED = "Sugestões marcadas: o que você digita vai para {host} enquanto você digita."
TICKED_NORMAL_ONLY = "Sugestões marcadas: apenas nas janelas normais, o que você digita vai para {host} enquanto você digita."
TAKEN = (
    "Outro mecanismo deste perfil tem este nome, então este provedor não pode ser adicionado."
    " Remova aquele mecanismo da lista para adicioná-lo."
)
PROVIDER_ROWS = (
    DOC
    + """
const rows = sel => [...d.querySelectorAll(sel)].map(row => ({
  key: row.dataset.provider ?? row.dataset.choice, says: row.description,
  buttons: [...row.querySelectorAll("moz-button")].map(b => b.dataset.action) }));
return { add: rows("#nulavio-search-providers moz-box-item.nulavio-search-provider"),
         choose: rows("#nulavio-search-choose moz-box-item.nulavio-search-choice") };
"""
)


@unittest.skipUnless(harness.nulavio_engine(), "the settings page needs the built-in Shell on the engine")
class SettingsSearchTest(unittest.TestCase):
    def setUp(self):
        self.session = harness.GeckoProfileSession(name="Pessoal")
        self.addCleanup(self.session.cleanup)
        self.m = self.session.start()

    def open(self) -> dict:
        self.m.navigate("about:preferences#search")
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(READY), 20))
        return self.seen(lambda now: now["engines"] and now["searxng"] is not None)

    def seen(self, wanted, timeout: float = 15) -> dict:
        harness.wait_until(lambda: wanted(self.m.chrome(PAGE)), timeout)
        now = self.m.chrome(PAGE)
        self.assertTrue(wanted(now), now)
        return now

    def state(self) -> dict:
        return self.m.chrome(STATE)

    def test_01_an_engine_receives_what_is_typed_only_when_switched_on_here(self):
        now = self.open()
        before = self.state()
        can = [engine for engine in before["engines"] if engine["can"]]
        # Every engine that offers suggestions has its switch, as the module says it is: off in a new profile. Off, it
        # already names the host that would receive what is typed once it is switched on.
        self.assertEqual([row["id"] for row in now["engines"]], [engine["id"] for engine in can])
        self.assertEqual(before["optIn"], [])
        self.assertFalse(before["master"])
        hosts = {engine["id"]: engine["host"] for engine in can}
        self.assertTrue(all(hosts.values()), can)
        for row in now["engines"]:
            self.assertFalse(row["on"], row)
            self.assertEqual(row["says"], OFF.format(host=hosts[row["id"]]))
            # #934: the switch says it too, as its accessible description: its row's words are not tied to it, and in
            # a narrow page it is in a row of its own.
            self.assertEqual(row["described"], row["says"])
        # The engine's name isolated (#796), as in every sentence that carries it; an engine that is not a curated
        # provider (one of the engine's own, such as Google) with the host its searches go to (#828), as its row in the
        # chooser says (chooseEngineHost).
        for engine in can:
            row = next(r for r in now["engines"] if r["id"] == engine["id"])
            host = "" if engine["provider"] in before["providers"] else f" ({engine['searchHost']})"
            self.assertEqual(row["named"], f"Sugestões enquanto você digita: \u2068{engine['name']}\u2069{host}")
        engine = can[0]
        # On: the module's list has it, the engine's own switch follows, and the row says where typed text goes.
        self.assertTrue(self.m.chrome(TOGGLE, [engine["id"]]))
        on = self.seen(lambda n: next(r for r in n["engines"] if r["id"] == engine["id"])["on"] and n["said"])
        self.assertEqual(self.state()["optIn"], [engine["id"]])
        self.assertTrue(self.state()["master"])
        says = next(r for r in on["engines"] if r["id"] == engine["id"])["says"]
        self.assertEqual(says, NORMAL_ONLY.format(host=engine["host"]))
        self.assertEqual(next(r for r in on["engines"] if r["id"] == engine["id"])["described"], says)
        self.assertEqual(sum(r["on"] for r in on["engines"]), 1, "another engine was switched on with it")
        # Off again: the last one off turns the engine's own switch off too.
        self.m.chrome(TOGGLE, [engine["id"]])
        self.seen(lambda n: not next(r for r in n["engines"] if r["id"] == engine["id"])["on"])
        self.assertEqual(self.state()["optIn"], [])
        self.assertFalse(self.state()["master"])
        # Switched on in the engine's own group (its "show suggestions" box): the default engine's row follows.
        self.m.chrome('Services.prefs.setBoolPref("browser.search.suggest.enabled", true);')
        followed = self.seen(lambda n: any(r["on"] for r in n["engines"]))
        self.assertEqual([r["id"] for r in followed["engines"] if r["on"]], self.state()["optIn"])
        # A refusal is said in the Shell's words, and the switch shows what is true.
        refuse = 'S.setSuggestOptIn = async () => { throw Object.assign(new Error("x"), { code: "no-suggestions" }); };'
        self.m.chrome(S + refuse)
        self.addCleanup(self.m.chrome, S + "delete S.setSuggestOptIn;")
        other = next(r for r in followed["engines"] if not r["on"])
        self.m.chrome(TOGGLE, [other["id"]])
        refused = self.seen(lambda n: n["error"])
        self.assertEqual(refused["error"], "Este mecanismo não oferece sugestões.")
        self.assertFalse(next(r for r in refused["engines"] if r["id"] == other["id"])["on"])

    def test_01b_an_engine_with_a_providers_name_is_named_by_its_own_host(self):
        """An engine of the person's with a curated provider's name and other addresses: its switch names its own
        suggestion host before it is switched on, and is allowed for that host; the provider's rows say that the name
        is taken and offer neither "Adicionar" nor "Usar"."""
        own = self.m.chrome(
            S
            + "return S.addCustom({name: 'Ecosia', url: 'https://other.example/?q=%s', suggestUrl: 'https://other.example/s?q=%s'});"
        )
        self.addCleanup(self.m.chrome, S + "return S.remove(arguments[0]);", [own])
        now = self.open()
        row = self.seen(lambda n: any(r["id"] == own for r in n["engines"]))["engines"]
        row = next(r for r in row if r["id"] == own)
        self.assertEqual((row["name"], row["on"]), ("Ecosia", False))
        self.assertEqual(row["says"], OFF.format(host="other.example"))
        # Its switch is named with its host too (#828): the name alone would read as the provider's.
        self.assertEqual(row["named"], "Sugestões enquanto você digita: \u2068Ecosia\u2069 (other.example)")
        self.assertNotIn("ac.ecosia.org", " ".join(r["says"] for r in now["engines"]))
        provider = self.m.chrome(PROVIDER_ROWS)
        added = next(r for r in provider["add"] if r["key"] == "ecosia")
        self.assertEqual((added["says"], added["buttons"]), (TAKEN, []))
        chosen = next(r for r in provider["choose"] if r["key"] == "provider-ecosia")
        self.assertTrue(chosen["says"].startswith(TAKEN), chosen)
        self.assertNotIn("choose", chosen["buttons"])
        # Switched on here: allowed for the host the row named.
        self.assertTrue(self.m.chrome(TOGGLE, [own]))
        on = self.seen(lambda n: next(r for r in n["engines"] if r["id"] == own)["on"] and n["said"])
        self.assertEqual(self.state()["optIn"], [own])
        self.assertEqual(
            next(r for r in on["engines"] if r["id"] == own)["says"],
            NORMAL_ONLY.format(host="other.example"),
        )
        self.m.chrome(TOGGLE, [own])
        self.seen(lambda n: not next(r for r in n["engines"] if r["id"] == own)["on"])
        self.assertEqual(self.state()["optIn"], [])

    def test_02_engines_nulavio_knows_how_to_add(self):
        now = self.open()
        before = self.state()
        have = {engine["provider"] for engine in before["engines"] if engine["provider"]}
        missing = [key for key in before["providers"] if key not in have]
        self.assertEqual([row[0] for row in now["providers"]], missing)
        self.assertTrue(missing, "a new profile should not have every provider yet")
        key, name, button, named = now["providers"][0]
        # The button says "Adicionar"; its accessible name says which (#486: the full words broke the row's name).
        self.assertEqual(button, "Adicionar")
        self.assertEqual(named, f"Adicionar {name}")
        # A known provider, one click: it joins the engine's own list and leaves this one.
        self.m.chrome(CLICK, [f'#nulavio-search-providers moz-button[data-provider="{key}"]'])
        added = self.seen(lambda n: n["said"] and key not in [row[0] for row in n["providers"]])
        self.assertEqual(added["said"], "Adicionado.")
        self.assertIn(key, {engine["provider"] for engine in self.state()["engines"]})
        # An instance of the person's own: an address that is not one, then http, then a good one.
        count = len(self.state()["engines"])
        self.m.chrome(CHANGE, ["nulavio-search-searxng-url", "not an address"])
        self.m.chrome(CLICK, ["#nulavio-search-searxng-add"])
        self.assertEqual(self.seen(lambda n: n["error"])["error"], "Esse endereço não é válido.")
        self.m.chrome(CHANGE, ["nulavio-search-searxng-url", "http://searx.example.org/"])
        self.m.chrome(CLICK, ["#nulavio-search-searxng-add"])
        http = self.seen(lambda n: n["error"] and "https://" in n["error"])
        self.assertEqual(http["error"], "Use um endereço https:// (http:// só para este computador).")
        self.assertEqual(http["searxng"], "http://searx.example.org/")
        self.assertEqual(len(self.state()["engines"]), count)
        self.m.chrome(CHANGE, ["nulavio-search-searxng-url", "https://searx.example.org/"])
        self.m.chrome(CLICK, ["#nulavio-search-searxng-add"])
        done = self.seen(lambda n: n["said"] == "Adicionado." and n["searxng"] == "")
        names = [engine["name"] for engine in self.state()["engines"]]
        self.assertIn("SearXNG (searx.example.org)", names)
        # Its suggestions are off like any other's: adding an engine never switches them on.
        self.assertFalse(next(r for r in done["engines"] if r["name"] == "SearXNG (searx.example.org)")["on"])
        # From a site's description: the module is asked with the address typed; a failed download is said in words.
        record = "window.__asked = []; S.addOpenSearch = async details => { window.__asked.push(details.url);"
        self.m.chrome(S + record + ' throw Object.assign(new Error("x"), { code: "opensearch-failed" }); };')
        self.addCleanup(self.m.chrome, S + "delete S.addOpenSearch;")
        self.m.chrome(CHANGE, ["nulavio-search-opensearch-url", "https://example.org/opensearch.xml"])
        self.m.chrome(CLICK, ["#nulavio-search-opensearch-add"])
        failed = self.seen(lambda n: n["error"] and "descrição" in n["error"])
        self.assertEqual(failed["error"], "Não foi possível ler essa descrição.")
        self.assertEqual(failed["opensearch"], "https://example.org/opensearch.xml")
        self.assertEqual(self.m.chrome("return window.__asked;"), ["https://example.org/opensearch.xml"])

    def test_03_a_provider_is_chosen_in_one_step(self):
        """#151: every engine and every provider Nulavio knows, by name in alphabetical order, none marked; "Usar"
        makes one the profile's search, for private windows too unless that box is unticked; a provider with accounts
        names the account requirement before the choice and offers sign-in only while chosen."""
        self.open()
        now = self.seen(lambda n: n["choices"])
        names = [row["name"] for row in now["choices"]]
        self.assertEqual(names, sorted(names))
        self.assertTrue({"Brave Search", "DuckDuckGo", "Ecosia", "Kagi", "Mojeek", "Qwant", "Startpage"} <= set(names), names)
        self.assertEqual((now["privateToo"], now["suggest"]), (True, False))

        def kagi_row(page):
            return next((row for row in page["choices"] if row["name"] == "Kagi"), {})

        kagi = kagi_row(now)
        self.assertEqual(
            kagi["says"],
            "Ainda não está neste perfil: entra quando você escolher."
            # #152: said before Kagi is chosen, with the providers that need no account.
            " Nas janelas privadas e nos perfis temporários este perfil não estará conectado."
            " Sem conta: Brave Search, DuckDuckGo, Ecosia, Mojeek, Qwant, Startpage."
            " Precisa de conta.",
        )
        self.assertEqual(kagi["buttons"], [["choose", "Usar"]])
        in_use = [row["name"] for row in now["choices"] if row["says"].startswith("Em uso")]
        self.assertEqual(len(in_use), 1, now["choices"])
        kagi_choice = '#nulavio-search-choose moz-button[data-choice="provider-kagi"]'
        self.m.chrome(CLICK, [kagi_choice + '[data-action="choose"]'])
        chosen = self.seen(lambda n: ["signin", "Entrar"] in kagi_row(n).get("buttons", []))
        self.assertIn("Este perfil não está conectado em kagi.com.", kagi_row(chosen)["says"])
        # Mojeek for normal windows only: the box unticked, then "Usar".
        self.m.chrome(CLICK, ["#nulavio-search-choose-privateToo"])
        self.seen(lambda n: n["privateToo"] is False)
        mojeek = next(row for row in now["choices"] if row["name"] == "Mojeek")
        self.m.chrome(CLICK, [f'#nulavio-search-choose moz-button[data-action="choose"][data-choice="{mojeek["key"]}"]'])
        # The message waits for the list read after the choice (#944): wait for both.
        done = self.seen(
            lambda n: (
                n["chose"]
                and any(row["name"] == "Mojeek" and row["says"] == "Em uso nas janelas normais." for row in n["choices"])
            )
        )
        # The name isolated (#796): U+2068 ... U+2069.
        self.assertEqual(done["chose"], "\u2068Mojeek\u2069 é a pesquisa deste perfil nas janelas normais.")
        self.assertEqual(next(row for row in done["choices"] if row["name"] == "Mojeek")["says"], "Em uso nas janelas normais.")
        defaults = self.m.chrome(
            S + "return S.list().then(list => [list.find(e => e.isDefault).name, list.find(e => e.isDefaultPrivate).name]);"
        )
        self.assertEqual(defaults[0], "Mojeek")
        self.assertNotEqual(defaults[1], "Mojeek")
        self.assertEqual(self.state()["optIn"], [], "choosing is not consent to send typed text")
        # With the suggestions box ticked: the message names the host that now receives what is typed, and the box is
        # clear again for the next choice (consent is for one provider at a time).
        self.m.chrome(CLICK, ["#nulavio-search-choose-suggest"])
        # Ticked, each row that can receive typed text names its suggestion host before anything is chosen: in normal
        # windows only, as the private setting is off in a new profile (#1256).
        named = TICKED_NORMAL_ONLY.format(host="search.brave.com")
        ticked = self.seen(
            lambda n: n["suggest"] is True and any(row["name"] == "Brave Search" and named in row["says"] for row in n["choices"])
        )
        self.assertNotIn("Sugestões marcadas", next(row for row in ticked["choices"] if row["name"] == "Mojeek")["says"])
        brave = next(row for row in now["choices"] if row["name"] == "Brave Search")
        self.m.chrome(CLICK, [f'#nulavio-search-choose moz-button[data-action="choose"][data-choice="{brave["key"]}"]'])
        told = self.seen(lambda n: (n["chose"] or "").startswith("\u2068Brave Search") and n["suggest"] is False)
        self.assertEqual(
            told["chose"],
            "\u2068Brave Search\u2069 é a pesquisa deste perfil nas janelas normais. "
            + NORMAL_ONLY.format(host="search.brave.com"),
        )
        self.assertIs(told["suggest"], False)
        self.assertEqual(len(self.state()["optIn"]), 1)
        # Kagi is still the private default. Once both defaults change, its sign-in action disappears.
        self.assertIn(["signin", "Entrar"], kagi_row(told)["buttons"])
        self.m.chrome(CLICK, ["#nulavio-search-choose-privateToo"])
        self.seen(lambda n: n["privateToo"] is True)
        self.m.chrome(CLICK, [f'#nulavio-search-choose moz-button[data-action="choose"][data-choice="{mojeek["key"]}"]'])
        self.seen(lambda n: kagi_row(n).get("buttons") == [["choose", "Usar"]])

    def run_async(self, body: str, *args):
        """Privileged async JS in the window; returns its value, or the error's text."""
        self.m.set_context("chrome")
        try:
            script = "const done = arguments[arguments.length - 1]; const args = Array.from(arguments).slice(0, -1);"
            return self.m.execute_async(script + "(async () => {" + body + "})().then(done, e => done(String(e)));", list(args))
        finally:
            self.m.set_context("content")

    def test_04_a_new_profile_starts_with_the_search_chosen_for_it(self):
        """#151: a new profile can be created with its search, in a file its own Shell applies at its first start
        (test_search 16); without a choice it gets none, and an unknown provider is refused before any profile is made."""
        P = 'const P = ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioProfiles.sys.mjs").NulavioProfiles;'
        create = (
            P
            + "await P.create({name: args[0], ...(args[1] ? {search: args[1]} : {})});"
            + ("return (await P.list()).profiles.find(p => p.name === args[0]);")
        )
        pending = "return IOUtils.readJSON(PathUtils.join(args[0], 'nulavio-search-choice.json')).catch(e => e.name);"
        work = self.run_async(create, "Trabalho", {"provider": "qwant"})
        study = self.run_async(create, "Estudo", None)
        self.assertIsInstance(work, dict, work)
        self.assertIsInstance(study, dict, study)
        self.assertEqual(self.run_async(pending, work["path"]), {"provider": "qwant", "privateToo": True})
        mode = "return (await IOUtils.stat(PathUtils.join(args[0], 'nulavio-search-choice.json'))).permissions;"
        self.assertEqual(self.run_async(mode, work["path"]), 0o600, "the choice file is the owner's only")
        self.assertEqual(self.run_async(pending, study["path"]), "NotFoundError", "no choice: ADR 0002's default")
        # A provider Nulavio does not offer is refused before any profile is made.
        refused = self.run_async(P + "return P.create({name: 'Outro', search: {provider: 'nope'}}).catch(e => e.code);")
        self.assertEqual(refused, "unknown-provider")
        self.assertNotIn("Outro", [p["name"] for p in self.run_async(P + "return (await P.list()).profiles;")])
        # #152, review of #484: the new profile's picker says it too, before anything is picked.
        self.m.navigate("about:preferences#nulavioProfiles")
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(READY), 20))
        note = DOC + 'return d.getElementById("nulavio-profile-new-search")?.description ?? null;'
        harness.wait_until(lambda: "Kagi" in (self.m.chrome(note) or ""), 15)
        self.assertEqual(
            self.m.chrome(note),
            "O mecanismo do novo perfil. Pode mudar depois em Configurações › Pesquisa."
            " Com conta: Kagi. Nas janelas privadas e nos perfis temporários o perfil não estará conectado a eles."
            " Sem conta: Brave Search, DuckDuckGo, Ecosia, Mojeek, Qwant, Startpage.",
        )

    def test_05_an_engine_given_the_assistants_keyword_loses_it_and_the_page_says_so(self):
        """#663: "@ia" is the assistant's keyword. The engine's own dialogs write an engine's alias themselves, so
        Nulavio Search takes "@ia" off right after, and this page says which engine lost it until it has another."""
        # A name that holds ", ", curly quotes and "(host)" (review of #772; #934): in one sentence of joined names it
        # read as two engines, the second at a host of the name's choosing. It is one item of a list, its host apart.
        name = "Arquivo\u201d (banco.example), \u201cBiblioteca"
        own = self.m.chrome(S + "return S.addCustom({name: arguments[0], url: 'https://arquivo.example/?q=%s'});", [name])
        self.addCleanup(self.m.chrome, S + "return S.remove(arguments[0]);", [own])
        now = self.open()
        self.assertIsNone(now["aliasReserved"])
        self.assertEqual(now["aliasEngines"], [])
        engine = (
            'const { SearchService } = ChromeUtils.importESModule("moz-src:///toolkit/components/search/SearchService.sys.mjs");'
            "const e = SearchService.getEngineById(arguments[0]);"
        )
        # As the edit dialog does for an engine that is not a user engine: the value as typed, case kept.
        self.m.chrome(engine + "e.alias = arguments[1];", [own, "@IA"])
        said = self.seen(lambda n: n["aliasReserved"] and n["aliasEngines"])
        self.assertEqual(
            said["aliasReserved"],
            "“@ia” deixou de ser o atalho de pesquisa dos mecanismos listados abaixo: ele é a palavra-chave do assistente"
            " na barra de endereços. Escolha outro atalho em Atalhos de pesquisa.",
        )
        # One item, the name isolated (#796) and the engine's own host on its own line (#828).
        self.assertEqual(
            said["aliasEngines"], [{"id": own, "name": f"\u2068{name}\u2069", "says": "As pesquisas vão para arquivo.example."}]
        )
        self.assertEqual(said["aliasItems"], 1)
        self.assertEqual(self.m.chrome(engine + "return e.alias;", [own]), "")
        # Under the engine's Search Shortcuts, where the alias is given, not with the suggestion switches.
        for element in ("nulavio-search-alias-reserved", "nulavio-search-alias-engines"):
            with self.subTest(element=element):
                self.assertEqual(
                    self.m.chrome(
                        DOC + 'return d.getElementById(arguments[0]).closest("setting-group").getAttribute("groupid");',
                        [element],
                    ),
                    "nulavioSearchAdd",
                )
        # Another alias: the page stops naming it.
        self.m.chrome(engine + "e.alias = arguments[1];", [own, "@arquivo"])
        self.seen(lambda n: n["aliasReserved"] is None and not n["aliasEngines"])
        self.assertEqual(self.m.chrome(engine + "return e.alias;", [own]), "@arquivo")

    def test_06_an_engine_name_with_direction_controls_does_not_reorder_the_sentence(self):
        """#796: an engine names itself, and its name may hold U+202E RIGHT-TO-LEFT OVERRIDE, which would show the
        words after it in reverse. Each sentence that carries the name gets it without direction controls and
        isolated (U+2068 ... U+2069); tests/unit/test_name_isolation.py fills every such sentence."""
        name = "\u202eArquivo\u202c Mal"
        own = self.m.chrome(S + "return S.addCustom({name: arguments[0], url: 'https://arquivo.example/?q=%s'});", [name])
        self.addCleanup(self.m.chrome, S + "return S.remove(arguments[0]);", [own])
        self.assertEqual(next(e["name"] for e in self.state()["engines"] if e["id"] == own), name, "the module keeps the name")
        self.open()
        key = f"engine-{own}"
        button = f'#nulavio-search-choose moz-button[data-action="choose"][data-choice="{key}"]'
        self.seen(lambda n: any(row["key"] == key for row in n["choices"]))
        named = DOC + "return d.querySelector(arguments[0])?.shadowRoot?.querySelector('button')?.getAttribute('aria-label');"
        harness.wait_until(lambda: self.m.chrome(named, [button]), 10)
        # The engine is not a curated provider: its host follows the name (#828).
        self.assertEqual(
            self.m.chrome(named, [button]), "Usar \u2068Arquivo Mal\u2069 (arquivo.example) como pesquisa deste perfil"
        )
        self.assertTrue(self.m.chrome(CLICK, [button]))
        done = self.seen(lambda n: n["chose"])
        self.assertEqual(
            done["chose"],
            "\u2068Arquivo Mal\u2069 (arquivo.example) é a pesquisa deste perfil nas janelas normais e nas privadas.",
        )

    def test_07_engines_whose_names_read_the_same_are_told_apart_by_their_host(self):
        """#828: an engine names itself, so two engines can have names that read the same while their stored names
        differ (here a U+200B ZERO WIDTH SPACE). Each sentence that names one says where its searches go: the "Usar"
        button, the suggestions switch, the message after a choice and the "@ia" warning. A curated provider is named
        alone. The choice goes to the engine the row named, by its id; tests/unit/test_engine_in_sentence.py fills
        the same sentences in both locales."""
        add = S + "return S.addCustom({name: arguments[0], url: arguments[1], suggestUrl: arguments[2]});"
        one = self.m.chrome(add, ["Busca Igual", "https://busca.example/?q=%s", "https://busca.example/s?q=%s"])
        self.addCleanup(self.m.chrome, S + "return S.remove(arguments[0]);", [one])
        two = self.m.chrome(add, ["Busca\u200b Igual", "https://other.example/?q=%s", "https://other.example/s?q=%s"])
        self.addCleanup(self.m.chrome, S + "return S.remove(arguments[0]);", [two])
        self.assertIsInstance(one, str, one)
        self.assertIsInstance(two, str, two)
        self.open()
        now = self.seen(lambda n: {f"engine-{one}", f"engine-{two}"} <= {row["key"] for row in n["choices"]})
        labels = {row["key"]: row["name"] for row in now["choices"]}
        self.assertEqual(labels[f"engine-{one}"].replace("\u200b", ""), labels[f"engine-{two}"].replace("\u200b", ""))
        # The "Usar" buttons.
        named = DOC + "return d.querySelector(arguments[0])?.shadowRoot?.querySelector('button')?.getAttribute('aria-label');"
        use = 'button[data-action="choose"][data-choice="{}"]'
        buttons = {key: f"#nulavio-search-choose moz-{use.format(key)}" for key in (f"engine-{one}", f"engine-{two}")}
        harness.wait_until(lambda: all(self.m.chrome(named, [b]) for b in buttons.values()), 10)
        self.assertEqual(
            self.m.chrome(named, [buttons[f"engine-{one}"]]),
            "Usar \u2068Busca Igual\u2069 (busca.example) como pesquisa deste perfil",
        )
        self.assertEqual(
            self.m.chrome(named, [buttons[f"engine-{two}"]]),
            "Usar \u2068Busca\u200b Igual\u2069 (other.example) como pesquisa deste perfil",
        )
        # The suggestions switches; a curated provider's is named alone.
        switches = {row["id"]: row["named"] for row in now["engines"]}
        self.assertEqual(switches[one], "Sugestões enquanto você digita: \u2068Busca Igual\u2069 (busca.example)")
        self.assertEqual(switches[two], "Sugestões enquanto você digita: \u2068Busca\u200b Igual\u2069 (other.example)")
        curated = next(e for e in self.state()["engines"] if e["provider"] == "duckduckgo")
        self.assertEqual(switches[curated["id"]], "Sugestões enquanto você digita: \u2068DuckDuckGo\u2069")
        # #934: each switch says, as its accessible description, what its row says: switched off, the host its
        # suggestions would go to once it is on.
        described = {row["id"]: row["described"] for row in now["engines"]}
        self.assertEqual(described[one], OFF.format(host="busca.example"))
        self.assertEqual(described[two], OFF.format(host="other.example"))
        self.assertEqual(described, {row["id"]: row["says"] for row in now["engines"]})
        # The message after a choice, for normal windows only; the engine chosen is the one the row named.
        self.m.chrome(CLICK, ["#nulavio-search-choose-privateToo"])
        self.seen(lambda n: n["privateToo"] is False)
        self.assertTrue(self.m.chrome(CLICK, [buttons[f"engine-{two}"]]))
        done = self.seen(lambda n: n["chose"])
        self.assertEqual(
            done["chose"], "\u2068Busca\u200b Igual\u2069 (other.example) é a pesquisa deste perfil nas janelas normais."
        )
        default = self.m.chrome(S + "return S.list().then(list => list.find(e => e.isDefault).id);")
        self.assertEqual(default, two)
        # The "@ia" warning, for the first one.
        engine = (
            'const { SearchService } = ChromeUtils.importESModule("moz-src:///toolkit/components/search/SearchService.sys.mjs");'
            "SearchService.getEngineById(arguments[0]).alias = arguments[1];"
        )
        self.m.chrome(engine, [one, "@IA"])
        said = self.seen(lambda n: n["aliasEngines"])
        self.assertEqual(
            said["aliasEngines"], [{"id": one, "name": "\u2068Busca Igual\u2069", "says": "As pesquisas vão para busca.example."}]
        )

    def chosen_then(self, after: str, args: list) -> tuple[str, dict]:
        """Chooses an engine of the person's while `after` (a script body with `id`, the engine chosen, and `args`)
        changes the list as another window would, before the choice returns. Gives the engine's id and the page once
        the choice was made and the list read again."""
        own = self.m.chrome(S + "return S.addCustom({name: 'Busca Mudada', url: 'https://mudada.example/?q=%s'});")
        self.assertIsInstance(own, str, own)
        patch = (
            S
            + "const choose = S.choose.bind(S); const args = arguments[0];"
            + "S.choose = async choice => { const id = await choose(choice); "
            + after
            + " S.choiceMadeForTest = id; return id; };"
        )
        self.m.chrome(patch, [args])
        self.addCleanup(self.m.chrome, S + "delete S.choose; delete S.choiceMadeForTest;")
        self.open()
        key = f"engine-{own}"
        self.seen(lambda n: any(row["key"] == key for row in n["choices"]))
        button = f'#nulavio-search-choose moz-button[data-action="choose"][data-choice="{key}"]'
        self.assertTrue(self.m.chrome(CLICK, [button]))
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(S + "return S.choiceMadeForTest ?? null;") == own, 10))
        # The list read again after the choice, and the time the success bar would take to show.
        self.assertFalse(harness.wait_until(lambda: self.m.chrome(PAGE)["chose"], 3))
        return own, self.m.chrome(PAGE)

    def test_08_a_choice_undone_elsewhere_is_not_said_to_be_the_search(self):
        """Review of #927: the message after a choice is shown only while the list, read again after the choice, has
        the engine chosen as the default at the host it names. Here another engine is made the default again before
        the choice returns: the message does not say the chosen one is the search."""
        back = self.m.chrome(S + "return S.list().then(list => list.find(e => e.isDefault).id);")
        own, now = self.chosen_then("await S.setDefault(args); await S.setDefault(args, { private: true });", back)
        self.assertIsNone(now["chose"], now)
        self.assertIsNone(now["choseError"], now)
        self.assertEqual(self.m.chrome(S + "return S.list().then(list => list.find(e => e.isDefault).id);"), back)
        self.assertNotEqual(back, own)

    def test_09_an_engine_removed_while_it_is_chosen_is_not_said_to_be_the_search(self):
        """Review of #927: the engine chosen is gone (removed in another window) by the time the choice returns.
        Nothing is said of it; the list says which engine is in use."""
        own, now = self.chosen_then("await S.remove(id);", None)
        self.assertIsNone(now["chose"], now)
        self.assertIsNone(now["choseError"], now)
        self.assertNotIn(f"engine-{own}", [row["key"] for row in now["choices"]])

    def chosen_while_held(self, key: str, after: str, args, suggest: bool = False) -> dict:
        """#944: chooses the row `key` ("Usar") while every read of the list is held, from the click until the test
        lets it go with `release()`, and while `after` (as in `chosen_then`) changes the list as another window would,
        before the choice returns. The list the page holds is then still the one read before the choice: nothing may be
        said from it. Gives the page as it is while the reads are held."""
        patch = (
            S
            + "const choose = S.choose.bind(S); const state = S.state.bind(S); const args = arguments[0];"
            + "let release; const held = new Promise(r => { release = r; }); S.releaseForTest = release;"
            + "S.choose = async choice => { S.state = async () => { await held; return state(); };"
            + " const id = await choose(choice); "
            + after
            + " S.choiceMadeForTest = id; return id; };"
        )
        self.m.chrome(patch, [args])
        self.addCleanup(self.m.chrome, S + "S.releaseForTest(); delete S.choose; delete S.state; delete S.choiceMadeForTest;")
        self.open()
        self.seen(lambda n: any(row["key"] == key for row in n["choices"]))
        if suggest:
            self.m.chrome(CLICK, ["#nulavio-search-choose-suggest"])
            self.seen(lambda n: n["suggest"] is True)
        button = f'#nulavio-search-choose moz-button[data-action="choose"][data-choice="{key}"]'
        self.assertTrue(self.m.chrome(CLICK, [button]))
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(S + "return S.choiceMadeForTest ?? null;"), 10))
        # The time the success bar would take to show, with the list read before the choice.
        self.assertFalse(harness.wait_until(lambda: self.m.chrome(PAGE)["chose"], 3))
        return self.m.chrome(PAGE)

    def release(self) -> None:
        self.m.chrome(S + "S.releaseForTest();")

    def ddg_in_use(self) -> str:
        """DuckDuckGo, an engine of the engine's own configuration, made the search of both kinds of window."""
        ddg = self.m.chrome(S + "return S.choose({ provider: 'duckduckgo' });")
        self.assertIsInstance(ddg, str, ddg)
        both = S + "return S.list().then(list => list.filter(e => e.isDefault && e.isDefaultPrivate).map(e => e.id));"
        self.assertEqual(self.m.chrome(both), [ddg])
        return ddg

    def test_10_a_choice_is_said_only_from_the_list_read_after_it(self):
        """#944: the engine chosen was already the search in the list read before the choice, and another window made
        another engine the search before the choice returned. Until the list is read again, that older list still says
        the chosen engine is the search: the message waits for the read after the choice, and that read says otherwise."""
        ddg = self.ddg_in_use()
        back = self.m.chrome(S + "return S.list().then(list => list.find(e => !e.isDefault).id);")
        held = self.chosen_while_held(
            "provider-duckduckgo", "await S.setDefault(args); await S.setDefault(args, { private: true });", back
        )
        self.assertIsNone(held["chose"], held)
        self.assertIsNone(held["choseError"], held)
        self.release()
        now = self.seen(
            lambda n: not next(r for r in n["choices"] if r["key"] == "provider-duckduckgo")["says"].startswith("Em uso")
        )
        self.assertFalse(harness.wait_until(lambda: self.m.chrome(PAGE)["chose"], 3), now)
        self.assertEqual(self.m.chrome(S + "return S.list().then(list => list.find(e => e.isDefault).id);"), back)
        self.assertNotEqual(back, ddg)

    def own_suggesting(self) -> str:
        own = self.m.chrome(
            S + "return S.addCustom({name: 'Busca Sugerida', url: arguments[0], suggestUrl: arguments[1]});",
            ["https://sugerida.example/?q=%s", "https://sugerida.example/s?q=%s"],
        )
        self.assertIsInstance(own, str, own)
        return own

    def suggestions_off_before_the_choice_returns(self, off: str) -> None:
        own = self.own_suggesting()
        held = self.chosen_while_held(f"engine-{own}", off, None, suggest=True)
        self.assertIsNone(held["chose"], held)
        self.release()
        done = self.seen(lambda n: n["chose"])
        # The engine is the search, so that is said; what is typed goes nowhere, so no host is named.
        self.assertEqual(
            done["chose"],
            "\u2068Busca Sugerida\u2069 (sugerida.example) é a pesquisa deste perfil nas janelas normais e nas privadas.",
        )
        self.assertIsNone(done["choseError"], done)

    def test_11_consent_withdrawn_before_the_choice_returns_is_not_said_to_be_on(self):
        """#944: the box was ticked, and the engine's consent was switched off in another window before the choice
        returned. The message says the engine is the search, not that typed text goes to its host."""
        self.suggestions_off_before_the_choice_returns("await S.setSuggestOptIn(id, false);")
        self.assertEqual(self.state()["optIn"], [])
        self.assertFalse(self.state()["master"])

    def test_12_suggestions_switched_off_before_the_choice_returns_are_not_said_to_be_on(self):
        """#944: the box was ticked, and the suggestions setting itself was switched off in another window (the
        engine's own "Show search suggestions") before the choice returned: the consent stays, nothing is sent."""
        self.suggestions_off_before_the_choice_returns('Services.prefs.setBoolPref("browser.search.suggest.enabled", false);')
        self.assertFalse(self.state()["master"])
        self.assertEqual(len(self.state()["optIn"]), 1)

    def test_13_an_engine_of_the_configuration_removed_while_it_is_chosen_is_not_named(self):
        """#944: removing an engine of the engine's own configuration only hides it, and the engine's service still
        gives it by its id. Removed before the choice returned, while the list read before the choice still has it as
        the search, it is not named: the module does not give it, and the list read after the choice has it gone."""
        ddg = self.ddg_in_use()
        kind = S + "return S.list().then(list => list.find(e => e.id === arguments[0])?.kind ?? null);"
        self.assertEqual(self.m.chrome(kind, [ddg]), "builtin", "removing it would not only hide it")
        held = self.chosen_while_held("provider-duckduckgo", "await S.remove(id);", None)
        self.assertIsNone(held["chose"], held)
        self.assertIsNone(held["choseError"], held)
        self.release()
        gone = "Ainda não está neste perfil: entra quando você escolher."
        now = self.seen(lambda n: gone in next(r for r in n["choices"] if r["key"] == "provider-duckduckgo")["says"])
        self.assertFalse(harness.wait_until(lambda: self.m.chrome(PAGE)["chose"], 3), now)
        self.assertIsNone(self.m.chrome(S + "return S.namedOf(arguments[0]);", [ddg]))
        self.assertNotIn(ddg, [e["id"] for e in self.state()["engines"]])

    def check_suggestion_words(self, private: bool, expected: str) -> None:
        self.m.chrome(S + "return S.setSuggestPrivate(arguments[0]);", [private])
        self.open()
        self.seen(lambda n: n["privateToo"] is True and any(r["key"] == "provider-ecosia" for r in n["choices"]))
        self.assertTrue(self.m.chrome(CLICK, ["#nulavio-search-choose-suggest"]))
        self.seen(lambda n: n["suggest"] is True)
        button = '#nulavio-search-choose moz-button[data-action="choose"][data-choice="provider-ecosia"]'
        self.assertTrue(self.m.chrome(CLICK, [button]))
        done = self.seen(lambda n: n["chose"] and any(r["name"] == "Ecosia" and r["on"] for r in n["engines"]))
        row = next(r for r in done["engines"] if r["name"] == "Ecosia")
        chosen = "\u2068Ecosia\u2069 é a pesquisa deste perfil nas janelas normais e nas privadas."
        self.assertEqual((row["says"], done["chose"]), (expected, f"{chosen} {expected}"))
        self.assertIs(self.m.chrome(S + "return S.state().then(s => s.suggestionsPrivate);"), private)

    def test_14_suggestions_off_in_private_windows_are_said_to_send_only_in_normal_windows(self):
        self.check_suggestion_words(False, NORMAL_ONLY.format(host="ac.ecosia.org"))

    def test_15_suggestions_on_in_private_windows_keep_the_sending_sentence(self):
        self.check_suggestion_words(True, "Ligado: o que você digita é enviado a ac.ecosia.org enquanto você digita.")

    def check_ticked_words(self, private: bool, expected: str, other: str) -> None:
        """#1256: before a choice, with both boxes ticked, a row says what the sentence after the choice says of private
        windows (tests 14 and 15): normal windows only while the private setting is off."""
        self.m.chrome(S + "return S.setSuggestPrivate(arguments[0]);", [private])
        self.open()
        self.seen(lambda n: n["privateToo"] is True and any(r["key"] == "provider-ecosia" for r in n["choices"]))
        self.assertTrue(self.m.chrome(CLICK, ["#nulavio-search-choose-suggest"]))
        now = self.seen(
            lambda n: (
                n["suggest"] is True
                and n["privateToo"] is True
                and expected in next(r for r in n["choices"] if r["key"] == "provider-ecosia")["says"]
            )
        )
        self.assertNotIn(other, next(r for r in now["choices"] if r["key"] == "provider-ecosia")["says"])
        self.assertIsNone(now["chose"], "nothing was chosen")
        self.assertIs(self.m.chrome(S + "return S.state().then(s => s.suggestionsPrivate);"), private)

    def test_16_ticked_suggestions_are_said_to_go_only_from_normal_windows_while_private_ones_send_nothing(self):
        host = "ac.ecosia.org"
        self.check_ticked_words(False, TICKED_NORMAL_ONLY.format(host=host), TICKED.format(host=host))

    def test_17_ticked_suggestions_keep_the_sentence_when_private_windows_send_them_too(self):
        host = "ac.ecosia.org"
        self.check_ticked_words(True, TICKED.format(host=host), TICKED_NORMAL_ONLY.format(host=host))


if __name__ == "__main__":
    unittest.main()
