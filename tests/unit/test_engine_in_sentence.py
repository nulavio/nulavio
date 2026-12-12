"""#828: a sentence that names a search engine Nulavio does not curate also says where its searches go (its host).

An added engine names itself (an OpenSearch description or an add-on), and Nulavio Search refuses only C0 controls and
DEL in a name. Two engines can then have names that read the same on screen while the stored names differ (a direction
mark, a zero-width character, a look-alike letter). A sentence that carries the name alone cannot tell them apart, and
the new tab could show one provider's name while the query goes to the other engine's host. The chooser rows already
say the host of every engine that is not curated (`chooseEngineHost`, #694: a provider is known by who defined the
engine and where it sends what is typed, never by a name alone). Here `engineInSentence` (browser/shell/lib/names.js)
runs under Node and fills, in both locales, every sentence that names an engine, for two engines whose shown names are
the same: the texts differ, by the host. The same host is said on a line of its own where it must not be cut or hidden
(#934: the new tab's line under the field, `engineHost`), and the engines that lost "@ia" are a list, one per item, the
host apart from the name. tests/integration/test_settings_search.py (07) and test_newtab_ui.py (09) read the same
sentences on the real pages.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import unicodedata
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "lib"))

from node_tool import requires_node  # noqa: E402

SHELL = ROOT / "browser" / "shell"
NAMES = SHELL / "lib" / "names.js"
PANES = SHELL / "settings" / "native" / "panes.mjs"
NEWTAB = SHELL / "newtab" / "newtab.js"

# Two engines the person added, whose names read the same: the second one's stored name ends with U+200E LEFT-TO-RIGHT
# MARK (which `inSentence` removes) and holds U+200B ZERO WIDTH SPACE (which it keeps, and which shows as nothing).
ONE = {"id": "user-1", "name": "Busca", "host": "busca.example", "provider": None}
TWO = {"id": "user-2", "name": "Bu​sca‎", "host": "other.example", "provider": None}
# A SearXNG instance: its provider key comes from its name only, so it is the person's own engine, with its host.
SEARX = {"id": "user-3", "name": "SearXNG (searx.example)", "host": "searx.example", "provider": "searxng"}
# A curated provider: known by its definition, so its name is enough.
CURATED = {"id": "ddg", "name": "DuckDuckGo", "host": "duckduckgo.com", "provider": "duckduckgo"}
CURATED_KEYS = ["brave", "duckduckgo", "ecosia", "kagi", "mojeek", "qwant", "startpage"]

# The sentences that name one engine, and how each caller fills it: the name as `engineInSentence` gives it, after the
# label for the suggestions switch. The new tab's line and an item of the "@ia" list say the host on their own.
SENTENCES = ("chooseDone", "chooseDoneBoth", "chooseUseNamed", "searchWith", "engineSuggestLabel", "searchTo", "aliasItem")
# #934: a name that would read as more than one engine, each with a host of its choosing, in a sentence that joined names.
FAKE = {"id": "user-4", "name": "Arquivo” (bank.example), “Banco", "host": "evil.example", "provider": None}

DRIVER = """
const { readFileSync } = await import("node:fs");
const source = readFileSync(process.argv[1], "utf8");
const names = await import("data:text/javascript;charset=utf-8," + encodeURIComponent(source));
const { engineHost, engineInSentence, inSentence } = names;
const [locales, engines, curatedKeys] = JSON.parse(process.argv[2]);
const curated = new Set(curatedKeys);
const out = {};
for (const [language, path] of Object.entries(locales)) {
  const messages = JSON.parse(readFileSync(path, "utf8"));
  // The WebExtension substitution: $NAME$ -> its placeholder's content ($1, $2...) -> the values.
  const msg = (key, ...subs) => {
    const entry = messages[key];
    let text = entry.message;
    for (const [name, placeholder] of Object.entries(entry.placeholders ?? {})) {
      text = text.replace(new RegExp(`\\\\$${name}\\\\$`, "gi"), () => placeholder.content);
    }
    return text.replace(/\\$(\\d)/g, (_, n) => subs[Number(n) - 1] ?? "");
  };
  const withHost = (name, host) => msg("engineNamedHost", name, host);
  out[language] = engines.map(engine => {
    const named = engineInSentence(engine, { curated, withHost });
    // As the new tab and Settings fill their own lines (#934): the host on a line of its own, only for an engine that is
    // not curated; an item of the "@ia" list is the isolated name and, apart, that line.
    const host = engineHost(engine, curated);
    const searchTo = host ? msg("chooseEngineHost", host) : "";
    return {
      named,
      host,
      chooseDone: msg("chooseDone", named),
      chooseDoneBoth: msg("chooseDoneBoth", named),
      chooseUseNamed: msg("chooseUseNamed", named),
      searchWith: msg("searchWith", named),
      engineSuggestLabel: `${msg("engineSuggestLabel")}: ${named}`,
      searchTo,
      aliasLabel: inSentence(engine.name),
      aliasItem: `${inSentence(engine.name)}\n${searchTo}`,
      aliasWarning: msg("searchAliasReserved"),
    };
  });
}
console.log(JSON.stringify(out));
"""


def shown(text: str) -> str:
    """What the eye reads: the text without its format characters (direction marks and isolates, zero-width ones)."""
    return "".join(char for char in text if unicodedata.category(char) != "Cf")


@requires_node
class EngineInSentenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        locales = {name: str(SHELL / "_locales" / name / "messages.json") for name in ("en", "pt_BR")}
        done = subprocess.run(
            [
                "node",
                "--input-type=module",
                "-e",
                DRIVER,
                str(NAMES),
                json.dumps([locales, [ONE, TWO, SEARX, CURATED, FAKE], CURATED_KEYS]),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        cls.out = json.loads(done.stdout)

    def test_the_two_names_read_the_same(self):
        """The premise: isolated as before (#796), the two names show the same text."""
        self.assertNotEqual(ONE["name"], TWO["name"])
        self.assertEqual(shown(ONE["name"]), shown(TWO["name"]))

    def test_every_sentence_tells_the_two_engines_apart_by_their_host(self):
        for language, (one, two, *_) in self.out.items():
            for key in SENTENCES:
                with self.subTest(locale=language, key=key):
                    self.assertNotEqual(shown(one[key]), shown(two[key]))
                    self.assertIn("busca.example", one[key])
                    self.assertIn("other.example", two[key])
                    self.assertNotIn("other.example", one[key])

    def test_the_name_stays_isolated_and_the_host_follows_it(self):
        for language, (one, two, searx, *_) in self.out.items():
            with self.subTest(locale=language):
                self.assertEqual(one["named"], "⁨Busca⁩ (busca.example)")
                self.assertEqual(two["named"], "⁨Bu​sca⁩ (other.example)")
                self.assertEqual(searx["named"], "⁨SearXNG (searx.example)⁩ (searx.example)")
                # On a line of its own, the host alone, never the name (#934).
                self.assertEqual(one["host"], "busca.example")
                self.assertIn("busca.example", one["searchTo"])
                self.assertNotIn("Busca", one["searchTo"])

    def test_a_curated_provider_is_named_alone(self):
        for language, (_one, _two, _searx, curated, _fake) in self.out.items():
            with self.subTest(locale=language):
                self.assertEqual(curated["named"], "⁨DuckDuckGo⁩")
                self.assertNotIn("duckduckgo.com", curated["searchWith"])
                # No line of its own either: the new tab shows none, and its "@ia" item is the name alone.
                self.assertEqual(curated["host"], "")
                self.assertEqual(curated["searchTo"], "")
                self.assertEqual(curated["aliasLabel"], "⁨DuckDuckGo⁩")

    def test_one_engine_is_one_item_of_the_keyword_list_whatever_its_name_holds(self):
        """#934: a name may hold ", ", quotes of any kind and "(host)" itself, so in a sentence that joined the quoted
        names one engine read as two, the second with a host of the name's choosing. The warning names no engine now:
        each engine is an item of its own, its name isolated as the label and its real host apart, as the description."""
        for language, (*_, fake) in self.out.items():
            with self.subTest(locale=language):
                self.assertEqual(fake["aliasLabel"], "⁨Arquivo” (bank.example), “Banco⁩")
                self.assertEqual(fake["searchTo"].count("evil.example"), 1)
                self.assertNotIn("bank.example", fake["searchTo"])
                self.assertNotIn("Arquivo", fake["aliasWarning"])
                self.assertNotIn("$", fake["aliasWarning"])

    def test_the_host_message_exists_in_both_locales(self):
        for language in ("en", "pt_BR"):
            with self.subTest(locale=language):
                entry = json.loads((SHELL / "_locales" / language / "messages.json").read_text(encoding="utf-8"))[
                    "engineNamedHost"
                ]
                self.assertEqual(set(entry["placeholders"]), {"name", "host"})
                self.assertIn("$NAME$", entry["message"])
                self.assertIn("$HOST$", entry["message"])


class CallersNameTheHostTest(unittest.TestCase):
    """Every place that puts an engine into one of these sentences goes through the helper, and a search still goes to
    the engine by its stored name or id, never by the text shown."""

    def test_settings_names_each_engine_with_its_host(self):
        panes = PANES.read_text(encoding="utf-8")
        self.assertRegex(
            panes, r"\bengineInSentence\b[^}]*\} = ChromeUtils\.importESModule\(\s*\"resource://[^\"]+/lib/names\.js\""
        )
        self.assertIn(
            'engineInSentence(engine, { curated: curatedKeys(), withHost: (name, host) => msg("engineNamedHost", name, host) })',
            panes,
        )
        self.assertIn('msg("chooseUseNamed", rowInSentence(row))', panes)
        # The message after a choice is said once the choice is made, from the engine chosen as the list has it then
        # (review of #927): a row read before may name a host the engine no longer has.
        said = re.search(r"const said = id => \{(.*?)\n        \};", panes, re.S)
        self.assertIsNotNone(said, "the message after a choice is no longer built from the chosen engine")
        self.assertIn("const chosen = shell.NulavioSearch.namedOf(id);", said.group(1))
        self.assertIn('"chooseDoneBoth" : "chooseDone", row.provider ? rowInSentence(row) : named(chosen))', said.group(1))
        # An engine gone by then is not said to be the search (review of #927, round 2), and the bar stays only while
        # the list read again after the choice has the engine chosen as the default at the hosts the bar names.
        self.assertRegex(said.group(1), r"if \(!chosen\) \{[^}]*lastChoice = null;\s*return \"\";")
        # #944: shown only once a read of the list that started after the choice returned has landed (the workbench is
        # not settled before the words are set), and the suggestions sentence only while that read has the engine's
        # consent and the suggestions setting on.
        self.assertIn("choiceSaid, () => Boolean(chooseBench.state.said) && chooseBench.settled() && choiceHolds()", panes)
        act = re.search(r"\n      const act = async \(action, said = \"\", during = \"\"\) => \{(.*?)\n      \};", panes, re.S)
        self.assertIsNotNone(act)
        self.assertRegex(act.group(1), r"finally \{[^}]*settled = false;\s*list\.refresh\(\);\s*show\(outcome\);")
        self.assertNotIn("show({ busy: false", act.group(1), "the words are shown before the workbench is unsettled")
        spoken = re.search(r"const choiceSaid = \(\) => \{(.*?)\n    \};", panes, re.S)
        self.assertIsNotNone(spoken)
        self.assertIn("lastChoice?.suggestHost && chosenNow()?.suggestOptIn && search.state.value?.suggestions", spoken.group(1))
        self.assertNotIn("engineSuggestOn", said.group(1), "the suggestions sentence is said from the list before the read")
        holds = re.search(r"const choiceHolds = \(\) => \{(.*?)\n    \};", panes, re.S)
        self.assertIsNotNone(holds)
        for part in (
            "engine?.isDefault",
            "(!lastChoice.privateToo || engine.isDefaultPrivate)",
            "(engine.host ?? null) === lastChoice.host",
            "engine.suggestHost === lastChoice.suggestHost",
        ):
            self.assertIn(part, holds.group(1))
        # #934: the "@ia" warning names no engine; the engines are a list under it, one per item, the name isolated as
        # the label and, for an engine that is not curated, its host as the item's own description.
        self.assertIn('() => msg("searchAliasReserved"),', panes)
        aliases = re.search(r'id: "nulavio-search-alias-engines",(.*?)\n    \}\);', panes, re.S)
        self.assertIsNotNone(aliases, "the engines that lost the keyword are no longer a list")
        self.assertIn("options: releasedNow().map(engine => {", aliases.group(1))
        self.assertIn("const host = engineHost(engine, curatedKeys());", aliases.group(1))
        self.assertIn("label: inSentence(engine.name),", aliases.group(1))
        self.assertIn('...(host ? { description: msg("chooseEngineHost", host) } : {}),', aliases.group(1))
        self.assertIn('{ id: "nulavio-search-alias-engines", control: "moz-box-group", controlAttrs: { type: "list" } },', panes)
        self.assertNotIn(".join(", aliases.group(1))
        # #934: the suggestions switch names the engine with its search host, and says, as its accessible description,
        # what its row says: before it is switched on, the suggestion host that would then receive what is typed.
        self.assertIn('"aria-label": `${msg("engineSuggestLabel")}: ${named(engine)}`', panes)
        switch = re.search(r"const says = (.*?);\n(.*?)\n          \}\),", panes, re.S)
        self.assertIsNotNone(switch)
        self.assertIn('!engine.suggestOptIn\n              ? msg("engineSuggestOff", engine.suggestHost)', switch.group(1))
        self.assertIn("description: says,", switch.group(2))
        self.assertIn('"aria-description": says,', switch.group(2))
        # A row of a curated provider is named alone; any other row by its engine, with that engine's host.
        self.assertIn("named(row.provider ? { name: row.name, provider: row.provider } : row.engine)", panes)
        # No sentence of these takes the name alone any more.
        for key in ("chooseDone", "chooseDoneBoth", "chooseUseNamed", "searchAliasReserved"):
            with self.subTest(key=key):
                for call in re.findall(rf'"{key}"[^\n]*', panes):
                    self.assertNotIn("inSentence(row.name)", call)
                    self.assertNotIn("inSentence(name)", call)
        # The choice is still made by the provider's key or the engine's id.
        self.assertIn("const target = row.provider ? { provider: row.provider } : { id: row.engine.id };", panes)

    def test_settings_hears_the_host_of_an_engine_that_lost_the_keyword(self):
        module = (SHELL / "modules" / "NulavioSearch.sys.mjs").read_text(encoding="utf-8")
        body = re.search(r"async releasedAliases\(\) \{(.*?)\n  \}", module, re.S).group(1)
        self.assertIn(
            "names.push({ id: engine.id, name: engine.name, host: engine.searchUrlDomain, provider: this.#providerKey(engine) })",
            body,
        )

    def test_the_new_tab_names_the_engine_with_its_host_and_searches_by_its_stored_name(self):
        newtab = NEWTAB.read_text(encoding="utf-8")
        self.assertIn('import { engineHost, engineInSentence } from "../lib/names.js";', newtab)
        self.assertEqual(
            re.findall(r"shownWords = shownEngine\s+\? engineInSentence\([^\n]*", newtab),
            [
                "shownWords = shownEngine\n    ? engineInSentence(shownEngine, "
                '{ curated, withHost: (name, host) => t("engineNamedHost", [name, host]) })'
            ],
        )
        self.assertIn('input.placeholder = shownEngine ? t("searchWith", [shownWords]) : t("searchPlaceholder");', newtab)
        self.assertIn("shownEngine = engine ?? null;", newtab)
        # Without Nulavio Search, the search goes to the engine by the name the engine stores.
        self.assertIn('browser.search.search({ query: text, engine: shown.name, disposition: "CURRENT_TAB" });', newtab)

    def test_the_new_tab_says_the_host_on_a_line_of_its_own_tied_to_the_field(self):
        """#934: the placeholder can be cut where the form is narrow and goes away once something is typed. The host of
        an engine that is not curated is also a line under the field, which the field names as its description only
        while the line is shown (a hidden element named by aria-describedby is still read)."""
        html = (SHELL / "newtab" / "newtab.html").read_text(encoding="utf-8")
        form = re.search(r'<form class="search" id="search".*?</form>\s*(?:<!--.*?-->\s*)?(<p[^>]*>)', html, re.S)
        self.assertIsNotNone(form)
        self.assertEqual(form.group(1), '<p class="search__to" id="search-to" hidden>')
        self.assertNotIn("aria-describedby", form.group(0), "the field is tied to the line only while it is shown")
        newtab = NEWTAB.read_text(encoding="utf-8")
        show = re.search(r"async function showEngine\(\) \{(.*?)\n\}", newtab, re.S).group(1)
        self.assertIn('const host = shownEngine ? engineHost(shownEngine, curated) : "";', show)
        self.assertIn('to.textContent = host ? t("chooseEngineHost", [host]) : "";', show)
        self.assertIn("to.hidden = !host;", show)
        self.assertRegex(
            show,
            r'if \(host\) \{\s*input\.setAttribute\("aria-describedby", "search-to"\);\s*\} else \{'
            r'\s*input\.removeAttribute\("aria-describedby"\);',
        )
        css = (SHELL / "shared" / "components.css").read_text(encoding="utf-8")
        rule = re.search(r"\.search__to,\n\.search__error \{(.*?)\}", css, re.S)
        self.assertIsNotNone(rule)
        self.assertIn("overflow-wrap: anywhere;", rule.group(1), "a long host is wrapped, never cut")
        self.assertNotRegex(rule.group(1), r"text-overflow|white-space: nowrap|overflow: hidden")

    def test_the_new_tab_sends_a_search_only_to_the_engine_it_shows(self):
        """#934, item 4: by the engine's id and the host shown, in the one privileged call that sends it; refused, the
        page reads the engine again and says where a search goes now, and the person searches again."""
        newtab = NEWTAB.read_text(encoding="utf-8")
        submit = re.search(r'getElementById\("search"\)\.addEventListener\("submit", async event => \{(.*?)\n\}\);', newtab, re.S)
        self.assertIsNotNone(submit)
        body = submit.group(1)
        self.assertIn("await engineShown;", body)
        self.assertIn('await browser.nulavioSearch.search({ id: String(shown.id), host: String(shown.host ?? ""), text });', body)
        self.assertRegex(body, r"\} catch \(e\) \{\s*(//[^\n]*\n\s*)*const read = await showEngine\(\)")
        self.assertIn("saidEngineChanged = /search-engine-changed/.test(String(e?.message));", body)
        self.assertIn('error.textContent = read ? engineChangedText() : t("err_search_engine_changed");', body)
        self.assertIn("error.textContent = errorText(e);", body)
        # The search by name is only the fallback without Nulavio Search.
        self.assertLess(body.index("browser.nulavioSearch.search("), body.index("browser.search.search("))
        self.assertIn("} else if (shown) {", body)
        for language in ("en", "pt_BR"):
            with self.subTest(locale=language):
                messages = json.loads((SHELL / "_locales" / language / "messages.json").read_text(encoding="utf-8"))
                self.assertEqual(set(messages["searchEngineChanged"]["placeholders"]), {"engine"})
                self.assertIn("err_search_engine_changed", messages)
                self.assertIn("err_invalid_search", messages)

    def test_the_new_tab_rewrites_where_searches_go_when_the_engine_changes_again(self):
        """#934: a refused search says where searches go now. When the engine changes once more (in another window)
        before the next submit, the page reads it again (nulavioSearch.onChanged) and that sentence is rewritten with
        the line under the field, so it never names an engine that searches no longer go to. Only that sentence: a
        submit starts with no alert, and another error is left as it was."""
        newtab = NEWTAB.read_text(encoding="utf-8")
        self.assertIn("let saidEngineChanged = false;", newtab)
        said = re.search(r"function engineChangedText\(\) \{(.*?)\n\}", newtab, re.S)
        self.assertIsNotNone(said)
        self.assertEqual(
            said.group(1).strip(),
            'return shownEngine ? t("searchEngineChanged", [shownWords]) : t("err_search_engine_changed");',
        )
        show = re.search(r"async function showEngine\(\) \{(.*?)\n\}", newtab, re.S).group(1)
        rewrite = re.search(r"if \(saidEngineChanged\) \{(.*?)\n  \}", show, re.S)
        self.assertIsNotNone(rewrite, "showEngine rewrites the sentence once it was said")
        self.assertIn("const said = engineChangedText();", rewrite.group(1))
        # Written only when the words differ, so the alert is not read out again for nothing.
        self.assertRegex(rewrite.group(1), r"if \(error\.textContent !== said\) \{\s*error\.textContent = said;\s*\}")
        # After the words and the line are set, so the sentence names the engine the line names.
        self.assertLess(show.index("shownWords = shownEngine"), show.index("if (saidEngineChanged)"))
        self.assertLess(show.index("to.textContent ="), show.index("if (saidEngineChanged)"))
        # Every read of the engine goes through showEngine, the one after a change in another window included.
        self.assertIn("browser.nulavioSearch?.onChanged.addListener(() => showEngine().catch(() => {}));", newtab)
        submit = re.search(r'getElementById\("search"\)\.addEventListener\("submit", async event => \{(.*?)\n\}\);', newtab, re.S)
        body = submit.group(1)
        # A submit starts with no alert and no sentence to keep, so the read after a refusal does not rewrite the
        # alert before the refusal sets it.
        self.assertRegex(body, r'error\.textContent = "";\s*saidEngineChanged = false;')
        self.assertLess(body.index("saidEngineChanged = false;"), body.index("browser.nulavioSearch.search("))
        self.assertLess(body.index("await showEngine()"), body.index("saidEngineChanged = /search-engine-changed/"))
        # A read that fails after a refusal leaves the refused engine shown: the words then name no engine.
        self.assertRegex(body, r"const read = await showEngine\(\)\.then\(\s*\(\) => true,\s*\(\) => false\s*\);")


if __name__ == "__main__":
    unittest.main()
