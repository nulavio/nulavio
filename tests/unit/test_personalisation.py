"""UX6 safe personalisation: no option can turn a protection off.

Every option Nulavio offers is declared once in browser/shell/shared/options.json. These tests
prove, from that one list, that no option writes a protection pref (the Guard's lists, the
forbidden map, the baseline and a guarded prefix set), and they pin every pref writer in every
privileged module, so a new writer anywhere needs a reviewed change here.
"""

from __future__ import annotations

import json
import re
import sys
import unittest
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SHELL = ROOT / "browser" / "shell"
sys.path.insert(0, str(ROOT / "launcher"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from nulavio_launcher import profile  # noqa: E402
from test_prefs_and_guard import FORBIDDEN  # noqa: E402

OPTIONS = SHELL / "shared" / "options.json"
KINDS = {"cosmetic", "routing", "command", "quick-action"}

# Prefixes and names an option may never write: protections, what sites can see about the
# system (LookAndFeel), telemetry and remote control, and Nulavio's own protection prefs.
GUARDED_PREFIXES = (
    "privacy.",
    "network.",
    "security.",
    "browser.safebrowsing.",
    "dom.security.",
    "browser.contentblocking.",
    "browser.search.",
    "signon.",
    "extensions.",
    "xpinstall.",
    "app.update.",
    "services.settings.",
    "fission.",
    "media.peerconnection.",
    "devtools.",
    "remote.",
    "marionette.",
    "general.config.",
    "permissions.",
    "identity.",
    "datareporting.",
    "toolkit.telemetry.",
    "browser.ml.",
    "ui.",
    "browser.display.document_color_use",
    "layout.css.prefers-reduced-transparency.enabled",
    "browser.startup.homepage",
    "browser.newtabpage.enabled",
    "nulavio.ai.",
    "nulavio.assistant.",
    "nulavio.guard.",
    "nulavio.passwords.",
    "nulavio.dns.",
    "nulavio.privacy.",
    "nulavio.routing.",
    "nulavio.vault.",
    "nulavio.profile.",
    "nulavio.profiles.",
    "nulavio.search.",
    "nulavio.connect.",
)

# The only guarded prefs an option may write, each tied to the one kind whose behaviour tests cover it.
ALLOWED_BY_KIND = {"routing": {"nulavio.routing.fallbackProfile", "nulavio.routing.fallbackPath"}}

# Every pref writer in the privileged code: each call (method and first argument) with how many times
# it appears. A new call anywhere, even one that reuses a pinned name, changes a count and fails here
# until it is reviewed: an option could otherwise reach a protection through another module.
PREF_WRITERS = {
    # at the Shell's start, in an engine no bridge started: a killed bridge's four temporary values, only with its
    # "agent:pid" mark (#827, R36; test_the_ai_module_clears_only_a_killed_bridges_temporary_values)
    "NulavioAI.sys.mjs": {"clearUserPref(name)": 1},
    "NulavioAccountRules.sys.mjs": {"setStringPref(OFFERED_PREF)": 1},  # which services were offered here (#220)
    # in an engine an agent drives only: the engine's Local Network Access and restoring a backup, on the default branch
    # and locked, never saved to the profile (#243, LOCAL_NETWORK_PREFS and AGENT_ENGINE_PREFS;
    # test_the_agent_network_module_pins_only_local_network_access)
    "NulavioAgentNetwork.sys.mjs": {"setBoolPref(name)": 1, "setIntPref(name)": 1, "lockPref(name)": 1},
    "NulavioConnect.sys.mjs": {"clearUserPref(PREF_PREVIOUS)": 1, "setStringPref(PREF_PREVIOUS)": 1},
    # the engine's per-site fingerprinting list, from the sites' time zone permissions (#79, ADR 0017); and the
    # engine's set without its three accessibility entries while the person's setting says so, with the bar that
    # offers that setting once (ADR 0018). The per-site list is also handed to the engine again, unchanged, after
    # the general set changed (#405): two more of each write
    "NulavioFingerprinting.sys.mjs": {
        "clearUserPref(GRANULAR)": 3,
        "setStringPref(GRANULAR)": 3,
        "clearUserPref(OVERRIDES)": 1,
        "setStringPref(OVERRIDES)": 1,
        "clearUserPref(WRITTEN)": 1,
        "setStringPref(WRITTEN)": 1,
        "setBoolPref(OFFERED)": 2,
        "clearUserPref(SHARE)": 1,
        "setBoolPref(SHARE)": 2,
    },
    "NulavioGuard.sys.mjs": {"clearUserPref(name)": 1, "setBoolPref(name)": 1, "setIntPref(name)": 1, "setStringPref(name)": 1},
    "NulavioLayout.sys.mjs": {
        'setBoolPref("sidebar.verticalTabs")': 2,
        "setBoolPref(PREF_CHOICE_PENDING)": 4,
        "setBoolPref(PREF_IMMERSIVE)": 1,
        "setBoolPref(PREF_SHELL_START)": 1,
        "setIntPref(PREF_ADOPTION_VERSION)": 1,
        'setStringPref("sidebar.visibility")': 2,
        "setStringPref(PREF_BEFORE_FOCUS)": 1,
    },
    # the engine's switch for the meeting apps' link schemes only, from the profile's choice (#221)
    "NulavioMeetings.sys.mjs": {"clearUserPref(pref)": 1, "setBoolPref(pref)": 1},
    "NulavioPasswords.sys.mjs": {"clearUserPref(PREF_DISMISSED)": 1, "setBoolPref(name)": 1, "setStringPref(PREF_DISMISSED)": 2},
    "NulavioPersonalise.sys.mjs": {
        "clearUserPref(pref)": 1,
        "setBoolPref(pref)": 1,
        "setIntPref(pref)": 1,
        "setStringPref(pref)": 1,
    },
    "NulavioPrivacy.sys.mjs": {
        "setBoolPref(PREF_DNS_CHOSEN)": 2,
        'setIntPref("network.trr.mode")': 1,
        "setIntPref(PREF_SEEDED)": 1,
        'setStringPref("browser.contentblocking.category")': 1,
        'setStringPref("network.trr.custom_uri")': 1,
        'setStringPref("network.trr.uri")': 1,
        "setStringPref(PREF_FIRSTRUN)": 1,
    },
    "NulavioProfiles.sys.mjs": {
        "setBoolPref(PREF_START_CHOOSER)": 1,
        "setIntPref(PREF_START_PROFILE)": 1,
        "setStringPref(PREF_COLORS)": 2,
        "setStringPref(PREF_COLOR_MIGRATION)": 3,
    },
    "NulavioRouting.sys.mjs": {
        "clearUserPref(FALLBACK_PATH_PREF)": 1,
        "clearUserPref(FALLBACK_PREF)": 1,
        "clearUserPref(RULES_PREF)": 1,  # a rule write the group did not take, undone here (#1170)
        "setBoolPref(ENABLED_PREF)": 1,
        "setBoolPref(IN_PAGE_PREF)": 1,
        "setIntPref(FALLBACK_PREF)": 1,
        "setStringPref(FALLBACK_PATH_PREF)": 1,
        "setStringPref(RULES_PREF)": 2,  # the rules, and the rules from before a write the group did not take (#1170)
    },
    "NulavioSearch.sys.mjs": {"setBoolPref(pref)": 1, "setIntPref(PREF_MIGRATION)": 1, "setStringPref(PREF_OPTIN)": 1},
    # the web services the person added for translation, the target language, and whether private windows offer
    # them (#156): never a protection, only what the person chose in Settings
    "NulavioServices.sys.mjs": {
        "setStringPref(PREF_TRANSLATE)": 1,
        "setStringPref(PREF_LANGUAGE)": 1,
        "setBoolPref(PREF_PRIVATE)": 1,
    },
    # What's new (#198): the newest version this profile was told about, and the bar's own switch; no protection.
    # #322: the engine's switches that keep the page's title out of the window's; only false is written (test_window_title).
    # #1490: marks Firefox's own introduced-button pref when sidebar-button is removed in Immersive so restart keeps it removed.
    "NulavioWindow.sys.mjs": {
        "clearUserPref(titlePref)": 1,
        'setBoolPref("browser.toolbarbuttons.introduced.sidebar-button")': 1,
        "setBoolPref(titlePref)": 1,
    },
    "NulavioWhatsNew.sys.mjs": {"setBoolPref(PREF_NOTICE)": 1, "setStringPref(PREF_SEEN)": 3},
}
# Every nsIPrefBranch mutator, and Preferences.sys.mjs.
WRITER = re.compile(
    r"(?:\.(set(?:Bool|Int|String|Char)Pref|setComplexValue|clearUserPref|lockPref|unlockPref|deleteBranch|resetBranch)"
    r"|\bPreferences\.(set|reset|lock|unlock))\(\s*([^,)]+)"
)
PRIVILEGED_CODE = (SHELL / "modules", ROOT / "browser" / "branding" / "nulavio", SHELL / "experiments", SHELL / "background.js")


def options() -> list[dict]:
    return json.loads(OPTIONS.read_text(encoding="utf-8"))["options"]


def locale(name: str) -> dict:
    return json.loads((SHELL / "_locales" / name / "messages.json").read_text(encoding="utf-8"))


def watched_prefs() -> list[str]:
    source = (SHELL / "modules" / "NulavioGuard.sys.mjs").read_text(encoding="utf-8")
    block = source[source.index("WATCHED_PREFS = Object.freeze([") :]
    return re.findall(r'"([^"]+)"', block[: block.index("]);")])


def sensitive_prefs() -> list[str]:
    source = (SHELL / "modules" / "NulavioProfiles.sys.mjs").read_text(encoding="utf-8")
    block = source[source.index("SENSITIVE_PREFS = Object.freeze({") :]
    return re.findall(r'^\s*"([^"]+)":', block[: block.index("});")], re.M)


def guarded_names() -> set[str]:
    rules = json.loads((ROOT / "browser" / "config" / "guard-rules.json").read_text(encoding="utf-8"))["rules"]
    baseline = [p.name for p in profile.baseline_prefs() if p.category not in {"ui", "theme"}]
    return set(watched_prefs()) | set(FORBIDDEN) | {r["pref"] for r in rules} | set(sensitive_prefs()) | set(baseline)


def is_guarded(pref: str, names: set[str]) -> bool:
    if pref in names or pref.startswith(GUARDED_PREFIXES):
        return True
    # WATCHED_PREFS entries ending in "." watch a whole branch.
    return any(name.endswith(".") and pref.startswith(name) for name in names)


def violations(entries: list[dict], names: set[str]) -> list[str]:
    """Each option pref that is guarded and not the reviewed exception of its kind."""
    found = []
    for option in entries:
        allowed = ALLOWED_BY_KIND.get(option["kind"], set())
        for pref in option.get("prefs", []):
            if is_guarded(pref, names) and pref not in allowed:
                found.append(f"{option['id']}: {pref}")
    return found


class _Ids(HTMLParser):
    """Element ids and their data-option value in a static page."""

    def __init__(self):
        super().__init__()
        self.by_id: dict[str, str | None] = {}
        self.marked: list[str] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.by_id[attrs["id"]] = attrs.get("data-option")
        if "data-option" in attrs:
            self.marked.append(attrs["data-option"])


def page_ids(relative: str) -> _Ids:
    parser = _Ids()
    source = (SHELL / relative).read_text(encoding="utf-8")
    if relative.endswith(".mjs"):
        # The settings page's own controls (ADR 0011): an item of a group, { id: "…", …, controlAttrs: { "data-option": "…" } }.
        for element, option in re.findall(r'\{\s*id: "([\w-]+)"[^{}]*controlAttrs: \{[^{}]*"data-option": "(\w+)"', source):
            parser.by_id[element] = option
        parser.marked = re.findall(r'"data-option": "(\w+)"', source)
    else:
        parser.feed(source)
    return parser


class OptionListTest(unittest.TestCase):
    def test_every_option_is_declared_once_with_a_valid_domain(self):
        entries = options()
        ids = [o["id"] for o in entries]
        self.assertEqual(len(ids), len(set(ids)), ids)
        pt, en = locale("pt_BR"), locale("en")
        for option in entries:
            with self.subTest(option=option["id"]):
                self.assertIn(option["kind"], KINDS)
                self.assertTrue(option["values"], "an option needs its values")
                self.assertEqual(len(option["values"]), len(set(map(json.dumps, option["values"]))))
                self.assertIn(option["default"], option["values"])
                self.assertIn(option["labelKey"], pt)
                self.assertIn(option["labelKey"], en)
                if option["writer"] != "engine":  # keyboard commands: the engine's own extension shortcuts
                    self.assertTrue((SHELL / "modules" / f"{option['writer']}.sys.mjs").exists(), option["writer"])
                if option["writer"] == "NulavioPersonalise":
                    # One pref, one pref value per choice, and the default is the cleared pref.
                    self.assertEqual(len(option["prefs"]), 1)
                    self.assertIn(option["prefType"], {"int", "bool", "string"})
                    self.assertEqual(len(option["prefValues"]), len(option["values"]))
                    self.assertEqual(option["prefValues"].count(None), 1)
                    self.assertIsNone(option["prefValues"][option["values"].index(option["default"])])
                    kinds = {"int": int, "bool": bool, "string": str}
                    for value in option["prefValues"]:
                        if value is not None:
                            self.assertIs(type(value), kinds[option["prefType"]], value)

    def test_no_option_writes_a_protection_pref(self):
        self.assertEqual(violations(options(), guarded_names()), [])

    def test_the_protection_check_fails_closed(self):
        names = guarded_names()
        for pref in (
            "privacy.trackingprotection.enabled",
            "ui.useAccessibilityTheme",
            "ui.prefersReducedTransparency",
            "signon.rememberSignons",
            "nulavio.ai.anything",
            "browser.safebrowsing.malware.enabled",
            "network.trr.mode",
            "xpinstall.signatures.required",
        ):
            with self.subTest(pref=pref):
                bad = [{"id": "x", "kind": "cosmetic", "prefs": [pref]}]
                self.assertEqual(violations(bad, names), [f"x: {pref}"])
        # The routing exception is the one pref its kind is reviewed for, nothing next to it.
        self.assertEqual(violations([{"id": "r", "kind": "routing", "prefs": ["nulavio.routing.fallbackProfile"]}], names), [])
        self.assertEqual(
            violations([{"id": "r", "kind": "routing", "prefs": ["nulavio.routing.enabled"]}], names),
            ["r: nulavio.routing.enabled"],
        )
        self.assertEqual(
            violations([{"id": "c", "kind": "cosmetic", "prefs": ["nulavio.routing.fallbackProfile"]}], names),
            ["c: nulavio.routing.fallbackProfile"],
        )

    def test_the_guarded_set_reads_every_source(self):
        names = guarded_names()
        rules = json.loads((ROOT / "browser" / "config" / "guard-rules.json").read_text(encoding="utf-8"))["rules"]
        sources = {
            "watched": watched_prefs(),
            "forbidden": list(FORBIDDEN),
            "guard-rules": [r["pref"] for r in rules],
            "sensitive": sensitive_prefs(),
            "baseline": [p.name for p in profile.baseline_prefs() if p.category not in {"ui", "theme"}],
        }
        for source, members in sources.items():
            with self.subTest(source=source):
                self.assertGreater(len(members), 5, "a parser that returns nothing would hide a whole source")
                for name in members:
                    self.assertTrue(is_guarded(name, names), name)
        # Names only a source covers (no prefix does): if that source stopped being read, they would pass.
        for name in (
            "browser.formfill.enable",
            "app.normandy.enabled",
            "app.shield.optoutstudies.enabled",
            "nimbus.rollouts.enabled",
        ):
            with self.subTest(name=name):
                self.assertFalse(is_guarded(name, set()), "covered by a prefix: not a probe of its source")
                self.assertTrue(is_guarded(name, names))
                self.assertEqual(violations([{"id": "x", "kind": "cosmetic", "prefs": [name]}], names), [f"x: {name}"])

    def test_every_option_control_is_marked_both_ways(self):
        declared = {o["id"]: o for o in options()}
        pages: dict[str, _Ids] = {}
        for option in declared.values():
            for location in option["ui"]:
                page, _, element = location.partition("#")
                parsed = pages.setdefault(page, page_ids(page))
                with self.subTest(location=location):
                    self.assertIn(element, parsed.by_id)
                    self.assertEqual(parsed.by_id[element], option["id"])
        for page in ("settings/settings.html", "settings/native/panes.mjs", "newtab/newtab.html", "profiles/popup.html"):
            parsed = pages.setdefault(page, page_ids(page))
            for marked in parsed.marked:
                self.assertIn(marked, declared, f"{page}: data-option={marked} is not in options.json")


class AppearanceApiTest(unittest.TestCase):
    def test_the_appearance_writer_takes_its_pref_from_the_list(self):
        source = (SHELL / "modules" / "NulavioPersonalise.sys.mjs").read_text(encoding="utf-8")
        self.assertIn('"resource://builtin-addons/nulavio-shell/shared/options.json"', source)
        self.assertIn("const [pref] = entry.prefs;", source)
        self.assertIn('found.writer !== "NulavioPersonalise"', source)
        for forbidden in ("ui.useAccessibilityTheme", "ui.prefersReducedTransparency", "document_color_use"):
            self.assertNotIn(f'"{forbidden}"', source)

    def test_every_shell_page_paints_the_appearance_first(self):
        for page in sorted(SHELL.rglob("*.html")):
            if "dev" in page.relative_to(SHELL).parts:
                continue  # the component gallery shows the production CSS only
            scripts = re.findall(r'<script type="module" src="([^"]+)"', page.read_text(encoding="utf-8"))
            with self.subTest(page=str(page.relative_to(SHELL))):
                self.assertTrue(scripts and scripts[0].endswith("lib/appearance.js"), scripts)
        painter = (SHELL / "lib" / "appearance.js").read_text(encoding="utf-8")
        # Only looks: two attributes on <html>, nothing else on the page.
        self.assertEqual(set(re.findall(r"root\.dataset\.(\w+) =", painter)), {"accent", "contrast", "ambience", "transparency"})
        self.assertNotIn("innerHTML", painter)

    def test_the_api_reads_and_opens_settings_and_sets_nothing(self):
        # The options are set by the browser's settings page, which calls the module (it refuses a value
        # that is not declared). A Shell page can read the look and ask for the settings page: no setter
        # crosses to it.
        schema = json.loads((SHELL / "experiments" / "personalise" / "schema.json").read_text(encoding="utf-8"))[0]
        functions = {f["name"]: f for f in schema["functions"]}
        self.assertEqual(set(functions), {"state", "openSettings"})
        # ADR 0008: a page names a pane or a section; the host maps it to a fixed list. No address crosses.
        self.assertEqual(
            [(p["name"], p["type"], p.get("optional")) for p in functions["openSettings"]["parameters"]],
            [("where", "string", True), ("replace", "boolean", True)],
        )
        module = (SHELL / "modules" / "NulavioPersonalise.sys.mjs").read_text(encoding="utf-8")
        self.assertIn('throw new PersonaliseError("invalid-value")', module)
        declared = {o["id"]: o for o in options()}
        self.assertEqual(declared["moreContrast"]["values"], [False, True])

    def test_the_options_match_the_token_variants(self):
        tokens = json.loads((ROOT / "docs" / "brand" / "tokens.json").read_text(encoding="utf-8"))
        variants = tokens["$extensions"]["nulavio.variants"]
        declared = {o["id"]: o for o in options()}
        accent = variants["accent"]
        self.assertEqual(declared["accent"]["prefs"], [accent["pref"]])
        self.assertEqual(declared["accent"]["values"], [accent["base"], *accent["values"]])
        self.assertEqual(declared["accent"]["prefValues"][1:], [v["prefValue"] for v in accent["values"].values()])
        contrast = variants["contrast"]
        self.assertEqual(declared["moreContrast"]["prefs"], [contrast["pref"]])
        self.assertEqual(declared["moreContrast"]["prefValues"], [None, contrast["values"]["more"]["prefValue"]])


class CommandsTest(unittest.TestCase):
    """D-UX23: Nulavio's keys are pinned, and none of them unlocks, resumes, grants or turns anything off."""

    def test_the_commands_are_the_declared_ones_with_their_keys(self):
        manifest = json.loads((SHELL / "manifest.json").read_text(encoding="utf-8"))
        declared = next(o for o in options() if o["id"] == "shortcuts")
        self.assertEqual(sorted(manifest["commands"]), sorted(declared["values"]))
        keys = {name: c["suggested_key"]["default"] for name, c in manifest["commands"].items()}
        self.assertEqual(
            keys,
            {
                "_execute_action": "Alt+Shift+P",
                "open-assistant": "Alt+Shift+A",
                "toggle-focus": "Ctrl+Alt+F",
                "toggle-immersive": "Ctrl+Alt+I",
                "lock-profile": "Ctrl+Alt+B",
                "copy-link-to-highlight": "Ctrl+Alt+C",  # #157, #469
                "open-actions": "Ctrl+Alt+P",  # #321
            },
        )
        self.assertEqual(len(set(keys.values())), len(keys))

    def test_no_key_lowers_a_protection(self):
        source = (SHELL / "background.js").read_text(encoding="utf-8")
        block = source[source.index("// -- Nulavio keys (UX6, D-UX23)") : source.index('// -- "@ia" in the address bar')]
        for forbidden in ("nulavioVault", "unlock", "setStopped(false)", "grant", "autonomy", "nulavioGuard", "Services."):
            self.assertNotIn(forbidden, block)
        # The lock key only opens the menu; the menu runs the same confirmation as its button.
        self.assertIn("browser.action.openPopup(", block)
        popup = (SHELL / "profiles" / "popup.js").read_text(encoding="utf-8")
        take = popup[popup.index("async function takeLockRequest") : popup.index("localize();")]
        self.assertIn("lock.click()", take)
        self.assertNotIn("nulavioVault", take)


class QuickActionsTest(unittest.TestCase):
    def test_quick_actions_are_pinned_and_none_lowers_a_protection(self):
        source = (SHELL / "modules" / "NulavioWindow.sys.mjs").read_text(encoding="utf-8")
        added = re.findall(r'addAction\(\s*("[^"]+"|QUICK_ACTION)', source)
        names = [json.loads(a) if a.startswith('"') else "nulavio-assistant" for a in added]
        declared = next(o for o in options() if o["id"] == "quickActions")
        self.assertEqual(sorted(names), sorted(declared["values"]))
        # The list stop() removes is the list start() added (#321): none is left in the engine after the Shell stops.
        listed = re.search(r"const QUICK_ACTIONS = Object\.freeze\(\[(.*?)\]\)", source, re.S).group(1)
        removed = ["nulavio-assistant" if n.strip() == "QUICK_ACTION" else json.loads(n) for n in listed.split(",") if n.strip()]
        self.assertEqual(sorted(removed), sorted(names))
        block = source[source.index('addAction("nulavio-settings"') : source.index("  stop() {")]
        for forbidden in ("NulavioVault", "unlock", "setStopped", "grant", "autonomy", "NulavioGuard", "Services.prefs.set"):
            self.assertNotIn(forbidden, block)
        for name in [f"nulavio-quickaction-{n.removeprefix('nulavio-')}" for n in declared["values"]]:
            for ftl in (
                ROOT / "browser" / "branding" / "nulavio" / "locales" / "en-US" / "brand.ftl",
                ROOT / "browser" / "l10n" / "pt-BR" / "browser" / "branding" / "nulavio" / "brand.ftl",
            ):
                self.assertRegex(ftl.read_text(encoding="utf-8"), rf"(?m)^{name} = \S")


class RoutingFallbackTest(unittest.TestCase):
    def test_only_links_from_other_apps_use_the_default_destination(self):
        """M5 review: typed addresses (M4b) and links in pages (M5) never move by a default."""
        source = (SHELL / "modules" / "NulavioRouting.sys.mjs").read_text(encoding="utf-8")
        calls = re.findall(r"decide\(\{[^}]*\}\)", source)
        with_fallback = [c for c in calls if "fallbackProfileId" in c]
        self.assertEqual(len(with_fallback), 2, calls)  # handleCommandLine and #dispatchOne (M4a)
        for name in ("routeNavigation(", "#onOpeningRequest(subject) {"):
            body = source[source.index(name) : source.index("\n  }\n", source.index(name))]
            self.assertNotIn("fallbackProfileId", body, name)
        # It applies only in the instance that receives links from other apps (the group's default).
        # Decided from profiles.ini when the command line arrives (the engine's in-memory default is not used).
        self.assertIn('Services.dirsvc.get("UAppData", Ci.nsIFile)', source)
        self.assertNotIn("groupToolkitProfile", source)


class PrefWriterInventoryTest(unittest.TestCase):
    def test_every_privileged_pref_writer_is_pinned(self):
        found: dict[str, dict[str, int]] = {}
        for place in PRIVILEGED_CODE:
            files = [place] if place.is_file() else sorted(p for p in place.rglob("*") if p.suffix in {".mjs", ".js"})
            for path in files:
                calls = Counter(
                    f"{m.group(1) or 'Preferences.' + m.group(2)}({m.group(3).strip()})"
                    for m in WRITER.finditer(path.read_text(encoding="utf-8"))
                )
                if calls:
                    found[path.name] = dict(calls)
        self.assertEqual(found, PREF_WRITERS)

    def test_the_agent_network_module_pins_only_local_network_access(self):
        """#243: in an engine an agent drives, the default branch of the engine's Local Network Access prefs, then a
        lock; only there (its environment), only stricter values, and never a pref an enterprise policy locked. The
        same for one more pref there: restoring a backup, off (it starts the restored profile's engine)."""
        source = (SHELL / "modules" / "NulavioAgentNetwork.sys.mjs").read_text(encoding="utf-8")
        listed = source[
            source.index("export const LOCAL_NETWORK_PREFS") : source.index("]);", source.index("LOCAL_NETWORK_PREFS"))
        ]
        self.assertEqual(
            re.findall(r'\["([\w.\-]+)", (true|false|\d+)\]', listed),
            [("network.lna.enabled", "true"), ("network.lna.blocking", "true"),
             ("network.lna.allow_top_level_navigation", "false"), ("permissions.default.local-network", "2"),
             ("permissions.default.loopback-network", "2")],
        )  # fmt: skip
        others = source[source.index("export const AGENT_ENGINE_PREFS") : source.index("]);", source.index("AGENT_ENGINE_PREFS"))]
        self.assertEqual(re.findall(r'\["([\w.\-]+)", (true|false|\d+)\]', others), [("browser.backup.restore.enabled", "false")])
        loop = "for (const [name, value] of [...LOCAL_NETWORK_PREFS, ...AGENT_ENGINE_PREFS]) {"
        body = source[source.index("  async arm() {") : source.index("  observe(subject, topic) {")]
        self.assertIn("if (this.#armed || !this.driven()) {", body)
        self.assertIn('const defaults = Services.prefs.getDefaultBranch("");', body)
        self.assertIn(loop, body)
        self.assertIn("if (Services.prefs.prefIsLocked(name)) {", body)
        # a lock to another value (an enterprise policy) stops the start: READY_FILE is written only after the loop
        locked = body[body.index("if (Services.prefs.prefIsLocked(name)) {") : body.index("if (Services.prefs.prefHasUserValue")]
        self.assertIn("if (current !== value) {", locked)
        self.assertIn("throw new Error(", locked)
        self.assertLess(body.index(loop), body.index("READY_FILE"))
        # a value of the person's equal to the forced one is left alone: a default equal to it would drop it from prefs.js
        self.assertIn("if (Services.prefs.prefHasUserValue(name) && current === value) {", body)
        self.assertLess(body.index("current === value"), body.index("defaults.setBoolPref"))
        self.assertIn("return Boolean(Services.env.get(WORKSPACE_ENV));", source)

    def test_the_ai_module_clears_only_a_killed_bridges_temporary_values(self):
        """#827: the Shell clears what a bridge writes in one of the user's profiles (the launcher's TEMPORARY_PREFS) and
        nothing else, never in an engine a bridge started, and never a value an enterprise policy locked."""
        from nulavio_launcher.ai import workspace

        source = (SHELL / "modules" / "NulavioAI.sys.mjs").read_text(encoding="utf-8")
        constants = dict(re.findall(r'^const (\w+_PREF) = "([\w.]+)";', source, re.M))
        listed = re.search(r"^const TEMPORARY_PREFS = \[(.*)\];$", source, re.M).group(1).split(", ")
        names = {item.strip('"') if item.startswith('"') else constants[item] for item in listed}
        self.assertEqual(names, set(workspace.TEMPORARY_PREFS))
        body = source[source.index("  async clearStaleMarks() {") : source.index("  overview() {")]
        self.assertIn("if (Services.env.get(WORKSPACE_ENV) || !Services.prefs.getStringPref(WORKSPACE_PREF, ", body)
        self.assertIn('"").includes(":")', body)
        self.assertIn("|| (await this.workspaceAgent())) {", body)
        self.assertIn("for (const name of TEMPORARY_PREFS) {", body)
        self.assertIn("if (Services.prefs.prefHasUserValue(name) && !Services.prefs.prefIsLocked(name)) {", body)
        self.assertEqual(source.count("Services.prefs.clearUserPref("), 1)

    def test_the_meetings_module_writes_only_the_meeting_apps_switches(self):
        source = (SHELL / "modules" / "NulavioMeetings.sys.mjs").read_text(encoding="utf-8")
        self.assertIn('export const SCHEMES = Object.freeze(["zoommtg", "zoomus", "msteams"]);', source)
        self.assertIn("const external = scheme => `network.protocol-handler.external.${scheme}`;", source)
        body = source[source.index("function apply(changed) {") : source.index("let observer")]
        self.assertIn("const pref = external(scheme);", body)
        self.assertIn("Services.prefs.setBoolPref(pref, false);", body)  # never true: an app is never forced
        self.assertIn("} else if (changed && Services.prefs.prefHasUserValue(pref)", body)  # never cleared at a start
        self.assertIn("apply(false);", source)
        self.assertNotIn("Services.prefs.set", source.replace("Services.prefs.setBoolPref(pref, false);", ""))

    def test_the_window_writes_only_false_to_the_engines_title_switches(self):
        """#322 (review): the window title switch only ever hides; the engine's two switches and nothing else."""
        source = (SHELL / "modules" / "NulavioWindow.sys.mjs").read_text(encoding="utf-8")
        prefs = '"privacy.exposeContentTitleInWindow", "privacy.exposeContentTitleInWindow.pbm"'
        self.assertIn(f"const TITLE_PREFS = Object.freeze([{prefs}]);", source)
        body = source[source.index("  #pageTitle(changed) {") : source.index("  #open(win, path) {")]
        self.assertIn("for (const titlePref of TITLE_PREFS) {", body)
        self.assertIn("Services.prefs.setBoolPref(titlePref, false);", body)  # never true
        self.assertIn("} else if (changed && Services.prefs.prefHasUserValue(titlePref)", body)  # never cleared at a start
        self.assertIn("if (Services.prefs.prefIsLocked(titlePref)) {", body)
        rest = (
            source.replace("Services.prefs.setBoolPref(titlePref, false);", "")
            .replace("Services.prefs.clearUserPref(titlePref);", "")
            .replace('Services.prefs.setBoolPref("browser.toolbarbuttons.introduced.sidebar-button", true);', "")
        )
        self.assertEqual(WRITER.findall(rest), [])
        # #1490: the introduced-button marker is written only inside the Immersive removal guard, never when locked.
        guard = source[source.index("  #keepVerticalTabsOnButtonRemoval() {") : source.index("  #loadSheet(win) {")]
        self.assertIn('Services.prefs.setBoolPref("browser.toolbarbuttons.introduced.sidebar-button", true);', guard)
        self.assertIn('!Services.prefs.prefIsLocked("browser.toolbarbuttons.introduced.sidebar-button")', guard)

    def test_the_appearance_module_writes_only_inside_set(self):
        source = (SHELL / "modules" / "NulavioPersonalise.sys.mjs").read_text(encoding="utf-8")
        body = source[source.index("  async set(id, value) {") : source.index("  /** Calls `listener` when")]
        self.assertEqual(len(WRITER.findall(body)), 4)
        self.assertEqual(len(WRITER.findall(source)), 4)
        self.assertEqual(re.findall(r"\bconst \[?pref\]? =", source), ["const [pref] =", "const [pref] ="])


if __name__ == "__main__":
    unittest.main()
