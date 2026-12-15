"""#663: no search engine takes the assistant's "@ia" keyword, under Node (tests/lib/search_alias_driver.mjs).

An engine alias followed by a space makes the address bar ask that engine for suggestions, so an engine called "@ia"
would get what is typed for the assistant (threat model AI-T36). Nulavio Search refuses the alias in its own ways to
add or rename an engine (`normalizeAlias`), and takes it off an engine that has it: at start-up (older profiles) and
right after a change, since the engine's own Settings dialogs write the alias themselves. Settings then says which
engine lost it. The real engine runs the same in tests/integration/test_search.py (05b, 08).

The same stand-in runs the new tab's search (#934): sent by the engine's id and the host shown, only while that engine is
still the default, in the page's own tab.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "lib"))

from node_tool import requires_node  # noqa: E402

SHELL = ROOT / "browser" / "shell"
MODULE = SHELL / "modules" / "NulavioSearch.sys.mjs"


def locale(name: str) -> dict:
    return json.loads((SHELL / "_locales" / name / "messages.json").read_text(encoding="utf-8"))


class ReservedAliasListTest(unittest.TestCase):
    def test_the_assistant_keyword_is_reserved(self):
        """The list follows the manifest: a keyword the assistant answers to is one no engine may take."""
        keyword = json.loads((SHELL / "manifest.json").read_text(encoding="utf-8"))["omnibox"]["keyword"]
        text = MODULE.read_text(encoding="utf-8")
        reserved = json.loads(re.search(r"export const RESERVED_ALIASES = Object\.freeze\((\[.*?\])\);", text).group(1))
        self.assertIn(keyword.lower(), reserved)

    def test_settings_says_it_in_both_locales(self):
        for name in ("en", "pt_BR"):
            with self.subTest(locale=name):
                messages = locale(name)
                self.assertIn("@ia", messages["err_alias_reserved"]["message"])
                # #934: the warning names no engine; the engines are a list under it.
                self.assertIn("@ia", messages["searchAliasReserved"]["message"])
                self.assertNotIn("placeholders", messages["searchAliasReserved"])
                self.assertNotIn("$", messages["searchAliasReserved"]["message"])
        panes = (SHELL / "settings" / "native" / "panes.mjs").read_text(encoding="utf-8")
        self.assertIn('msg("searchAliasReserved"', panes)
        self.assertIn("releasedAliases()", panes)

    def test_settings_lists_each_engine_as_an_item_of_its_own(self):
        """#934: a name may hold ", " (review of #772), quotes of any kind and "(host)" itself, so in one sentence of
        joined names one engine could read as several, with a host of its own choosing; quoting them was not enough.
        The engines are a list, one per item: the name isolated as the label (#796), and the host of an engine that is
        not a curated provider as the item's own description (#828). tests/integration/test_settings_search.py (05)
        reads it on the page with such a name."""
        panes = (SHELL / "settings" / "native" / "panes.mjs").read_text(encoding="utf-8")
        self.assertNotRegex(panes, r'msg\("searchAliasReserved", ')
        items = re.search(r'id: "nulavio-search-alias-engines",(.*?)\n    \}\);', panes, re.S).group(1)
        self.assertIn("visible: () => releasedNow().length > 0,", items)
        self.assertIn("options: releasedNow().map(engine => {", items)
        self.assertIn('control: "moz-box-item",', items)
        self.assertIn("label: inSentence(engine.name),", items)

    def test_settings_says_it_under_the_search_shortcuts(self):
        """In the group placed right after the engine's Search Shortcuts (nulavioSearchAdd), not with the suggestion
        switches; tests/integration/test_settings_search.py (05) reads it on the page."""
        panes = (SHELL / "settings" / "native" / "panes.mjs").read_text(encoding="utf-8")
        groups = dict(re.findall(r"\n      (nulavio\w+): \{\n(.*?)\n      \},", panes, re.S))
        self.assertIn("searchAliasBar", groups["nulavioSearchAdd"])
        self.assertNotIn("searchAliasBar", groups["nulavioSearch"])
        # The list right under the warning, as a list (ul, one li per engine).
        self.assertRegex(
            groups["nulavioSearchAdd"],
            r'searchAliasBar,\s*\{ id: "nulavio-search-alias-engines", control: "moz-box-group", '
            r'controlAttrs: \{ type: "list" \} \},',
        )
        self.assertIn('"searchShortcuts", "nulavioSearchAdd"', panes)


@requires_node
class ReservedAliasTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        done = subprocess.run(
            ["node", str(ROOT / "tests" / "lib" / "search_alias_driver.mjs"), str(MODULE)],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        cls.out = json.loads(done.stdout)

    def test_the_alias_is_refused_however_it_is_typed(self):
        normalized = self.out["normalized"]
        for typed in ("ia", "@ia", "@IA", "  Ia "):
            with self.subTest(typed=typed):
                self.assertEqual(normalized[typed], "alias-reserved")
        # Only that keyword: longer ones that start or end with it stay usable.
        self.assertEqual(normalized["iab"], "@iab")
        self.assertEqual(normalized["media"], "@media")
        self.assertEqual(normalized["@ddg"], "@ddg")
        self.assertEqual(normalized[""], "")

    def test_the_shells_ways_to_add_or_rename_an_engine_refuse_it(self):
        refused = self.out["refused"]
        self.assertEqual(refused["setAlias"], "alias-reserved")
        self.assertEqual(refused["setAliasKept"], "@ddg", "a refused rename changed the alias")
        self.assertEqual(refused["addCustom"], "alias-reserved")
        self.assertEqual(refused["addSearxng"], "alias-reserved")
        self.assertEqual(refused["added"], 0, "an engine was added with the reserved alias")

    def test_an_engine_that_has_it_loses_it_at_start_up(self):
        startup = self.out["startup"]
        self.assertEqual(startup["archive"], "")
        self.assertEqual(startup["ddg"], "@ddg", "another engine's alias was touched")
        self.assertEqual(startup["released"], ["Archive"])
        # Each engine with the host its searches go to and its provider key: Settings names an engine that is not a
        # curated provider with its host (#828, tests/unit/test_engine_in_sentence.py).
        self.assertEqual(startup["entries"], [{"id": "user-1", "name": "Archive", "host": "archive.example", "provider": None}])
        self.assertEqual(len(startup["logged"]), 1, startup["logged"])

    def test_the_engines_own_dialogs_cannot_keep_it(self):
        """The engine's add and edit dialogs write the alias themselves: it is taken off right after, and the
        passes this takes are bounded (taking it off is itself a change to the engine)."""
        after = self.out["afterChange"]
        self.assertEqual(after["ddg"], "")
        self.assertEqual(after["fresh"], "")
        self.assertEqual(after["released"], ["Archive", "Duck", "Fresh"])
        self.assertTrue(after["passesBounded"])
        self.assertEqual(after["logged"], 2)

    def test_settings_stops_naming_an_engine_once_it_has_another_alias(self):
        after = self.out["afterNewAlias"]
        self.assertEqual(after["archive"], "@archive")
        self.assertEqual(after["released"], ["Duck", "Fresh"])

    def test_a_hidden_engine_is_named_again_once_it_is_back(self):
        hidden = self.out["hidden"]
        self.assertEqual(hidden["whileHidden"], ["Fresh"])
        self.assertEqual(hidden["back"], ["Duck", "Fresh"], "hiding the engine dropped its warning for good")

    def test_an_alias_given_then_cleared_before_settings_reads_is_not_named(self):
        """The engine was given another alias: clearing it afterwards is the person's choice, not "@ia" taken off."""
        after = self.out["replacedThenCleared"]
        self.assertEqual(after["fresh"], "")
        self.assertEqual(after["released"], ["Duck"])

    def test_an_engine_is_named_as_the_list_has_it_now(self):
        """Review of #927: Settings says what was chosen from the engine chosen, once the choice is made: its name, the
        host its searches go to now and its provider key, the same fields as `releasedAliases()`."""
        named = self.out["namedOf"]
        self.assertEqual(named["was"], {"id": named["was"]["id"], "name": "Duck", "host": "duck.example", "provider": None})
        self.assertEqual(named["now"], {**named["was"], "host": "moved.example"})
        self.assertIsNone(named["gone"])
        # #944: an engine removed from the engine's own configuration is only hidden; it is not named either, and is
        # named again once it is back.
        self.assertIsNone(named["hidden"])
        self.assertEqual(named["back"], named["now"])


@requires_node
class NewTabSearchTest(unittest.TestCase):
    """#934, item 4: the new tab named the engine from a read of the list and searched by the engine's stored name, so
    an engine replaced in another window (removed and added again under the same name) or whose address changed got
    the search while the page still named the old host. `NulavioSearch.search()` takes the engine's id and the host
    shown, reads the default when it sends, and sends nothing when it is another engine or another host.
    tests/integration/test_newtab_ui.py (11) makes the same change on the real engine."""

    @classmethod
    def setUpClass(cls):
        done = subprocess.run(
            ["node", str(ROOT / "tests" / "lib" / "search_alias_driver.mjs"), str(MODULE)],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        cls.out = json.loads(done.stdout)["newTabSearch"]

    def test_the_engine_shown_gets_the_search_in_the_pages_own_tab(self):
        ids = self.out["ids"]
        self.assertEqual(
            self.out["same"],
            {
                "refused": None,
                "sent": [
                    {
                        "engine": ids["shown"],
                        "host": "shown.example",
                        "text": "gatos",
                        "where": "current",
                        "inPagesTab": True,
                        "principal": True,
                        "sapSource": "webextension",
                    }
                ],
            },
        )

    def test_the_pages_window_is_found_by_either_name(self):
        # Firefox 161 has no `ownerGlobal` (it is `documentGlobal`): read only by that name, no tab was found and every
        # new-tab search was refused as "invalid-search" (#934, on the real engine). The 160 engine's name still works.
        self.assertIsNone(self.out["same"]["refused"])
        self.assertIsNone(self.out["olderEngine"]["refused"])
        self.assertEqual([each["inPagesTab"] for each in self.out["olderEngine"]["sent"]], [True])

    def test_a_private_window_searches_its_own_default(self):
        self.assertEqual(self.out["privateShowsNormal"], {"refused": "search-engine-changed", "sent": []})
        self.assertIsNone(self.out["privateShowsPrivate"]["refused"])
        self.assertEqual([each["engine"] for each in self.out["privateShowsPrivate"]["sent"]], [self.out["ids"]["other"]])

    def test_an_engine_replaced_under_the_same_name_gets_nothing_until_it_is_shown(self):
        self.assertEqual(self.out["replaced"], {"refused": "search-engine-changed", "sent": []})
        # Read again, the page shows the new engine and its host, and the next search goes there.
        self.assertIsNone(self.out["replacedReadAgain"]["refused"])
        self.assertEqual([each["host"] for each in self.out["replacedReadAgain"]["sent"]], ["elsewhere.example"])

    def test_an_engine_whose_address_changed_gets_nothing_until_it_is_shown(self):
        self.assertEqual(self.out["addressChanged"], {"refused": "search-engine-changed", "sent": []})

    def test_what_is_not_a_search_from_a_page_in_a_tab_is_refused(self):
        for name, result in self.out["invalid"].items():
            with self.subTest(case=name):
                self.assertEqual(result, {"refused": "invalid-search", "sent": []})
        self.assertEqual(self.out["longest"], 1)

    def test_the_page_can_call_it_and_only_with_these_fields(self):
        schema = json.loads((SHELL / "experiments" / "search" / "schema.json").read_text(encoding="utf-8"))[0]
        search = next(fn for fn in schema["functions"] if fn["name"] == "search")
        (shown,) = search["parameters"]
        self.assertEqual(shown["type"], "object")
        self.assertEqual(set(shown["properties"]), {"id", "host", "text"})
        self.assertEqual(shown["properties"]["text"]["maxLength"], 65536)
        parent = (SHELL / "experiments" / "search" / "parent.js").read_text(encoding="utf-8")
        # The tab and the principal are the calling page's own, never the page's to give.
        self.assertIn(
            "search: call(shown => search.search(shown, { browser: context.xulBrowser, principal: context.principal })),",
            parent,
        )
        self.assertIn("const MAX_QUERY_LENGTH = 65536;", MODULE.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
