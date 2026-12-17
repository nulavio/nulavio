"""Nulavio Shell built-in add-on: manifest, privacy, i18n and packaging."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "build"))
sys.path.insert(0, str(ROOT / "tests" / "lib"))

import make_shell  # noqa: E402
from node_tool import requires_node  # noqa: E402

SHELL = ROOT / "browser" / "shell"
ALLOWED_PERMISSIONS = {"activeTab", "downloads", "management", "menus", "privacy", "search"}
FLOW_E_TYPES = {".appimage", ".sh", ".run", ".desktop", ".deb", ".rpm", ".flatpakref"}  # docs/brand/ux-flows.md


def locale(name: str) -> dict:
    return json.loads((SHELL / "_locales" / name / "messages.json").read_text(encoding="utf-8"))


class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.manifest = make_shell.manifest()

    def test_identity(self):
        self.assertEqual(self.manifest["manifest_version"], 3)
        self.assertEqual(self.manifest["browser_specific_settings"]["gecko"]["id"], "shell@nulavio.net")
        self.assertRegex(self.manifest["version"], r"^\d+\.\d+\.\d+$")

    def test_least_privilege(self):
        self.assertEqual(set(self.manifest["permissions"]), ALLOWED_PERMISSIONS)
        for key in (
            "host_permissions",
            "optional_permissions",
            "optional_host_permissions",
            "content_scripts",
            "web_accessible_resources",
            "externally_connectable",
            "content_security_policy",
        ):
            self.assertNotIn(key, self.manifest, f"{key} widens the Shell's reach or relaxes its CSP")

    def test_no_remote_resources_or_inline_code(self):
        for page in SHELL.rglob("*.html"):
            text = page.read_text(encoding="utf-8")
            with self.subTest(page=page.name):
                self.assertNotRegex(text, r"""(src|href)=["']https?:""", "remote resource")
                self.assertNotRegex(text, r"<script(?![^>]*\bsrc=)", "inline script")
                self.assertNotIn("style=", text, "inline style")
        for script in [*SHELL.rglob("*.js"), *SHELL.rglob("*.mjs")]:
            text = script.read_text(encoding="utf-8")
            with self.subTest(script=script.name):
                self.assertNotRegex(
                    text, r"\.(innerHTML|outerHTML)\s*=|insertAdjacentHTML|document\.write", "HTML injection sink"
                )
                self.assertNotRegex(
                    text,
                    r"\bfetch\(|XMLHttpRequest|WebSocket|sendBeacon|newChannel|loadSubScript",
                    "the Shell makes no network requests",
                )
                self.assertNotRegex(text, r"\beval\(|new Function\(")
                # The only resource a privileged module reads itself: the engine's own profile icons.
                for match in __import__("re").finditer(r"asyncFetch\(\s*\{\s*uri:\s*`([^`]+)`", text):
                    self.assertTrue(match.group(1).startswith("chrome://browser/content/profiles/assets/"), match.group(1))

    def test_flow_e_has_no_open_action(self):
        warning = (SHELL / "warning" / "warning.js").read_text(encoding="utf-8")
        self.assertNotIn("downloads.open", warning)
        self.assertNotIn("downloads.open", json.dumps(self.manifest))

    def test_risky_types_cover_flow_e(self):
        source = (SHELL / "lib" / "risky.js").read_text(encoding="utf-8")
        listed = set(re.findall(r'"(\.[a-z0-9]+)"', source))
        self.assertTrue(listed >= FLOW_E_TYPES, FLOW_E_TYPES - listed)


class LocaleTest(unittest.TestCase):
    def test_same_keys_and_placeholders(self):
        en, pt = locale("en"), locale("pt_BR")
        self.assertEqual(set(en), set(pt))
        for key in en:
            with self.subTest(key=key):
                self.assertEqual(set(en[key].get("placeholders", {})), set(pt[key].get("placeholders", {})))
                self.assertTrue(pt[key]["message"].strip())

    def test_every_referenced_key_exists(self):
        keys = set(locale("en"))
        referenced = set()
        for page in SHELL.rglob("*.html"):
            text = page.read_text(encoding="utf-8")
            referenced |= set(re.findall(r'data-i18n="([A-Za-z0-9_]+)"', text))
            referenced |= {pair.split(":")[1] for pair in re.findall(r'data-i18n-attr="([^"]+)"', text)}
        for script in SHELL.rglob("*.js"):
            referenced |= set(re.findall(r'\bt\("([A-Za-z0-9_]+)"', script.read_text(encoding="utf-8")))
        referenced |= {m[6:-2] for m in re.findall(r"__MSG_[A-Za-z0-9]+__", json.dumps(make_shell.manifest()))}
        self.assertEqual(referenced - keys, set())

    def test_the_phone_page_names_no_place_the_companion_is_not(self):
        # ADR 0005's release order: the page never sends people to an app they cannot get. F-Droid
        # closed the inclusion request on 2026-11-11 (#207); the signed APK comes with every release
        # that offers pairing (ADR 0014, publish_release.sh refuses one without it) and the download
        # page offers it.
        for name in ("en", "pt_BR"):
            with self.subTest(locale=name):
                hint = locale(name)["phoneScanHint"]["message"]
                self.assertNotIn("F-Droid", hint)
                self.assertNotIn("Play", hint)
                self.assertIn("nulavio.net", hint)

    # design-system.md, Calmaria: no Unicode pseudo-icons in messages or in what the pages draw. They
    # changed with the desktop font and were read aloud; states use SVG icons and words.
    PSEUDO_ICONS = "◇⌑◷◈▤⯃⚠■Ⅱ✓●▸"

    def test_no_unicode_pseudo_icons(self):
        found = []
        for name in ("en", "pt_BR"):
            for key, entry in locale(name).items():
                found += [f"{name}:{key}" for ch in self.PSEUDO_ICONS if ch in entry["message"]]
        for path in [*SHELL.rglob("*.js"), *SHELL.rglob("*.mjs"), *SHELL.rglob("*.html"), *SHELL.rglob("*.css")]:
            code = re.sub(r"/\*.*?\*/|<!--.*?-->", "", path.read_text(encoding="utf-8"), flags=re.S)
            code = re.sub(r"(^|\s)//.*", "", code)  # line comments (not "https://")
            found += [f"{path.relative_to(SHELL)}:{ch}" for ch in self.PSEUDO_ICONS if ch in code]
        self.assertEqual(found, [])


MODULES = SHELL / "modules"


def module_text(name: str) -> str:
    return (MODULES / name).read_text(encoding="utf-8")


API_NAMES = ("nulavioSearch", "nulavioProfiles", "nulavioRouting", "nulavioConnect", "nulavioVault", "nulavioAI")
API_NAMES += ("nulavioGuard", "nulavioPrivacy", "nulavioPasswords")
API_NAMES += ("nulavioLayout", "nulavioPersonalise", "nulavioWhatsNew")
API_NAMES += ("nulavioServices",)  # web services on a click, for translation (#156)


class PrivilegedApiTest(unittest.TestCase):
    """The Shell's experiment APIs: what they reach, and nothing more."""

    def setUp(self):
        self.manifest = make_shell.manifest()

    def test_parent_scripts_declare_nothing_at_top_level(self):
        # The engine loads every experiment's parent script into one shared scope: a top-level
        # const/let/class/function in two of them stops the second API from loading.
        for name, api in self.manifest["experiment_apis"].items():
            with self.subTest(api=name):
                source = (SHELL / api["parent"]["script"]).read_text(encoding="utf-8")
                top = re.findall(r"^(?:const|let|var|class|function|async function)\s+(\w+)", source, re.M)
                self.assertEqual(top, [], f"{api['parent']['script']} declares {top} at top level")

    def test_only_the_documented_apis(self):
        apis = self.manifest["experiment_apis"]
        self.assertEqual(set(apis), set(API_NAMES))
        for name, api in apis.items():
            with self.subTest(api=name):
                self.assertEqual(api["parent"]["scopes"], ["addon_parent"], "no API code runs in content processes")
                self.assertEqual(api["parent"]["paths"], [[name]])
                self.assertNotIn("child", api)
                self.assertTrue((SHELL / api["parent"]["script"]).is_file())
                schema = json.loads((SHELL / api["schema"]).read_text(encoding="utf-8"))
                self.assertEqual([ns["namespace"] for ns in schema], [name])
        self.assertEqual(apis["nulavioSearch"]["parent"]["events"], ["startup"])
        self.assertEqual(apis["nulavioGuard"]["parent"]["events"], ["startup"])  # independent of the event page
        self.assertEqual(apis["nulavioPrivacy"]["parent"]["events"], ["startup"])  # defaults before the first page
        self.assertEqual(apis["nulavioProfiles"]["parent"]["events"], ["startup"])  # the engine's profile menus (U-T23)
        self.assertEqual(apis["nulavioRouting"]["parent"]["events"], ["startup"])  # links clicked in pages (M5)
        self.assertNotIn("events", apis["nulavioConnect"]["parent"])
        self.assertNotIn("events", apis["nulavioPersonalise"]["parent"])  # lazy: nothing to do at startup
        self.assertEqual(apis["nulavioWhatsNew"]["parent"]["events"], ["startup"])  # the Help entry and the bar (#198)
        self.assertNotIn("events", apis["nulavioServices"]["parent"])  # only the menus' calls

    def test_an_engine_module_is_imported_from_one_address(self):
        # 160.0-0.5 shipped NulavioWhatsNew importing SessionStore from an address the engine no longer has
        # (resource:///modules/sessionstore/): its start-up failed quietly, so neither the Help menu entry
        # nor the bar after an update appeared (#198). Every module that imports the same engine module
        # must use the same address, the one the others are known to load.
        addresses: dict[str, set[str]] = {}
        for module in (SHELL / "modules").glob("*.mjs"):
            for name, address in re.findall(
                r'^\s+(\w+): "((?:resource|moz-src|chrome)://[^"]+)"', module.read_text(encoding="utf-8"), re.M
            ):
                addresses.setdefault(name, set()).add(address)
        mixed = {name: sorted(found) for name, found in addresses.items() if len(found) > 1}
        self.assertEqual(mixed, {})
        self.assertEqual(addresses["SessionStore"], {"moz-src:///browser/components/sessionstore/SessionStore.sys.mjs"})

    def test_parent_scripts_only_bridge_to_the_modules(self):
        for script in (SHELL / "experiments").rglob("parent.js"):
            text = script.read_text(encoding="utf-8")
            with self.subTest(script=str(script.relative_to(SHELL))):
                imports = re.findall(r'importESModule\("([^"]+)"\)', text)
                for url in imports:
                    self.assertTrue(
                        url.startswith("resource://builtin-addons/nulavio-shell/modules/")
                        or url == "resource://gre/modules/ExtensionParent.sys.mjs",
                        url,
                    )
                self.assertNotIn("Services.prefs.set", text)

    def test_layout_exposes_only_fixed_presets_and_first_run_dismissal(self):
        apis = list(self.manifest["experiment_apis"])
        self.assertLess(apis.index("nulavioLayout"), apis.index("nulavioPrivacy"))
        api = self.manifest["experiment_apis"]["nulavioLayout"]
        self.assertEqual(api["parent"]["events"], ["startup"])
        schema = json.loads((SHELL / api["schema"]).read_text())[0]
        names = {f["name"] for f in schema["functions"]}
        self.assertEqual(
            names,
            {
                "state",
                "apply",
                "dismissChoice",
                "toggleFocus",
                "setImmersive",
                "copyLinkToHighlight",
                "openActions",  # #321: one tab's window, the address bar in its actions mode; nothing runs
            },
        )
        # #459: editing the page's text left the browser for an extension the documentation names.
        self.assertNotIn("toggle-page-editing", self.manifest["commands"])
        self.assertFalse((ROOT / "browser" / "shell" / "modules" / "NulavioPageEdit.sys.mjs").exists())
        self.assertNotIn("toggle-keep-above", self.manifest["commands"])  # #460: left to KWin's own window menu
        actions = next(f for f in schema["functions"] if f["name"] == "openActions")
        self.assertEqual([(a["name"], a["type"]) for a in actions["parameters"]], [("tabId", "integer")])
        # ADR 0009: Immersive is one boolean; the tab only says in which window the outcome is announced.
        switch = next(f for f in schema["functions"] if f["name"] == "setImmersive")
        self.assertEqual([(a["name"], a["type"]) for a in switch["parameters"]], [("on", "boolean"), ("tabId", "integer")])
        for name in ("toggleFocus", "copyLinkToHighlight"):  # the tab the key was pressed in, nothing else (#157)
            fn = next(f for f in schema["functions"] if f["name"] == name)
            self.assertEqual(fn["parameters"], [{"name": "tabId", "type": "integer", "minimum": 0}])
        self.assertEqual(self.manifest["commands"]["copy-link-to-highlight"]["suggested_key"]["default"], "Ctrl+Alt+C")
        for name in ("state", "dismissChoice"):
            fn = next(f for f in schema["functions"] if f["name"] == name)
            self.assertEqual(fn["parameters"], [])
        apply = next(f for f in schema["functions"] if f["name"] == "apply")
        self.assertEqual(apply["parameters"], [{"name": "preset", "type": "string", "enum": ["lateral", "top", "focus"]}])

    def test_the_api_offers_pages_nothing_they_do_not_call(self):
        # Least privilege (ADR 0011): the settings live in the browser's own page, which calls the modules
        # directly. What a Shell page can ask of privileged code is only what some Shell page asks: a function
        # stays in a schema while a page that uses its namespace names it.
        pages = [
            p.read_text(encoding="utf-8")
            for p in SHELL.rglob("*.js")
            if not {"experiments", "modules"} & set(p.relative_to(SHELL).parts)
        ]
        for name, api in self.manifest["experiment_apis"].items():
            schema = json.loads((SHELL / api["schema"]).read_text())[0]
            users = [text for text in pages if re.search(rf"\b{name}\b", text)]
            self.assertTrue(users, f"{name}: no Shell page uses it")
            for fn in schema.get("functions", []):
                with self.subTest(api=name, function=fn["name"]):
                    self.assertTrue(
                        any(re.search(rf"\.{fn['name']}\b", text) for text in users),
                        "no Shell page calls it: remove it from the schema and the parent script",
                    )

    def test_profile_selector_is_on_the_toolbar_with_a_shortcut(self):
        self.assertEqual(self.manifest["action"]["default_area"], "navbar")
        self.assertEqual(self.manifest["action"]["default_popup"], "profiles/popup.html")
        self.assertEqual(self.manifest["commands"]["_execute_action"]["suggested_key"]["default"], "Alt+Shift+P")

    def test_the_first_run_steps_are_the_same_in_the_api_and_the_module(self):
        """ "Usar os padrões" sends every step at once: a schema that allows fewer than there are refuses it, and the
        first run never ends (#241 added "updates", and maxItems had stayed at 7)."""
        steps = json.loads(
            re.search(r"FIRSTRUN_STEPS = Object\.freeze\((\[.*?\])\)", module_text("NulavioPrivacy.sys.mjs")).group(1)
        )
        schema = json.loads((SHELL / "experiments" / "privacy" / "schema.json").read_text(encoding="utf-8"))[0]
        param = next(f for f in schema["functions"] if f["name"] == "firstRunDone")["parameters"][0]
        self.assertEqual(param["items"]["enum"], steps)
        self.assertEqual(param["maxItems"], len(steps))

    def test_every_module_error_has_a_message(self):
        en = locale("en")
        text = "".join(module_text(n.name) for n in MODULES.glob("*.sys.mjs"))
        codes = set(re.findall(r'fail\("([a-z-]+)"', text)) | {"disabled", "unregistered", "unexpected"}
        for code in codes:
            self.assertIn(f"err_{code.replace('-', '_')}", en, code)

    # Codes whose one message reads right for every module that throws them. Add one here only when its message
    # does; otherwise give the module a code of its own.
    SHARED_ERROR_CODES = frozenset(
        {
            "bad-request",
            "credentials-in-url",
            "invalid-name",
            "invalid-profile",
            "invalid-url",
            "locked",
            # "That profile was not opened: Nulavio could not check or settle the state of its protection now": the
            # profile panel's switchTo() and routing's openIn() refuse the same staged profile with it (#1040).
            "migrating",
            "name-taken",
            "no-window",
            "not-found",
            # A folder at P.plaintext-migrating with a file system mounted inside it (#1493): the Vault's helper() says
            # the helper's "storage-failed" for it so, and the profile panel's switchTo() refuses the same profile with
            # it; its words name that folder and say to move nothing, which reads right for both.
            "staging-mounted-inside",
            "unknown-provider",
        }
    )

    def test_no_module_throws_another_modules_error_code(self):
        """One code is one message: a code two modules throw shows one module's words for the other's error (#486;
        #495 found the delete page's words for locking the profile in use). It only sees `fail("code")`: a code a
        module passes through from another, as NulavioProfiles did with NulavioSearch's (#495), is not seen."""
        modules: dict[str, set[str]] = {}
        for path in MODULES.glob("*.sys.mjs"):
            for code in re.findall(r'fail\("([a-z-]+)"', path.read_text(encoding="utf-8")):
                modules.setdefault(code, set()).add(path.name)
        shared = {code: sorted(names) for code, names in modules.items() if len(names) > 1}
        self.assertEqual({code: names for code, names in shared.items() if code not in self.SHARED_ERROR_CODES}, {})
        self.assertEqual(self.SHARED_ERROR_CODES - set(shared), set(), "an allowed code is no longer shared")


# An experiment's parent.js with a persistent onChanged (profiles, #1376; personalise, #1378) under Node, with stand-ins
# for the engine: ExtensionAPIPersistent as Firefox 161 has it (ExtensionCommon.sys.mjs: registerEventListener for a live
# page's listener, primeListener for a suspended page's, both through PERSISTENT_EVENTS), an EventManager that keeps what
# it was built with, and a module (exported under the name given) whose subscribers a test calls as the engine's
# notifications do. Arguments: the parent.js, the API's global name, the module's export name.
PERSISTENT_EVENT_DRIVER = r"""
const vm = await import("node:vm");
const { readFileSync } = await import("node:fs");
const source = readFileSync(process.argv[1], "utf8");
const [apiName, exportName] = process.argv.slice(2);
const subscribers = new Set();
const NulavioProfiles = {
  guardLaunches() {},
  unguardLaunches() {},
  subscribe(listener) {
    subscribers.add(listener);
    return () => subscribers.delete(listener);
  },
};
const changed = () => [...subscribers].forEach(listener => listener());
class ExtensionAPIPersistent {
  constructor(extension) {
    this.extension = extension;
  }
  getEventRegistrar(event) {
    if (this.PERSISTENT_EVENTS && Object.hasOwn(this.PERSISTENT_EVENTS, event)) {
      return this.PERSISTENT_EVENTS[event].bind(this);
    }
  }
  registerEventListener(options, params) {
    return this.getEventRegistrar(options.event)?.(options, params).unregister;
  }
  primeListener(event, fire, params, isInStartup) {
    return this.getEventRegistrar(event)?.({ fire, isInStartup }, params);
  }
}
const built = [];
const sandbox = {
  console: { error() {} },
  ExtensionAPI: class {}, // what a plain API extends: it has neither registrar
  ExtensionUtils: { ExtensionError: class extends Error {} },
  ExtensionCommon: {
    ExtensionAPIPersistent,
    EventManager: class {
      constructor(params) {
        built.push(params);
      }
      api() {
        return {};
      }
    },
  },
  ChromeUtils: { importESModule: () => ({ [exportName]: NulavioProfiles }) },
};
vm.createContext(sandbox);
vm.runInContext(source, sandbox);
const fireOf = () => {
  const fire = { calls: 0 };
  fire.async = () => { fire.calls += 1; return Promise.resolve(); };
  return fire;
};
const api = new sandbox[apiName]({ id: "shell@nulavio.net" });
const context = { envType: "addon_parent" };
api.getAPI(context);
const made = built.find(params => params.event === "onChanged" || String(params.name).endsWith(".onChanged"));
const out = {
  persistentClass: api instanceof ExtensionAPIPersistent,
  manager: {
    module: made?.module ?? null,
    event: made?.event ?? null,
    extensionApiIsTheInstance: made?.extensionApi === api,
    sameContext: made?.context === context,
    ownRegister: typeof made?.register === "function",
  },
};
// The live page's listener (the EventManager's register for an ExtensionAPIPersistent).
const live = fireOf();
const unregisterLive = api.registerEventListener?.({ context, event: "onChanged", fire: live }, []);
changed();
out.live = { delivered: live.calls, subscribed: subscribers.size };
unregisterLive?.();
out.live.afterUnregister = subscribers.size;
// The suspended page's: primed, a change fired to the primed fire (which wakes the page), then the woken page's.
const primed = fireOf();
const woken = fireOf();
const handler = api.primeListener?.("onChanged", primed, [], false);
out.primed = { handler: Boolean(handler?.unregister && handler?.convert), subscribed: subscribers.size };
changed();
out.primed.delivered = primed.calls;
handler?.convert(woken, context);
changed();
out.primed.afterConvert = { primed: primed.calls, woken: woken.calls };
handler?.unregister();
out.primed.afterUnregister = subscribers.size;
out.unknownEvent = api.primeListener?.("onSomethingElse", fireOf(), [], false) ?? null;
console.log(JSON.stringify(out));
"""


@requires_node
class ProfilesPersistentEventTest(unittest.TestCase):
    """#1376: the Shell's background is an event page, which the engine suspends when idle. nulavioProfiles.onChanged
    was a plain EventManager (a name and a register, no module and event): its listener went with the page, and a
    rename made while it was suspended never reached the toolbar's tooltip or the link menu. It is a persistent event
    now: named by the module and event the manifest gives it, with a PERSISTENT_EVENTS registrar the engine primes
    while the page is suspended (tests/integration/test_profiles.py test_09b checks it on the engine)."""

    PARENT = SHELL / "experiments" / "profiles" / "parent.js"
    API = "nulavioProfiles"  # the manifest's experiment_apis key
    EXPORT = "NulavioProfiles"

    @classmethod
    def setUpClass(cls):
        done = subprocess.run(
            ["node", "--input-type=module", "-e", PERSISTENT_EVENT_DRIVER, str(cls.PARENT), cls.API, cls.EXPORT],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        cls.out = json.loads(done.stdout)

    def test_the_event_is_named_by_module_and_event_for_the_engine_to_persist(self):
        self.assertTrue(self.out["persistentClass"], "the API is not an ExtensionAPIPersistent")
        manager = self.out["manager"]
        self.assertEqual(manager["module"], self.API)
        self.assertEqual(manager["event"], "onChanged")
        self.assertTrue(manager["extensionApiIsTheInstance"], manager)
        self.assertTrue(manager["sameContext"], manager)
        # With a register of its own the EventManager would not go through PERSISTENT_EVENTS for a live page.
        self.assertFalse(manager["ownRegister"], manager)

    def test_the_module_and_event_names_resolve_in_the_manifest_and_schema(self):
        # The engine looks the API up by the module name (extension.apiManager.getAPI) to find its primeListener: the
        # name is the manifest's experiment_apis key, which the schema's namespace and the class's global repeat.
        apis = make_shell.manifest()["experiment_apis"]
        self.assertIn(self.out["manager"]["module"], apis)
        api = apis[self.out["manager"]["module"]]
        self.assertEqual(api["parent"]["scopes"], ["addon_parent"])
        schema = json.loads((SHELL / api["schema"]).read_text(encoding="utf-8"))
        self.assertEqual([ns["namespace"] for ns in schema], [self.out["manager"]["module"]])
        self.assertIn(self.out["manager"]["event"], [event["name"] for event in schema[0]["events"]])
        source = self.PARENT.read_text(encoding="utf-8")
        self.assertIn(f"this.{self.out['manager']['module']} = class extends", source)

    def test_a_live_pages_listener_hears_each_change_until_removed(self):
        self.assertEqual(self.out["live"], {"delivered": 1, "subscribed": 1, "afterUnregister": 0})

    def test_a_suspended_pages_primed_listener_wakes_it_then_hands_over(self):
        primed = self.out["primed"]
        self.assertTrue(primed["handler"], "primeListener gave no unregister and convert: the event is not primed")
        self.assertEqual(primed["subscribed"], 1)
        self.assertEqual(primed["delivered"], 1, "a change while suspended did not reach the primed listener")
        # After the woken page added its listener again, changes go to it, not to the primed stand-in.
        self.assertEqual(primed["afterConvert"], {"primed": 1, "woken": 1})
        self.assertEqual(primed["afterUnregister"], 0)
        self.assertIsNone(self.out["unknownEvent"])


@requires_node
class PersonalisePersistentEventTest(ProfilesPersistentEventTest):
    """#1378: nulavioPersonalise.onChanged, whose only background listener redraws the ink of the toolbar's profile
    icon, was a plain EventManager too: a light/dark change made while the Shell's event page was suspended left the
    icon in the other scheme's ink until something else woke the page. It is persistent now, as nulavioProfiles' is
    (the same checks, on its own parent.js); PersonaliseSubscribeTest runs it over the real module
    (tests/integration/test_profiles.py SuspendedShellInkTest checks it on the engine)."""

    PARENT = SHELL / "experiments" / "personalise" / "parent.js"
    API = "nulavioPersonalise"
    EXPORT = "NulavioPersonalise"


@requires_node
class PersonaliseSubscribeTest(unittest.TestCase):
    """#1378: NulavioPersonalise.subscribe called its listener once its pref observers were in place, to read again
    whatever changed before. With onChanged persistent, the engine subscribes again each time the Shell's event page is
    suspended (a primed listener), so that call would wake the page after every suspension. Subscribing calls nothing by
    itself now; every subscriber reads state() for what is in effect (background.js at its start, lib/appearance.js
    after adding its listener, the settings page's look source in the same turn). tests/lib/personalise_subscribe_driver.mjs
    runs the real module, then the real parent.js over it, against stand-ins for the engine."""

    @classmethod
    def setUpClass(cls):
        done = subprocess.run(
            [
                "node",
                str(ROOT / "tests" / "lib" / "personalise_subscribe_driver.mjs"),
                str(SHELL / "modules" / "NulavioPersonalise.sys.mjs"),
                str(SHELL / "experiments" / "personalise" / "parent.js"),
                str(SHELL / "shared" / "options.json"),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        cls.out = json.loads(done.stdout)

    def test_subscribing_calls_nothing_by_itself(self):
        self.assertEqual(self.out["cold"]["callsAfterSubscribe"], 0, self.out["cold"])
        self.assertEqual(self.out["warm"]["callsAfterSubscribe"], 0, self.out["warm"])

    def test_a_state_read_after_subscribing_comes_after_the_observers(self):
        # Nothing re-reads for a subscriber any more, so a change between its state() and the observers would be lost:
        # one read of the options file serves both, and the observers come first.
        self.assertEqual(self.out["cold"]["fetchesInFlight"], 1, self.out["cold"])
        self.assertTrue(self.out["cold"]["observedBeforeRead"], self.out["cold"])
        self.assertIn("nulavio.appearance.accent", self.out["cold"]["observed"])
        # A failed read is not kept: the next caller reads the file again.
        self.assertEqual(self.out["failedRead"], {"code": "options-missing", "fetches": 0})

    def test_a_change_is_still_announced_and_unsubscribing_leaves_nothing(self):
        self.assertEqual(self.out["prefChange"], 1)
        # The system's appearance: now, and again once the windows have restyled (#368).
        self.assertEqual(self.out["lookChange"], {"now": 1, "pending": 2, "after": 3})
        self.assertEqual(self.out["afterUnsubscribe"], {"prefObservers": 0, "lookObservers": 0, "timers": 0, "calls": 0})

    def test_a_suspended_pages_primed_listener_wakes_it_only_for_a_change(self):
        primed = self.out["primed"]
        # Each suspension primes the listener again: none of them wakes the page by itself.
        self.assertEqual(primed["runs"], [{"handler": True, "wakes": 0}, {"handler": True, "wakes": 0}])
        self.assertEqual((primed["prefObservers"], primed["lookObservers"]), (0, 0))
        # A light/dark change while it is suspended does.
        self.assertEqual(primed["lookWakes"], 1)


class VaultMethodsPageErrorsTest(unittest.TestCase):
    """#519: `not-found` is the Vault's code for a profile that is gone and for a method that is gone, and the shared
    message ("the list was refreshed") is true of neither on the methods page, which refreshes nothing."""

    def test_the_methods_page_never_shows_the_shared_words_for_a_change_that_failed(self):
        text = (SHELL / "vault" / "methods.js").read_text(encoding="utf-8")
        uses = [m.start() for m in re.finditer(r"errorText\(", text)]
        helpers = [text.index(f"function {name}(") for name in ("readText", "failureText")]
        helpers = [(start, text.index("\n}\n", start)) for start in helpers]
        outside = [i for i in uses if not any(start < i < end for start, end in helpers)]
        self.assertEqual(outside, [], "errorText is called through readText (a read) or failureText (a change)")
        self.assertIn('isGone(e) ? t("vaultGone") : errorText(e)', text)
        self.assertIn('t("methodsMethodGone")', text)

    def test_the_words_exist_in_both_languages_and_say_nothing_about_a_refreshed_list(self):
        for name in ("en", "pt_BR"):
            with self.subTest(locale=name):
                messages = locale(name)
                self.assertIn("methodsMethodGone", messages)
                self.assertIn("vaultGone", messages)
        self.assertNotIn("refresh", locale("en")["methodsMethodGone"]["message"].lower())


@requires_node
class VaultKeyringLeftTest(unittest.TestCase):
    """#968: removing the computer login goes through when the system keyring keeps its key; the helper's answer then
    carries `keyring_left` with the error code, as `nulavio vault remove-method` says it on standard error. The module
    passed only `done`, `recoveryCode` and `warning` to the page, which said a plain success: since then it passes
    `keyringLeft`, a known code or null (tests/lib/vault_change_driver.mjs runs the real module), and the methods page
    says the key was left, as a warning, with the entry to look for."""

    @classmethod
    def setUpClass(cls):
        done = subprocess.run(
            ["node", str(ROOT / "tests" / "lib" / "vault_change_driver.mjs"), str(SHELL / "modules" / "NulavioVault.sys.mjs")],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        cls.cases = json.loads(done.stdout)

    def test_the_module_passes_a_key_the_keyring_kept(self):
        for name, code in (("clear_failed", "keyring-clear-failed"), ("unavailable", "keyring-unavailable")):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["asked"], ["remove-method"], case)
                self.assertEqual(case["result"], {"done": True, "recoveryCode": None, "warning": None, "keyringLeft": code})

    def test_a_key_left_and_a_change_not_recorded_are_both_passed(self):
        self.assertEqual(
            self.cases["left_and_unrecorded"]["result"],
            {"done": True, "recoveryCode": None, "warning": "not-recorded", "keyringLeft": "keyring-clear-failed"},
        )

    def test_only_a_known_code_reaches_the_page(self):
        for name in ("removed", "unknown_code", "not_a_string", "empty", "added"):
            with self.subTest(name):
                self.assertEqual(self.cases[name]["result"]["keyringLeft"], None, self.cases[name])

    def test_the_methods_page_says_the_key_left_as_a_warning_with_the_entry_to_look_for(self):
        page = (SHELL / "vault" / "methods.js").read_text(encoding="utf-8")
        start = page.index("function methodRow(")
        handler = page[start : page.index("\n  return h(", start)]
        self.assertIn('const left = result.keyringLeft ? t("methodsKeyringLeft", [method.id]) : "";', handler)
        self.assertIn('await settleChange(`${t("methodRemoved", [name])} ${t("methodRemovedKeeps")}`, result, left);', handler)
        self.assertIn('async function settleChange(text, result, note = "")', page)
        self.assertIn("announceDone(text, result, readFailed, note);", page)
        start = page.index("function announceDone(")
        done = page[start : page.index("\n}\n", start)]
        # Said after the removal and before a change not recorded or a failed read, never instead of them; a warning,
        # never the "ok" of a plain success.
        self.assertIn("const said = [text, note, unrecorded];", done)
        self.assertIn('announce([...said, readText(readFailed)].filter(Boolean).join(" "), "error");', done)
        self.assertIn('} else if (note || unrecorded) {\n    announce(said.filter(Boolean).join(" "), "warn");', done)

    def test_the_words_name_the_entry_in_both_languages(self):
        # The item's label is the keyring's own, in English in both: the words around it are translated.
        providers = (ROOT / "launcher" / "nulavio_launcher" / "vault" / "providers.py").read_text(encoding="utf-8")
        self.assertIn('keyring.store("Nulavio profile key", attributes, kek)', providers)
        for name, entry_words in (("en", "with"), ("pt_BR", "com")):
            with self.subTest(locale=name):
                entry = locale(name)["methodsKeyringLeft"]
                self.assertEqual(entry["placeholders"], {"envelope": {"content": "$1"}})
                self.assertIn(f"“Nulavio profile key” {entry_words} nulavio-envelope $ENVELOPE$", entry["message"])
        self.assertIn("system keyring", locale("en")["methodsKeyringLeft"]["message"])
        self.assertIn("chaveiro do sistema", locale("pt_BR")["methodsKeyringLeft"]["message"])


def vault_helper_refusals() -> dict:
    """What tests/lib/vault_helper_refusal_driver.mjs prints: each case's answer through the Shell's way to the helper."""
    from nulavio_launcher.vault import storage

    done = subprocess.run(
        [
            "node",
            str(ROOT / "tests" / "lib" / "vault_helper_refusal_driver.mjs"),
            str(SHELL / "modules" / "NulavioTools.sys.mjs"),
            str(SHELL / "modules" / "NulavioVault.sys.mjs"),
            storage.MOUNTED_INSIDE,  # as the helper writes it, so that the Shell's copy cannot drift from it
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(done.stdout)


@requires_node
class VaultMountedInsideStagingTest(unittest.TestCase):
    """#1493: the helper refuses a folder at P.plaintext-migrating with a file system mounted at a folder inside it as
    "storage-failed" (#991), and the chooser and the Shell's pages said what they say for any "storage-failed", which
    names neither that folder nor what to do. The helper now says the entry and what it is beside the code, as the
    listing's JSON does, and the Shell's way to it (NulavioVault's helper, through the real NulavioTools callTool:
    tests/lib/vault_helper_refusal_driver.mjs) says it as "staging-mounted-inside", which the chooser, the profile
    panel, Settings, routing and the Vault's pages treat as the other refusals at the staging path. Any other
    "storage-failed" stays as it is. The hold before an engine starts (holdForStart) too since #1532."""

    @classmethod
    def setUpClass(cls):
        cls.cases = vault_helper_refusals()

    def test_the_helpers_storage_failed_for_a_mount_inside_the_staged_folder_has_a_code_of_its_own(self):
        for name, op in (
            ("mounted_inside", "status"),
            ("mounted_inside_unlock", "unlock"),
            ("mounted_inside_no_entry", "status"),
        ):
            with self.subTest(name):
                self.assertEqual(self.cases[name], {"error": "staging-mounted-inside", "name": "VaultError", "asked": [op]})

    def test_any_other_answer_stays_as_it_is(self):
        for name, code in (
            ("storage_failed", "storage-failed"),
            ("other_what", "storage-failed"),
            ("what_not_text", "storage-failed"),
            ("what_of_another_code", "staging-refused"),
            ("staging_refused", "staging-refused"),
            ("hold_storage_failed", "storage-failed"),
            ("hold_other_what", "storage-failed"),
            ("hold_busy", "hold-busy"),
            ("hold_locked", "locked"),
        ):
            with self.subTest(name):
                self.assertEqual(self.cases[name]["error"], code, self.cases[name])
        self.assertEqual(self.cases["answered"]["answer"], {"encrypted": True, "locked": True, "methods": []})
        self.assertEqual(self.cases["hold_held"], {"answer": "held", "asked": ["hold-for-engine"]})
        # #1570: an unlock whose clean-up left the volume open, said with a code of its own, passed on as it is.
        said = {"error": "rollback-left-open", "name": "VaultError", "asked": ["unlock"]}
        self.assertEqual(self.cases["left_open_unlock"], said)

    def test_the_hold_before_an_engine_starts_says_it_with_the_same_code(self):
        """#1532: the hold before an engine starts on a profile read as unlocked (holdForStart, the helper's
        `hold-for-engine`, #1108) meets the same refusal when it settles the profile, and the helper answers it with the
        entry and what it is beside "storage-failed" now. The real holdForStart, through the real helper and callTool,
        throws "staging-mounted-inside" for it, which the chooser's hold(), the profile menus and routing read as the
        refusals at the staging path."""
        said = {"error": "staging-mounted-inside", "name": "VaultError", "asked": ["hold-for-engine"]}
        self.assertEqual(self.cases["hold_mounted_inside"], said)

    def test_its_words_name_the_staged_folder_and_say_to_move_nothing_in_both_languages(self):
        """The words follow `nulavio run`'s (vault.cli MOUNTED_INSIDE_WORDS) and the policy for an interrupted
        protection (docs/architecture/vault-and-unlock.md, "What needs help"): nothing was deleted, the folder named,
        move nothing, the mount included, and the docs; never a step to unmount it, move it away or try again, which
        would let the "finished" branch delete files the mount had hidden (#991 second check, F1), nor "nothing was
        changed" (the P.vault check may have made it 0700)."""
        guide = "https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection"
        pages = {name: locale(name)["err_staging_mounted_inside"]["message"] for name in ("en", "pt_BR")}
        chooser = {}
        for name in ("en-US", "pt-BR"):
            lines = (SHELL / "l10n" / name / "nulavio" / "chooser.ftl").read_text(encoding="utf-8").splitlines()
            chooser[name] = next(line for line in lines if line.startswith("nulavio-chooser-staging-mounted-inside ="))
            self.assertTrue(any(line.startswith("nulavio-chooser-staging-mounted-inside-headline =") for line in lines))
        english = (pages["en"], chooser["en-US"])
        portuguese = (pages["pt_BR"], chooser["pt-BR"])
        for text in english:
            self.assertIn("Nothing was deleted.", text)
            self.assertIn("a file system mounted at a folder inside it", text)
            self.assertIn("Move nothing, the mount included, and see “An interrupted protection”", text)
            for step in ("unmount", "try again", "move it away", "If no protection", "Nothing was changed"):
                self.assertNotIn(step, text)
        for text in portuguese:
            self.assertIn("Nada foi apagado.", text)
            self.assertIn("um sistema de arquivos montado em uma pasta dentro", text)
            self.assertIn("Não mova nada, nem mesmo o sistema de arquivos montado, e veja “An interrupted protection”", text)
            for step in ("desmonte", "tente de novo", "mova-o", "Se nenhuma proteção", "Nada foi alterado"):
                self.assertNotIn(step, text)
        for text in (*english, *portuguese):
            self.assertIn(f"({guide})", text)
        # The pages get the code alone: they name the folder by its name; the chooser names it as it is.
        self.assertIn(".plaintext-migrating", pages["en"])
        self.assertIn(".plaintext-migrating", pages["pt_BR"])
        for name in ("en-US", "pt-BR"):
            self.assertIn("{ $entry }", chooser[name])


class VaultLeftOpenTest(unittest.TestCase):
    """#1570: after a failed generation check, an unlock's clean-up that refuses to unmount (#991) leaves the volume
    mounted and decrypted, and the unlock failed with the check's own code, whose words said that nothing was opened.
    The helper answers such a failure as `<code>-left-open` now (vault.cli.answer_code: the check's code when it has
    words of its own, else "storage-failed"), which the Shell's pages word through their err_* messages and the chooser
    with a notice of its own: the profile was left unlocked, and what to do. The usual case keeps its code and words."""

    LEFT_OPEN = ("rollback", "record-missing", "wrong-container", "storage-failed")
    AGAIN: ClassVar[dict] = {
        "en": "Nulavio could not lock the profile again after the check, ",
        "pt_BR": "O Nulavio não conseguiu bloquear o perfil de novo depois da verificação, ",
    }
    AFTER: ClassVar[dict] = {"en": " after the check", "pt_BR": " depois da verificação"}
    WORDS: ClassVar[dict] = {
        "en": ("so it was left unlocked.", "Lock the profile, or check what is mounted at its folder.", "Nothing was opened"),
        "pt_BR": (
            "então ele ficou desbloqueado.",
            "Bloqueie o perfil ou verifique o que está montado na pasta dele.",
            "Nada foi aberto",
        ),
    }

    def test_the_helper_answers_a_code_of_its_own_for_each_check_left_open(self):
        from nulavio_launcher.vault import cli as vault_cli
        from nulavio_launcher.vault import storage

        self.assertEqual(tuple(vault_cli.LEFT_OPEN), self.LEFT_OPEN)
        for code in (*self.LEFT_OPEN, "changed"):
            with self.subTest(code):
                error = storage.StorageError(code, "the check")
                self.assertEqual(vault_cli.answer_code(error), code)  # the usual case: the code as it is
                error.left_open = True
                said = f"{code}-left-open" if code in self.LEFT_OPEN else "storage-failed-left-open"
                self.assertEqual(vault_cli.answer_code(error), said)

    def test_each_has_words_in_both_languages_that_say_it_was_left_open_and_what_to_do(self):
        for name, (left, step, opened) in self.WORDS.items():
            messages = locale(name)
            for code in self.LEFT_OPEN:
                with self.subTest(locale=name, code=code):
                    text = messages[f"err_{code.replace('-', '_')}_left_open"]["message"]
                    usual = messages[f"err_{code.replace('-', '_')}"]["message"]
                    self.assertIn(left, text)
                    self.assertIn(step, text)
                    self.assertNotIn(opened, text)
                    # what it could not do, and after the check only where one ran (#1571 review: storage-failed)
                    again = self.AGAIN[name]
                    self.assertIn((again.replace(self.AFTER[name], "") if code == "storage-failed" else again) + left, text)
                    if code != "storage-failed":  # the check's reason first, as its usual words say it
                        self.assertTrue(text.startswith(usual.split(". ")[0] + ". "), text)
                        self.assertIn(opened, usual)  # the usual case keeps its words
            restore = messages["err_record_missing_left_open"]["message"]
            self.assertIn("(a pasta .vault: cipher/ junto com vault.json)" if name == "pt_BR" else "(its .vault folder:", restore)
            self.assertLess(restore.index(step), restore.index("cipher/"))  # restored once it is closed

    def test_the_chooser_says_it_for_any_of_them(self):
        chooser = (SHELL / "chooser" / "chooser.mjs").read_text(encoding="utf-8")
        ids = chooser[chooser.index("const IDS = [") :]
        self.assertIn('"left-open"', ids[: ids.index("];")])
        branch = chooser[chooser.index('} else if (code.endsWith("-left-open")) {') :]
        self.assertIn('say(t("left-open"), "error");', branch[: branch.index("} else if", 1)])
        for name, ftl_name in (("en", "en-US"), ("pt_BR", "pt-BR")):
            left, step, opened = self.WORDS[name]
            lines = (SHELL / "l10n" / ftl_name / "nulavio" / "chooser.ftl").read_text(encoding="utf-8").splitlines()
            line = next(line for line in lines if line.startswith("nulavio-chooser-left-open ="))
            with self.subTest(locale=name):
                self.assertIn(left, line)
                self.assertIn(step, line)
                self.assertNotIn(opened, line)
                # one notice for every code, and after storage-failed no check may have run (#1571 review)
                self.assertNotIn("check" if name == "en" else "verifica", line.split(step)[0])


@requires_node
class VaultFolderMountedForgetTest(unittest.TestCase):
    """#991: the helper's `forget`, which Settings asks before it deletes a protected profile (NulavioProfiles.remove),
    refuses a file system mounted at or in P.vault before it deletes anything. It answered "busy", which Settings said
    as err_busy, "Try again in a moment": that fails until the person unmounts it, and named neither the folder nor the
    step. It has a code of its own now, "vault-folder-mounted", which the Shell's way to the helper passes on as it is
    (the real helper() and callTool, tests/lib/vault_helper_refusal_driver.mjs), with words in both languages that say
    nothing was deleted, name the .vault folder and say to unmount it and delete the profile again. One mounted after
    forget's look is still "busy" (what is left kept), and the helper's next `forget` meets it at the look and names
    it; Settings asks `forget` only while P.vault/vault.json is there, which that first try may have deleted."""

    @classmethod
    def setUpClass(cls):
        cls.cases = vault_helper_refusals()

    def test_the_shell_passes_the_code_on_and_any_other_busy_stays_busy(self):
        said = {"error": "vault-folder-mounted", "name": "VaultError", "asked": ["forget"]}
        self.assertEqual(self.cases["forget_vault_folder_mounted"], said)
        self.assertEqual(self.cases["forget_busy"], {"error": "busy", "name": "VaultError", "asked": ["forget"]})
        self.assertEqual(self.cases["forget_done"], {"answer": {"forgotten": True}, "asked": ["forget"]})

    def test_settings_says_it_by_its_code(self):
        module = module_text("NulavioProfiles.sys.mjs")
        start = module.index("  async remove(id, { lastUnprotected = false } = {}) {")
        remove = module[start : module.index("\n  }\n", start)]
        # Not caught there: the helper's code reaches the pane, which says err_<code>.
        self.assertIn('      await lazy.vaultHelper({ op: "forget", path: profile.path });\n', remove)
        panes = (SHELL / "settings" / "native" / "panes.mjs").read_text(encoding="utf-8")
        self.assertIn("shell.NulavioProfiles.remove(profile.id, { lastUnprotected: last })", panes)
        self.assertIn('outcome = { busy: false, error: msg(`err_${code}`) || msg("err_unexpected") };', panes)
        launcher = (ROOT / "launcher" / "nulavio_launcher" / "vault" / "cli.py").read_text(encoding="utf-8")
        self.assertIn('"vault-folder-mounted", "a file system is mounted in the profile\'s vault folder', launcher)

    def test_its_words_name_the_vault_folder_and_say_to_unmount_it_in_both_languages(self):
        words_of = {
            "en": (
                ("Nothing was deleted.", ".vault", "the profile was not deleted", "unmount that file system",
                 "delete the profile again"),
                ("try again in a moment", "nothing was changed"),
            ),
            "pt_BR": (
                ("Nada foi apagado.", ".vault", "o perfil não foi apagado", "desmonte esse sistema de arquivos",
                 "apague o perfil de novo"),
                ("tente de novo em instantes", "nada foi alterado"),
            ),
        }  # fmt: skip
        for name, (said, never) in words_of.items():
            with self.subTest(locale=name):
                text = locale(name)["err_vault_folder_mounted"]["message"]
                for part in said:
                    self.assertIn(part, text)
                for part in never:
                    self.assertNotIn(part, text.lower())
                self.assertNotEqual(text, locale(name)["err_busy"]["message"])


class AssistantForgetKeyringWordsTest(unittest.TestCase):
    """#1375: removing the assistant in Settings stops when the system keyring cannot confirm its key is gone (#1324,
    a refusal kept on purpose). The pane used to say only "Something went wrong. Nothing was changed.": the removal's
    keyring codes are its own now (NulavioAI.assistantForget, test_assistant.ShellForgetKeyringTest), with words that
    say the assistant was not removed, why, and what the person can do, in both languages."""

    def test_the_removals_keyring_codes_have_words_in_both_languages(self):
        words_of = {
            "en": {
                "all": ("The assistant was not removed", "system keyring", "try again"),
                "err_forget_keyring_clear_failed": ("Unlock or start the system keyring",),
                "err_forget_keyring_unavailable": ("not available", "unlock prompt"),
                "never": "nothing was changed",
            },
            "pt_BR": {
                "all": ("O assistente não foi removido", "chaveiro do sistema", "tente de novo"),
                "err_forget_keyring_clear_failed": ("Desbloqueie ou inicie o chaveiro do sistema",),
                "err_forget_keyring_unavailable": ("não está disponível", "pedido de desbloqueio"),
                "never": "nada foi alterado",
            },
        }
        for name, words in words_of.items():
            messages = locale(name)
            for key in ("err_forget_keyring_clear_failed", "err_forget_keyring_unavailable"):
                with self.subTest(locale=name, key=key):
                    text = messages[key]["message"]
                    for part in (*words["all"], *words[key]):
                        self.assertIn(part, text)
                    # A clear can remove the key and then fail on the look-up after it: the settings are as they were,
                    # but "nothing was changed" may not be true of the keyring.
                    self.assertNotIn(words["never"], text.lower())

    def test_the_pane_words_a_failed_removal_by_its_code(self):
        module = module_text("NulavioAI.sys.mjs")
        start = module.index("  async assistantForget() {")
        forget = module[start : module.index("\n  }\n", start)]
        self.assertIn('fail("forget-keyring-clear-failed")', forget)
        self.assertIn('fail("forget-keyring-unavailable")', forget)
        panes = (SHELL / "settings" / "native" / "panes.mjs").read_text(encoding="utf-8")
        self.assertIn('aiBench.act(() => shell.NulavioAI.assistantForget(), msg("doneRemoved"))', panes)
        self.assertIn('outcome = { busy: false, error: msg(`err_${code}`) || msg("err_unexpected") };', panes)


class DnsExclusionsTest(unittest.TestCase):
    """#626: under "Encrypted DNS only" the engine still asks the computer's resolver for the names excluded from
    encrypted lookups (TRRService::IsExcludedFromTRR, even in MODE_TRRONLY): localhost and .local by default, the
    names the person or a policy excluded, names in the hosts file, and the resolver's own name. The option said
    "never"; it now names the exceptions, Settings lists the excluded names, and R40 records them all."""

    PANES = SHELL / "settings" / "native" / "panes.mjs"
    PRIVACY = SHELL / "modules" / "NulavioPrivacy.sys.mjs"
    EXCLUSION_PREFS = ("network.trr.excluded-domains", "network.trr.builtin-excluded-domains")

    def test_the_encrypted_only_note_names_the_exceptions_in_both_languages(self):
        words = {
            "en": ("never", "localhost", ".local", "administrator"),
            "pt_BR": ("nunca", "localhost", ".local", "administrador"),
        }
        for name, (never, *named) in words.items():
            with self.subTest(locale=name):
                note = locale(name)["dnsStrictNote"]["message"]
                self.assertNotIn(never, note.lower(), "the computer's resolver still answers some names")
                for word in named:
                    self.assertIn(word, note)
                # What fails closed is still said: sites do not load while the resolver cannot be reached.
                self.assertIn("login" if name == "pt_BR" else "sign-in", note)

    def test_the_excluded_names_line_exists_in_both_languages_with_its_placeholders(self):
        for name in ("en", "pt_BR"):
            with self.subTest(locale=name):
                messages = locale(name)
                self.assertEqual(set(messages["dnsExcluded"]["placeholders"]), {"names"})
                self.assertEqual(set(messages["dnsExcludedMore"]["placeholders"]), {"names", "count"})
                for key in ("dnsExcluded", "dnsExcludedMore"):
                    self.assertIn("$NAMES$", messages[key]["message"])
                self.assertIn("$COUNT$", messages["dnsExcludedMore"]["message"])

    def test_the_module_reads_both_exclusion_lists_and_returns_them(self):
        text = self.PRIVACY.read_text(encoding="utf-8")
        listed = re.search(r"const DNS_EXCLUSION_PREFS = Object\.freeze\(\[([^\]]*)\]\)", text)
        self.assertIsNotNone(listed)
        self.assertEqual(tuple(re.findall(r'"([^"]+)"', listed.group(1))), self.EXCLUSION_PREFS)
        self.assertIn('new Set(["localhost", "local"])', text)  # the two the option's note names
        self.assertRegex(text, r"return \{[^}]*\bexcluded,")

    def test_the_settings_pane_shows_the_names_and_follows_the_mode_in_effect(self):
        text = self.PANES.read_text(encoding="utf-8")
        self.assertIn('msg("dnsExcluded", shown)', text)
        self.assertIn('msg("dnsExcludedMore", shown,', text)
        self.assertIn('description: [dnsSays(), dnsExcludedSays()].filter(Boolean).join(" ")', text)
        observed = re.search(r"for \(const pref of \[([^\]]*)\]\) \{\s*Services\.prefs\.addObserver\(pref, dns\.refresh\)", text)
        self.assertIsNotNone(observed)
        for pref in ("network.trr.mode", "network.trr.uri", *self.EXCLUSION_PREFS):
            self.assertIn(f'"{pref}"', observed.group(1))
        # The engine's own DNS setting re-reads on these two; a mode the roll-out changes changes no pref here.
        topics = re.search(r'for \(const topic of \[([^\]]*)\]\) \{\s*Services\.obs\.addObserver\(dns\.refresh, topic\);'
                           r'\s*stops\.push\(\(\) => Services\.obs\.removeObserver\(dns\.refresh, topic\)\);', text)  # fmt: skip
        self.assertIsNotNone(topics)
        self.assertEqual(re.findall(r'"([^"]+)"', topics.group(1)), ["network:trr-mode-changed", "network:trr-confirmation"])

    def test_r40_lists_every_exception(self):
        row = next(line for line in (ROOT / "docs" / "security" / "residual-risks.md").read_text(encoding="utf-8").splitlines()
                   if line.startswith("| R40 |"))  # fmt: skip
        for named in (
            *self.EXCLUSION_PREFS,
            "`.local`",
            "hosts file",
            "resolver's own host name",
            "network.trr.bootstrapAddr",
            "#626",
        ):
            self.assertIn(named, row)


# Runs NulavioPrivacy.dns() against stand-ins for the engine's prefs and DNS service, for each pair of
# (network.trr.excluded-domains, network.trr.builtin-excluded-domains), and prints its `excluded` for each.
DNS_EXCLUSIONS = """
const { pathToFileURL } = await import("node:url");
const prefs = new Map();
globalThis.ChromeUtils = { defineESModuleGetters: () => {}, generateQI: () => () => {} };
const DNS = { MODE_TRROFF: 5, MODE_TRRFIRST: 2, MODE_TRRONLY: 3 };
globalThis.Ci = new Proxy({}, { get: (_, name) => (name === "nsIDNSService" ? DNS : {}) });
const read = (name, fallback) => (prefs.has(name) ? prefs.get(name) : fallback);
globalThis.Services = {
  prefs: { getIntPref: read, getBoolPref: read, getStringPref: read, prefIsLocked: () => false },
  dns: { currentTrrMode: DNS.MODE_TRRONLY, currentTrrURI: "https://dns.quad9.net/dns-query" },
};
prefs.set("network.trr.mode", DNS.MODE_TRRONLY);
const { NulavioPrivacy } = await import(pathToFileURL(process.argv[1]).href);
console.log(JSON.stringify(JSON.parse(process.argv[2]).map(([user, builtin]) => {
  prefs.set("network.trr.excluded-domains", user);
  prefs.set("network.trr.builtin-excluded-domains", builtin);
  return NulavioPrivacy.dns().excluded;
})));
"""


DNS_TEN = tuple(f"n{i}.nulavio-dns.example" for i in range(10))
DNS_CASES = {
    "spaces": (" ".join(DNS_TEN), ""),
    "mixed": ("a.example b.example\tc.example,d.example , e.example\r\nf.example,,g.example, ", ""),
    "named": ("localhost local", "localhost,local"),
    "both": ("a.example,shared.example", "shared.example b.example"),
    "case": ("INTRANET.example,Ok.example,ok.example,ok.example", ""),
    "ascii": ("b\u00fccher.example\u00a0,xn--bcher-kva.example,\fform.example", ""),
    "empty": ("", ""),
}


@requires_node
class DnsExclusionTokensTest(unittest.TestCase):
    """#626 (CodeRabbit on #849): Settings lists the excluded names the engine reads and can match. TRRService::ReadPrefs
    splits each list on commas and on runs of space, tab, CR and LF (nsCCharSeparatedTokenizerTemplate with
    NS_IsAsciiWhitespace and SeparatorOptional) and keeps each name as written; it looks names up in their lowercase
    ASCII form (nsDNSService::PreprocessHostname), so a name with a capital or a non-ASCII letter is never matched."""

    @classmethod
    def setUpClass(cls):
        module = str(DnsExclusionsTest.PRIVACY)
        done = subprocess.run(["node", "--input-type=module", "-e", DNS_EXCLUSIONS, module, json.dumps(list(DNS_CASES.values()))],
                              capture_output=True, text=True, timeout=60, check=True)  # fmt: skip
        cls.out = dict(zip(DNS_CASES, json.loads(done.stdout), strict=True))

    def test_space_separated_names_are_one_each_so_the_eight_shown_limit_applies(self):
        self.assertEqual(self.out["spaces"], list(DNS_TEN))  # ten names: Settings shows eight "and 2 more"

    def test_commas_and_runs_of_whitespace_both_end_a_name(self):
        self.assertEqual(self.out["mixed"], [f"{c}.example" for c in "abcdefg"])

    def test_the_two_names_the_note_names_and_duplicates_are_left_out(self):
        self.assertEqual(self.out["named"], [])
        self.assertEqual(self.out["both"], ["a.example", "shared.example", "b.example"])

    def test_a_name_the_engine_never_matches_is_not_listed(self):
        self.assertEqual(self.out["case"], ["ok.example"])  # as written, not lowercased into one the engine matches
        # Only space, tab, CR and LF are whitespace to the engine: a no-break space or a form feed stays in the name.
        self.assertEqual(self.out["ascii"], ["xn--bcher-kva.example"])
        self.assertEqual(self.out["empty"], [])


class FailureAnnouncementsTest(unittest.TestCase):
    """#546: a temporary window that cannot be launched after its profile was made, and a link that cannot be written to
    the clipboard, are announced as what they are, by the module itself so every entry point says the same."""

    def test_a_launch_that_fails_after_the_profile_was_made_says_so_without_nothing_was_changed(self):
        body = module_text("NulavioProfiles.sys.mjs")
        body = body[body.index("async openTemporary()") :]
        body = body[: body.index("\n  }\n")]
        self.assertLess(body.index('{ op: "create" }'), body.index("runw("))
        launch = body[body.index("try {") : body.index("return {")]
        self.assertIn("runw(", launch)
        self.assertIn('fail("temporary-not-opened")', launch.split("catch", 1)[1])
        for name in ("en", "pt_BR"):
            self.assertIn("err_temporary_not_opened", locale(name))
        self.assertNotIn("nothing was changed", locale("en")["err_temporary_not_opened"]["message"].lower())
        self.assertNotIn("nada foi alterado", locale("pt_BR")["err_temporary_not_opened"]["message"].lower())

    def test_a_link_that_cannot_be_copied_is_announced_by_the_function_every_caller_uses(self):
        body = module_text("NulavioLayout.sys.mjs")
        body = body[body.index("async copyLinkToHighlight(") :]
        body = body[: body.index("\n  },\n")]
        copy = body[body.index("try {\n      lazy.ClipboardHelper.copyString") :]
        self.assertLess(copy.index('announce("linkHighlightNotCopied")'), copy.index('announce("linkHighlightCopied")'))
        self.assertIn("return false;", copy.split("catch", 1)[1].split('announce("linkHighlightCopied")')[0])
        for name in ("en", "pt_BR"):
            self.assertIn("linkHighlightNotCopied", locale(name))
        self.assertEqual(locale("pt_BR")["linkHighlightNotCopied"]["message"], "O link não pôde ser copiado.")


class VaultOtherPagesErrorsTest(unittest.TestCase):
    """#547: the same as #519 for the phone, unlock and create pages. `not-found` is a profile that is gone or one of
    its ways to unlock that is gone, and "the list was refreshed" is true of neither on a page that lists nothing."""

    def helpers_of(self, text, names):
        spans = []
        for name in names:
            start = re.search(rf"(?:async )?function {name}\(", text).start()
            spans.append((start, text.index("\n}\n", start)))
        return spans

    def assert_errortext_only_in(self, page, names):
        text = (SHELL / "vault" / page).read_text(encoding="utf-8")
        spans = self.helpers_of(text, names)
        outside = [m.start() for m in re.finditer(r"errorText\(", text) if not any(a < m.start() < b for a, b in spans)]
        self.assertEqual(outside, [], f"{page}: errorText is reached only through {names}")
        return text

    def test_no_page_shows_the_shared_words_for_a_failure_after_it_loaded(self):
        phone = self.assert_errortext_only_in("phone.js", ["readText", "failure"])
        self.assertIn('t("phoneMethodGone")', phone)
        self.assertIn('t("vaultGone")', phone)
        # refusedAfterUnlock: showFailure's words for a window refused after an unlock (#1389), and its "Check again".
        unlock = self.assert_errortext_only_in("unlock.js", ["showFailure", "refusedAfterUnlock", "unreadable"])
        self.assertIn('t("vaultMethodGone")', unlock)
        create = self.assert_errortext_only_in("create.js", ["failureText"])
        self.assertIn('t("vaultCreateGone")', create)

    def test_both_refusals_of_a_staged_folder_have_words_and_the_recovery_guide(self):
        """#1206 review, round 3: a staged folder whose records match this profile's protection is refused with a code
        of its own ("staging-unproven"), whose words say to keep both folders. The pages word it in both languages, the
        unlock page offers the recovery guide for it as for "staging-refused", and a new key refused with it is said
        as refused before anything was made."""
        # #1192: and a third, a folder there beside a profile folder that is a file, a link or another user's
        # ("profile-folder-refused"), whose words name that folder: its own words, the guide, and a new key refused
        # with it is refused before anything was made, as for the other two.
        # #1493: and a fourth, a folder there with a file system mounted inside it ("staging-mounted-inside", the
        # helper's "storage-failed" told apart by what it says beside it), whose words say to move nothing, the mount
        # included: its own words, the guide, and a new key refused with it is refused before anything was made.
        codes = ("staging-refused", "staging-unproven", "profile-folder-refused", "staging-mounted-inside")
        for name in ("en", "pt_BR"):
            with self.subTest(locale=name):
                messages = locale(name)
                for code in codes:
                    self.assertIn(f"err_{code.replace('-', '_')}", messages)
        unlock = (SHELL / "vault" / "unlock.js").read_text(encoding="utf-8")
        guided = '["staging-refused", "staging-unproven", "profile-folder-refused", "staging-mounted-inside"]'
        self.assertIn(f"guide.hidden = !{guided}.includes(error?.message ?? error);", unlock)
        methods = (SHELL / "vault" / "methods.js").read_text(encoding="utf-8")
        start = methods.index("const REFUSED_BEFORE")
        refused = methods[start : methods.index("]);", start)]
        for code in codes:
            self.assertIn(f'"{code}"', refused)
        # The chooser's notice for it, and its headline among the words the chooser loads.
        chooser = (SHELL / "chooser" / "chooser.mjs").read_text(encoding="utf-8")
        ids = chooser[chooser.index("const IDS = [") :]
        self.assertIn('"profile-folder-refused-headline"', ids[: ids.index("];")])
        self.assertIn('"staging-mounted-inside-headline"', ids[: ids.index("];")])
        # #1132: one set of the four (three before #1493), which each of the chooser's helper handlers shows the notice for
        # (tests/unit/test_profiles_launch.py runs them).
        self.assertIn(f"const STAGING = new Set({guided});", chooser)
        self.assertIn("STAGING.has(e?.code)", chooser)

    def test_the_unlock_page_says_why_its_open_button_was_refused(self):
        """#1043 review, round 3: the "Open" button of a profile that is not locked only followed a success, so a
        refusal (switchTo's "migrating", for a protection it cannot settle) left the page with no word of it."""
        unlock = (SHELL / "vault" / "unlock.js").read_text(encoding="utf-8")
        start = unlock.index("const open = () =>")
        handler = unlock[start : unlock.index(";\n", start)]
        self.assertIn("browser.nulavioProfiles.switchTo(profileId, profilePath)", handler)  # bound to it (#1169)
        self.assertIn('async function showFailure(e, state = "error")', unlock)
        self.assertIn('setState(state, errorText(e), "error", e)', unlock)
        refused = r"e => showFailure\(e\)"
        self.assertRegex(handler, r"\.then\(\s*closeSoon,\s*" + refused + r"\s*\)")

    def test_a_locked_refusal_of_its_open_button_shows_the_unlock_methods(self):
        """#1062: the profile locked after the page showed it as not locked, and "Open" was refused with "locked". The
        page kept the "not locked" headline and only its Open button, so the person had to reload it to reach the
        unlock methods. It reads itself again now, as on load: the locked state, its headline and its methods; the
        refusal is said unless it was that button's and the profile now reads as locked."""
        unlock = (SHELL / "vault" / "unlock.js").read_text(encoding="utf-8")
        self.assertIn('const isLocked = e => String(e?.message ?? e) === "locked";', unlock)
        failure = unlock[unlock.index('async function showFailure(e, state = "error")') :]
        failure = failure[: failure.index("\n}\n")]
        start = failure.index("if (isLocked(e)) {")
        branch = failure[start : failure.index("\n  }\n", start)]
        self.assertLess(start, failure.index("if (!isGone(e) && !isRefused(e))"), failure)
        self.assertIn("await render()", branch)
        # Quiet only for the Open button's refusal: an unlock whose open was refused as locked (attempt(), the phone,
        # which end here too) is said.
        self.assertLess(branch.index("const opening = !profile.encrypted || !profile.locked;"), branch.index("await render()"))
        self.assertIn("} else if (!opening || !profile.encrypted || !profile.locked) {", branch)
        # The locked state sets its own headline: after the "not locked" one, a reading again must not keep it.
        body = unlock[unlock.index("async function render()") :]
        locked = body[body.index("if (!profile.encrypted || !profile.locked) {") :]
        locked = locked[locked.index("\n  }\n") :]
        self.assertIn('byId("headline").textContent = t("vaultLockedHeadline");', locked[: locked.index('byId("explain")')])

    def test_the_words_exist_in_both_languages_and_say_nothing_about_a_refreshed_list(self):
        for name in ("en", "pt_BR"):
            with self.subTest(locale=name):
                messages = locale(name)
                for key in ("phoneMethodGone", "vaultMethodGone", "vaultCreateGone", "vaultGone"):
                    self.assertIn(key, messages)
        for key in ("phoneMethodGone", "vaultMethodGone", "vaultCreateGone"):
            self.assertNotIn("refresh", locale("en")[key]["message"].lower())
            self.assertNotIn("atualizada", locale("pt_BR")[key]["message"].lower())


class SearchProvidersTest(unittest.TestCase):
    """docs/adr/0002-nulavio-search.md: who search goes to, and when."""

    def setUp(self):
        self.text = module_text("NulavioSearch.sys.mjs")
        block = self.text[self.text.index("export const PROVIDERS") : self.text.index("export const ACCOUNTS")]
        self.providers = {
            key: dict(re.findall(r'(\w+): ("[^"]*"|null|true|false)', body))
            for key, body in re.findall(r"(\w+): Object\.freeze\(\{(.*?)\}\)", block, re.S)
        }

    def test_curated_providers(self):
        # The first-run three, then the ones offered on request (#151 added Ecosia, Qwant and Startpage, checked
        # 2026-11-16 in docs/research/search-providers.md).
        self.assertEqual(set(self.providers), {"duckduckgo", "brave", "mojeek", "kagi", "ecosia", "qwant", "startpage"})
        self.assertEqual({key for key, p in self.providers.items() if p["firstRun"] == "true"}, {"duckduckgo", "brave", "mojeek"})
        for key, p in self.providers.items():
            with self.subTest(provider=key):
                self.assertRegex(p["search"], r'^"https://[a-z0-9.-]+/[^"]*\{searchTerms\}')
                if p["suggest"] != "null":
                    self.assertRegex(p["suggest"], r'^"https://[a-z0-9.-]+/[^"]*\{searchTerms\}')
                self.assertRegex(p["alias"], r'^"@[a-z]+"$')

    def test_paid_service_and_searxng_are_never_added_by_themselves(self):
        self.assertEqual(self.providers["kagi"]["firstRun"], "false")
        self.assertNotIn("searxng", self.providers)
        # example.org/example.com are reserved names (RFC 2606), used in comments only.
        instance = re.search(r"https://(?![a-z0-9.-]*example\.)[a-z0-9.-]*searx[a-z0-9.-]*\.[a-z]+/", self.text)
        self.assertIsNone(instance, "a SearXNG instance is hard-coded")

    def test_no_nulavio_endpoint(self):
        self.assertIsNone(re.search(r"nulavio\.net|nulavio\.(com|org|io)", self.text), "a Nulavio endpoint")

    def test_a_new_profiles_search_choice_is_applied_at_its_first_start_only(self):
        """#151 (and #453's decision): the choice file is read only at a profile's first start; later it is removed
        unread, so a file left in a profile that has run cannot change its search."""
        start = self.text[self.text.index("  startup() {") : self.text.index("  /** A choice file in a profile")]
        self.assertIn("const firstStart = Services.prefs.getIntPref(PREF_MIGRATION, 0) < MIGRATION_VERSION;", start)
        self.assertLess(start.index("const firstStart"), start.index("await this.migrate()"), "read before the migration")
        self.assertRegex(
            start, r"if \(firstStart\) \{\s*await this\.applyPending\(\);\s*\} else \{\s*await this\.#dropPending\(\);"
        )
        for name in ("carryable", "carrySearch", "nulavio-search-carry"):
            self.assertNotIn(name, self.text, "taking a search to other profiles was left out (#453)")

    def test_a_sign_in_is_read_from_a_cookies_name_never_its_value(self):
        """#151: providers with accounts name their session cookie; the module reads only whether it is there."""
        block = self.text[self.text.index("export const ACCOUNTS") : self.text.index("export class SearchSettingsError")]
        accounts = dict(re.findall(r"(\w+): Object\.freeze\(\{(.*?)\}\)", block, re.S))
        self.assertEqual(set(accounts), {"kagi"})
        self.assertIn('cookie: "kagi_session"', accounts["kagi"])
        self.assertIn('signIn: "https://kagi.com/signin"', accounts["kagi"])
        body = self.text[self.text.index("  accounts() {") : self.text.index("  async choose(")]
        self.assertIn("cookie.name === account.cookie", body)
        self.assertNotIn(".value", body, "a cookie's value is read")

    def test_baseline_turns_remote_suggestions_and_trending_off(self):
        baseline = (ROOT / "browser" / "config" / "prefs" / "baseline.js").read_text(encoding="utf-8")
        for pref, value in (
            ("browser.search.suggest.enabled", "false"),
            ("browser.urlbar.suggest.trending", "false"),
            ("browser.search.separatePrivateDefault.featureGate", "true"),
            ("browser.search.separatePrivateDefault.enabled", "true"),
        ):
            self.assertIn(f'user_pref("{pref}", {value});', baseline)

    def test_consent_pref_is_the_one_the_patch_reads(self):
        patch = (ROOT / "browser" / "patches" / "0004-search-require-per-engine-consent-for-suggestions.patch").read_text()
        pref = re.search(r'PREF_OPTIN = "([^"]+)"', self.text).group(1)
        self.assertIn(f'pref: "{pref}"', patch)
        self.assertIn('default: "",', patch, "no engine may have consent by default")
        removed = [line for line in patch.splitlines() if line.startswith("-") and not line.startswith("---")]
        self.assertEqual(
            [line.strip() for line in removed],
            ["-      SearchSuggestionController.engineOffersSuggestions(engine, fetchTrending)"],
            "the patch may only add a condition, never drop an upstream one",
        )


class DownloadsPanelTest(unittest.TestCase):
    """Flow E in the engine's downloads panel (patch 0007) uses the Shell's list of program file types."""

    def test_the_branding_module_and_the_shell_list_the_same_types(self):
        def listed(path: Path) -> list[str]:
            block = re.search(r"RISKY_EXTENSIONS = Object\.freeze\(\[(.*?)\]\)", path.read_text(encoding="utf-8"), re.S).group(1)
            return re.findall(r'"(\.[a-z]+)"', block)

        shell = listed(SHELL / "lib" / "risky.js")
        branding = listed(ROOT / "browser" / "branding" / "nulavio" / "NulavioDownloads.sys.mjs")
        self.assertEqual(shell, branding)
        self.assertIn(".appimage", shell)

    def test_the_patch_only_closes_open_for_programs(self):
        name = "0007-downloads-never-open-a-program-from-the-downloads-ui.patch"
        patch = (ROOT / "browser" / "patches" / name).read_text(encoding="utf-8")
        added = [line[1:] for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++")]
        self.assertTrue(any("NulavioDownloads.isProgram" in line for line in added))
        self.assertFalse(any("deleteFile" in line for line in added))  # "Show in folder" and "Delete" stay
        self.assertIn(name, (ROOT / "browser" / "patches" / "series").read_text(encoding="utf-8"))

    def test_the_patch_takes_the_status_separator_from_fluent(self):
        # Firefox 161 moved the downloads strings to Fluent and removed DownloadsCommon.strings: a call to it
        # throws in the panel, for a finished program, before its status line is set (#595).
        name = "0007-downloads-never-open-a-program-from-the-downloads-ui.patch"
        patch = (ROOT / "browser" / "patches" / name).read_text(encoding="utf-8")
        added = [line[1:] for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++")]
        self.assertFalse([line for line in added if "DownloadsCommon.strings" in line])
        self.assertTrue(any('formatValue("downloads-status-separator"' in line for line in added))


class ProfileTemplatesTest(unittest.TestCase):
    def setUp(self):
        self.text = module_text("NulavioProfiles.sys.mjs")

    def listed(self, name: str) -> list[str]:
        block = re.search(rf"export const {name} = Object\.freeze\(\[(.*?)\]\);", self.text, re.S).group(1)
        return re.findall(r'"([a-z-]+)"', block)

    def test_templates_use_offered_icons_and_colours(self):
        avatars, colors = set(self.listed("AVATARS")), set(self.listed("COLORS"))
        templates = re.findall(r'id: "(\w+)", avatar: "([a-z-]+)", color: "(\w+)"', self.text)
        self.assertEqual([t[0] for t in templates], ["personal", "work", "banking", "research", "sensitive"])
        for template_id, avatar, color in templates:
            with self.subTest(template=template_id):
                self.assertIn(avatar, avatars)
                self.assertIn(color, colors)
        names = (SHELL / "lib" / "names.js").read_text(encoding="utf-8")
        for template_id, *_ in templates:
            key = re.search(rf'{template_id}: "(\w+)"', names).group(1)
            self.assertIn(key, locale("en"))

    def test_sensitive_template_only_sets_engine_prefs_that_clear_and_block_installs(self):
        block = re.search(r"export const SENSITIVE_PREFS = Object\.freeze\(\{(.*?)\}\);", self.text, re.S).group(1)
        prefs = dict(re.findall(r'"([\w.]+)": (true|false|"\w+")', block))
        self.assertEqual(prefs["privacy.sanitize.sanitizeOnShutdown"], "true")
        self.assertEqual(prefs["privacy.clearOnShutdown_v2.cookiesAndStorage"], "true")
        self.assertEqual(prefs["xpinstall.enabled"], "false")
        # Nothing that weakens a protection (sandbox, TLS, Safe Browsing, updates, signatures).
        for name in prefs:
            self.assertFalse(re.match(r"(security|browser\.safebrowsing|app\.update|extensions\.update|network)\.", name), name)

    def test_no_temporary_profile_until_it_exists(self):
        self.assertNotIn("temporary", [t for t in self.listed("TEMPLATES")])
        self.assertNotRegex(self.text, r'id: "temporary"')

    def test_colours_are_design_tokens(self):
        tokens = json.loads((ROOT / "docs" / "brand" / "tokens.json").read_text(encoding="utf-8"))
        for theme in ("light", "dark"):
            self.assertEqual(
                set(self.listed("COLORS")) | {"on"},
                set(tokens["color"][theme]["identity"]) - {"$description", "edge", "ring"},
            )
        for color in self.listed("COLORS"):
            self.assertIn(f"color_{color}", locale("en"))
        for avatar in self.listed("AVATARS"):
            self.assertIn(f"avatar_{avatar.replace('-', '_')}", locale("en"))


class RoutingTest(unittest.TestCase):
    """Smart Profile Routing wiring (ADR 0003). Decisions are tested on the engine (test_routing.py)."""

    BRANDING = ROOT / "browser" / "branding" / "nulavio"

    def test_handler_runs_before_the_browser_opens_links(self):
        conf = (self.BRANDING / "components.conf").read_text(encoding="utf-8")
        entry = re.search(r'"command-line-handler": "([^"]+)"', conf).group(1)
        # Handlers run in alphabetical order; the browser opens URLs in "m-browser" and "x-default".
        self.assertLess(entry, "m-browser")
        module = re.search(r'"esModule": "resource:///modules/nulavio/([^"]+)"', conf).group(1)
        self.assertTrue((self.BRANDING / module).is_file())
        moz_build = (self.BRANDING / "moz.build").read_text(encoding="utf-8")
        self.assertRegex(moz_build, rf'EXTRA_JS_MODULES\.nulavio \+= \[[^\]]*"{re.escape(module)}"')
        self.assertIn('XPCOM_MANIFESTS += ["components.conf"]', moz_build)

    def test_address_bar_hook_is_small_and_conservative(self):
        patch = (
            ROOT / "browser" / "patches" / "0005-urlbar-let-smart-profile-routing-decide-typed-navigations.patch"
        ).read_text()
        added = [line[1:] for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++")]
        removed = [line for line in patch.splitlines() if line.startswith("-") and not line.startswith("---")]
        self.assertEqual(removed, [], "the hook only adds code")
        self.assertLessEqual(len(added), 25)
        self.assertIn('    "resource:///modules/nulavio/NulavioUrlbarRouting.sys.mjs",', added)
        hook = (self.BRANDING / "NulavioUrlbarRouting.sys.mjs").read_text(encoding="utf-8")
        self.assertIn("return false;", hook, "an unavailable router must not block typing")
        self.assertIn('"NulavioUrlbarRouting.sys.mjs"', (self.BRANDING / "moz.build").read_text(encoding="utf-8"))
        routing = module_text("NulavioRouting.sys.mjs")
        self.assertIn('if (postData || !["current", "tab", "tabshifted", "window"].includes(where)) {', routing)

    def test_link_menu_is_explicit_and_not_private(self):
        background = (SHELL / "background.js").read_text(encoding="utf-8")
        self.assertIn('targetUrlPatterns: ["http://*/*", "https://*/*"]', background)
        self.assertIn("tab?.incognito", background)
        # Through lib/reach.js since #1067: openIn, the unlock page for a locked profile, a refusal shown.
        # With the directory the item names (#1105): a profile that got its id since is refused, and that is shown.
        self.assertIn("openFromLinkMenu(chosen.id, info.linkUrl, tab?.id, chosen.path)", background)
        self.assertIn(
            "await routing.openIn(profileId, href, ...checked);", (SHELL / "lib" / "reach.js").read_text(encoding="utf-8")
        )

    def test_handler_only_hands_over(self):
        handler = (self.BRANDING / "NulavioCommandLine.sys.mjs").read_text(encoding="utf-8")
        self.assertIn("resource://builtin-addons/nulavio-shell/modules/NulavioRouting.sys.mjs", handler)
        self.assertNotRegex(handler, r"execProcess|sendCommandLine|Services\.prefs\.set")

    def test_never_a_shell_and_never_session_data(self):
        routing = module_text("NulavioRouting.sys.mjs") + module_text("NulavioRouter.sys.mjs")
        forbidden = r"nsIProcess|Subprocess\.|/bin/sh|\bbash\b|Services\.cookies|nsICookie|SessionStore|sessionstore\.js"
        self.assertIsNone(re.search(forbidden, routing), "routing must not run commands or touch sessions")
        # Its launches start an engine only through the one start per profile that the menus use too (#1093), with
        # an argument list, its lock state read again just before an engine is started (#1106).
        self.assertIn('await lazy.NulavioProfiles.sendOrStart(profile.path, args, reach === "start", relocked)', routing)
        self.assertNotIn("execProcess", routing)
        profiles = module_text("NulavioProfiles.sys.mjs")
        self.assertIn('this.#startHeld(path, () => service.execProcess(["--profile", path, ...args]));', profiles)

    def test_only_plain_url_forms_and_web_schemes_are_routed(self):
        router = module_text("NulavioRouter.sys.mjs")
        self.assertIn('const URL_FLAGS = new Set(["url", "new-tab", "new-window"]);', router)
        self.assertIn('const ROUTABLE_SCHEMES = new Set(["http", "https"]);', router)
        self.assertIn('return stay("private");', router)

    def test_pages_for_a_held_link_read_it_from_the_module(self):
        """Another installed extension can open any Shell page as a tab with a query of its own. The ask, blocked
        and unlock pages take only the id of a held link from their address (the unlock page also a profile to
        unlock, with no link): the link, the rule, the profile and the reason come from the routing module."""
        page = (SHELL / "routing" / "page.js").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r'\.get\("(\w+)"\)', page), ["h"])
        self.assertIn("routing.held(id, `routing/${mode}.html`)", page)
        unlock = (SHELL / "vault" / "unlock.js").read_text(encoding="utf-8")
        self.assertEqual(sorted(set(re.findall(r'params\.get\("(\w+)"\)', unlock))), ["h", "p"])
        self.assertIn('browser.nulavioRouting.held(id, "vault/unlock.html")', unlock)
        routing = module_text("NulavioRouting.sys.mjs")
        opener = routing[routing.index("async #openPage(") :]
        self.assertIn("const id = this.hold(page, params);", opener)
        self.assertIn("{ h: id }", opener)
        vault = module_text("NulavioVault.sys.mjs")
        opener = vault[vault.index("async openUnlockPage(") :]
        self.assertIn('params.set("h", lazy.NulavioRouting.hold("vault/unlock.html"', opener)
        self.assertNotIn('params.set("u"', opener)
        self.assertNotIn('params.set("src"', opener)  # the source is in the held link; the page reads no `src`

    def test_held_and_asked_links_open_in_a_normal_window(self):
        """#670: the pages for a held link (ask, blocked, unlock) and a held link that stays open as the engine opens a
        link from another app: in a normal window of the profile, a new one when only private windows are open; never
        in whichever window was used last, which may be private. Behaviour: test_held_links 08, 09 and 10."""
        routing = module_text("NulavioRouting.sys.mjs")
        page = routing[routing.index("async #openPage(") :]
        page = page[: page.index("\n  }\n")]
        self.assertTrue(page.split("\n", 2)[1].strip().startswith("const win = await this.#browserWindow();"), page)
        # No wait between keeping the link and opening its page: a slow first window must not take a slot of the
        # 64 kept links (evicting one a page already shows) before there is a page to show it.
        after_hold = page[page.index("const id = this.hold(page, params);") :]
        self.assertNotIn("await", after_hold)
        self.assertIn("this.#openFrom(win, `${policy.getURL(page)}?${query}`);", after_hold)
        self.assertEqual(len(re.findall(r"openTrustedLinkIn\(", routing)), 1, "every open goes through #openFrom")
        opener = routing[routing.index("\n  #openFrom(win, url) {") :]
        opener = opener[: opener.index("\n  }\n")]
        self.assertIn("const forceNonPrivate = !lazy.PrivateBrowsingUtils.permanentPrivateBrowsing;", opener)
        self.assertIn('win.openTrustedLinkIn(url, "tab", { forceNonPrivate })', opener)
        self.assertIn("this.#openFrom(await this.#browserWindow(), url);", routing)
        self.assertIn("await this.#openInNormalWindow(url); // held at start-up", routing)
        # The Vault's own opener of the unlock page (the link menu, the held-link pages' "Unlock and open" and "Try
        # again", the engine's menus): its callers may wait first, so the last window used may be a private one
        # (#1066 review, round 2).
        vault = module_text("NulavioVault.sys.mjs")
        opener = vault[vault.index("async openUnlockPage(") :]
        opener = opener[: opener.index("\n  }\n")]
        self.assertEqual(len(re.findall(r"openTrustedLinkIn\(", vault)), 1, vault)
        self.assertIn("const forceNonPrivate = !lazy.PrivateBrowsingUtils.permanentPrivateBrowsing;", opener)
        self.assertIn('"tab", { forceNonPrivate });', opener)

    def test_rules_are_never_inferred(self):
        # Only the settings page, the toolbar selector and the ask page create or change rules.
        for path in SHELL.rglob("*.js"):
            text = path.read_text(encoding="utf-8")
            if re.search(r"\.(addRule|setRuleAction)\(", text):
                with self.subTest(path=str(path.relative_to(SHELL))):
                    self.assertIn(
                        path.relative_to(SHELL).as_posix(),
                        {
                            "settings/settings.js",
                            "profiles/popup.js",
                            "routing/page.js",
                            "experiments/routing/parent.js",
                        },
                    )


class PackagingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_assembled_pages_resolve_every_local_reference(self):
        out = self.tmp / "shell"
        files = set(make_shell.assemble(out))
        for page in out.rglob("*.html"):
            for ref in re.findall(r'(?:src|href|srcset)="([^"]+)"', page.read_text(encoding="utf-8")):
                if ref.startswith("#"):
                    continue  # a section of the same page
                target = (page.parent / ref.split("#")[0]).resolve()
                with self.subTest(page=page.name, ref=ref):
                    self.assertTrue(target.is_file(), f"{ref} missing")
                    self.assertIn(str(target.relative_to(out.resolve())), files)
        for icon in make_shell.manifest()["icons"].values():
            self.assertIn(icon, files)

    def test_unprivileged_variant_for_temporary_installs(self):
        out = self.tmp / "plain"
        files = make_shell.assemble(out, privileged=False)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        for key in ("experiment_apis", "action", "commands", "omnibox", "options_ui"):
            self.assertNotIn(key, manifest)
        # Only the plain-data modules the pages import stay (no experiment, no privileged module).
        self.assertFalse(
            [
                f
                for f in files
                if f.split("/")[0] in ("experiments", "modules", "settings", "profiles", "routing", "vault")
                and f not in make_shell.PLAIN_MODULES
            ]
        )
        self.assertIn("newtab/newtab.html", files)
        self.assertEqual(manifest["permissions"], make_shell.manifest()["permissions"])

    def test_every_relative_import_resolves_in_both_variants(self):
        """CI (Track A): the variant for a distribution Firefox dropped modules/ while lib/ui.js imported
        modules/NulavioAvatars.sys.mjs, so every page and the background failed to load there."""
        pattern = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(\s*|^\s*import\s+)["'](\.{1,2}/[^"']+)["']""", re.MULTILINE)
        for privileged in (True, False):
            out = self.tmp / f"imports-{privileged}"
            files = set(make_shell.assemble(out, privileged=privileged))
            for script in sorted(p for p in out.rglob("*") if p.suffix in (".js", ".mjs")):
                if script.relative_to(out).parts[0] in ("experiments", "modules") and privileged:
                    continue  # chrome code: resource:// and moz-src:// imports, checked with the engine
                for ref in pattern.findall(script.read_text(encoding="utf-8")):
                    target = (script.parent / ref).resolve()
                    with self.subTest(privileged=privileged, script=str(script.relative_to(out)), ref=ref):
                        self.assertTrue(target.is_file(), f"{ref} missing")
                        self.assertIn(str(target.relative_to(out.resolve())), files)

    def test_plain_modules_use_no_privileged_global(self):
        for relative in make_shell.PLAIN_MODULES:
            text = (ROOT / "browser" / "shell" / relative).read_text(encoding="utf-8")
            code = re.sub(r"/\*.*?\*/|//[^\n]*", "", text, flags=re.DOTALL)
            with self.subTest(module=relative):
                self.assertNotRegex(code, r"\b(?:Services|ChromeUtils|Components|Cc|Ci|Cu|import)\b")

    def test_build_files_list_every_file_under_builtin_addons(self):
        branding = self.tmp / "branding"
        branding.mkdir()
        shell = make_shell.install(branding)
        generated = {"jar.mn", "moz.build"}
        files = sorted(str(p.relative_to(shell)) for p in shell.rglob("*") if p.is_file() and p.name not in generated)
        jar = (shell / "jar.mn").read_text(encoding="utf-8").splitlines()
        self.assertIn("browser.jar:", jar)
        entries = [line.strip() for line in jar if line.startswith("    ")]
        self.assertEqual(entries, [f"builtin-addons/nulavio-shell/{f} ({f})" for f in files])
        self.assertIn('JAR_MANIFESTS += ["jar.mn"]', (shell / "moz.build").read_text(encoding="utf-8"))

    def test_branding_builds_the_shell(self):
        moz_build = (ROOT / "browser" / "branding" / "nulavio" / "moz.build").read_text(encoding="utf-8")
        self.assertRegex(moz_build, r'DIRS \+= \[[^\]]*"shell"')


class GuardModuleTest(unittest.TestCase):
    """Nulavio Guard at run time: what it watches, where its record lives, what it never does."""

    def setUp(self):
        self.source = module_text("NulavioGuard.sys.mjs")
        block = self.source[self.source.index("WATCHED_PREFS = Object.freeze([") :]
        self.watched = re.findall(r'"([^"]+)"', block[: block.index("]);")])

    def watches(self, name: str) -> bool:
        return name in self.watched or any(w.endswith(".") and name.startswith(w) for w in self.watched)

    def test_watches_every_protective_pref_the_launcher_guard_checks(self):
        rules = json.loads((ROOT / "browser" / "config" / "guard-rules.json").read_text(encoding="utf-8"))["rules"]
        # Automation prefs are set (and left in prefs.js) by the AI Bridge for an agent session in a given profile.
        automation = {"remote.prefs.recommended", "marionette.port"}
        for rule in rules:
            if rule["pref"] not in automation:
                self.assertTrue(self.watches(rule["pref"]), rule["pref"])
        for name in ("network.proxy.http", "network.proxy.type", "network.trr.uri", "security.enterprise_roots.enabled"):
            self.assertTrue(self.watches(name), name)

    def test_record_lives_in_the_profile_and_nothing_is_sent(self):
        self.assertIn('RECORD = "nulavio-guard.json"', self.source)
        self.assertIn('"ProfD"', self.source)
        for forbidden in ("fetch(", "XMLHttpRequest", "newChannel", "sendBeacon", "WebSocket"):
            self.assertNotIn(forbidden, self.source)

    def test_undo_only_after_a_click(self):
        review = (SHELL / "guard" / "review.js").read_text(encoding="utf-8")
        background = (SHELL / "background.js").read_text(encoding="utf-8")
        self.assertNotIn("resolve(", background)
        self.assertIn("browser.runtime.onStartup.addListener", background)  # the event page starts with the browser
        self.assertIn('addEventListener("click"', review)
        self.assertEqual(review.count("guard.resolve("), 1)


@requires_node
class GuardSearchUndoTest(unittest.TestCase):
    """#896: "Restore previous engine" put back each of the two previous engines (regular and private) still
    installed and failed only when neither was, so with one gone the page said "Undone." and the change that stayed
    was no longer reported. Each default that changed is now put back on its own; one that cannot be stays reported
    and the page says which. A record without search defaults is not compared against (OpenCodeReview round 2 on
    #876). tests/lib/guard_search_undo_driver.mjs runs the module against a stand-in search service."""

    WAS: ClassVar[dict] = {"default": "A", "private": "B"}
    NOW: ClassVar[dict] = {"default": "C", "private": "D"}

    @classmethod
    def setUpClass(cls):
        done = subprocess.run(
            [
                "node",
                str(ROOT / "tests" / "lib" / "guard_search_undo_driver.mjs"),
                str(SHELL / "modules" / "NulavioGuard.sys.mjs"),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        cls.out = json.loads(done.stdout)

    def test_both_previous_engines_are_put_back(self):
        case = self.out["both"]
        self.assertEqual(case["found"], {"before": self.WAS, "after": self.NOW})
        self.assertEqual(case["clicks"][0]["left"], 0)
        self.assertEqual(case["clicks"][0]["engine"], self.WAS)
        self.assertIsNone(case["clicks"][0]["finding"])

    def test_the_regular_engine_gone_is_still_reported(self):
        case = self.out["regularGone"]
        self.assertEqual(case["found"], {"before": self.WAS, "after": self.NOW}, "the case was not set up")
        first, second = case["clicks"]
        # The private one is put back; the regular one stays as it was changed, and the page says so.
        self.assertEqual(first["error"], "engine-gone-default")
        self.assertEqual(first["engine"], {"default": "C", "private": "B"})
        self.assertEqual(first["set"], [["private", "B", "user_private_split"]])
        # The finding stays, saying only the change that is left, in the record as on the page.
        left = {"before": self.WAS, "after": {"default": "C", "private": "B"}}
        self.assertEqual(first["finding"], left)
        self.assertEqual(first["saved"], left)
        # Asked again: nothing more can be put back, and nothing is changed.
        self.assertEqual(second["error"], "engine-gone")
        self.assertEqual(second["set"], [])
        self.assertEqual(second["finding"], left)

    def test_the_private_engine_gone_is_still_reported(self):
        case = self.out["privateGone"]
        self.assertEqual(case["found"], {"before": self.WAS, "after": self.NOW}, "the case was not set up")
        first, second = case["clicks"]
        self.assertEqual(first["error"], "engine-gone-private")
        self.assertEqual(first["engine"], {"default": "A", "private": "D"})
        self.assertEqual(first["set"], [["default", "A", "user"]])
        left = {"before": self.WAS, "after": {"default": "A", "private": "D"}}
        self.assertEqual(first["finding"], left)
        self.assertEqual(first["saved"], left)
        self.assertEqual(second["error"], "engine-gone")
        self.assertEqual(second["finding"], left)

    def test_neither_engine_installed_changes_nothing(self):
        click = self.out["neither"]["clicks"][0]
        self.assertEqual((click["error"], click["set"], click["engine"]), ("engine-gone", [], self.NOW))
        self.assertEqual(click["finding"], {"before": self.WAS, "after": self.NOW})

    def test_only_the_default_that_changed_is_touched(self):
        gone = self.out["privateOnlyGone"]["clicks"][0]
        self.assertEqual((gone["error"], gone["set"]), ("engine-gone", []))
        there = self.out["privateOnly"]["clicks"][0]
        self.assertEqual((there["left"], there["set"]), (0, [["private", "B", "user_private_split"]]))

    def test_a_record_without_search_defaults_is_not_compared_against(self):
        for name in ("recordNull", "recordWithout"):
            with self.subTest(name):
                case = self.out[name]
                self.assertIsNone(case["found"])
                self.assertEqual(case["record"], self.NOW, "the record takes the defaults it can read now")

    def test_defaults_that_cannot_be_read_leave_the_record_as_it_was(self):
        case = self.out["unreadableNow"]
        self.assertIsNone(case["found"])
        self.assertEqual(case["record"], self.WAS)

    def test_a_successful_setter_can_leave_a_different_effective_default(self):
        click = self.out["fallback"]["clicks"][0]
        self.assertEqual(click.get("error"), "search-restore-default")
        self.assertEqual(click["engine"], {"default": "C", "private": "B"})
        self.assertEqual(click["saved"], {"before": self.WAS, "after": click["engine"]})

    def test_a_hidden_engine_is_not_set_even_when_it_can_be_found_by_name(self):
        click = self.out["hidden"]["clicks"][0]
        self.assertEqual(click["error"], "search-restore-default")
        self.assertEqual(click["set"], [["private", "B", "user_private_split"]])
        self.assertEqual(click["engine"], {"default": "C", "private": "B"})
        self.assertEqual(click["saved"], {"before": self.WAS, "after": click["engine"]})

    def test_a_missing_shared_engine_is_reported_without_splitting_the_defaults(self):
        click = self.out["linkedMissing"]["clicks"][0]
        self.assertEqual(click["error"], "engine-gone")
        self.assertFalse(click["split"])
        self.assertEqual(click["set"], [])
        self.assertEqual(click["saved"], {"before": {"default": "A", "private": "A"}, "after": {"default": "C", "private": "C"}})

    def test_linked_defaults_stay_linked(self):
        click = self.out["linked"]["clicks"][0]
        self.assertFalse(click["split"])
        self.assertEqual(click["set"], [["default", "A", "user"]])
        self.assertEqual(click["left"], 0)
        self.assertEqual(click["engine"], {"default": "A", "private": "A"})

    def test_a_disabled_feature_cannot_replace_the_regular_engine_with_the_private_one(self):
        click = self.out["gated"]["clicks"][0]
        self.assertEqual(click["engine"], {"default": "A", "private": "A"})
        self.assertEqual(click["error"], "search-restore-private")
        self.assertEqual(click["saved"], {"before": self.WAS, "after": click["engine"]})

    def test_a_linked_regular_restore_preserves_an_already_correct_private_default(self):
        click = self.out["coupledRegularOnly"]["clicks"][0]
        self.assertEqual(click["engine"], {"default": "C", "private": "C"})
        self.assertEqual(click["error"], "search-restore-default")
        self.assertEqual(click["set"], [])

    def test_a_second_external_change_preserves_the_original_target_in_each_context(self):
        self.assertEqual(self.out["nextChange"], {"before": self.WAS, "after": {"default": "C", "private": "E"}})
        self.assertEqual(self.out["nextClick"]["saved"], {"before": self.WAS, "after": {"default": "C", "private": "B"}})
        self.assertIsNone(self.out["voluntary"])

    def test_a_setter_failure_records_the_verified_defaults(self):
        click = self.out["rejected"]["clicks"][0]
        self.assertEqual(click["error"], "search-restore-private")
        self.assertEqual(click["saved"], {"before": self.WAS, "after": {"default": "A", "private": "D"}})

    def test_a_failed_record_write_recovers_from_the_last_durable_record(self):
        for key, code, expected in [
            ("diskPartial", "search-save-default", {"before": self.WAS, "after": {"default": "C", "private": "B"}}),
            ("diskFullRestore", "search-save-restored", None),
        ]:
            with self.subTest(key=key):
                failed = self.out[key]["failed"]
                self.assertEqual(failed["error"], code)
                self.assertEqual(failed["saved"], {"before": self.WAS, "after": self.NOW})
                self.assertEqual(failed["finding"], expected)
                self.assertEqual(self.out[key]["reopened"], expected)

    def test_first_read_after_failed_start_compares_against_the_saved_baseline(self):
        self.assertEqual(self.out["deferred"], {"before": self.WAS, "after": self.NOW})

    def test_an_unavailable_service_keeps_a_recoverable_card(self):
        case = self.out["unavailable"]
        self.assertEqual(case["error"], "search-unreadable")
        self.assertEqual(case["saved"], {"before": self.WAS, "after": self.NOW})

    def test_a_legacy_card_without_a_previous_reading_is_retired(self):
        self.assertEqual(self.out["legacy"], {"card": None, "record": self.NOW})

    def test_the_card_names_the_private_default_and_the_page_shows_what_is_left(self):
        review = (SHELL / "guard" / "review.js").read_text(encoding="utf-8")
        self.assertIn('t("guardSearchPrivate", [change("private")])', review)
        catch = review.split("async function act(", 1)[1].split("} catch (e) {", 1)[1].split("\n}\n", 1)[0]
        self.assertLess(catch.index("await redraw();"), catch.index('announce(errorText(e), "error");'))
        for name in ("en", "pt_BR"):
            words = locale(name)
            for key in ("err_engine_gone_default", "err_engine_gone_private", "guardSearchPrivate"):
                with self.subTest(locale=name, key=key):
                    self.assertTrue(words[key]["message"].strip())


class LocaleKeysTest(unittest.TestCase):
    def test_no_message_is_defined_twice(self):
        """A key given twice keeps only the last one, so one feature shows another's words (#486: two features'
        `err_invalid_choice`)."""
        for name in ("pt_BR", "en"):
            with self.subTest(locale=name):
                text = (SHELL / "_locales" / name / "messages.json").read_text(encoding="utf-8")
                # The engine keeps message names in lower case, so two that differ only in case are one.
                keys = [key.lower() for key, _ in json.loads(text, object_pairs_hook=lambda pairs: pairs)]
                self.assertEqual(sorted({key for key in keys if keys.count(key) > 1}), [])


class PortugueseWordPairsTest(unittest.TestCase):
    """#1552: the engine may break a line at the hyphen of a Portuguese pair: at the narrow window the Guard's intro
    ended «desfaça-» with «as.» alone below. A word joiner (U+2060) after the hyphen keeps the pair together; it is
    not drawn, and find in the page still matches the plain pair. It goes in the strings of the Shell's pages, panels
    and cards, not on the settings pages (Firefox's panes and the Shell's own settings page), whose search matches
    the text as written, not in the error messages, which any surface shows and the tests quote, and not in the
    Fluent files."""

    JOINED: ClassVar[dict[str, list[str]]] = {
        "guardIntro": ["desfaça-as"],
        "assistantTaskNote": ["Mude-as"],
        "assistantPrivateText": ["Use-o"],
        "assistantTaskGoesOn": ["pará-la"],
        "firstrunWelcomeTitle": ["Boas-vindas"],
        "firstrunDefaultLead": ["e-mail"],
        "firstrunFilterPrivate": ["desligá-lo"],
        "firstrunProfileNote": ["lê-los"],
        "broken1": ["desligue-o"],
        "vaultNotOpenedUnexpected": ["abri-la"],
        "vaultNoMasterKey": ["abri-lo"],
        "vaultChoosePasswordHint": ["lê-los"],
        "methodsKeyringLeft": ["apagá-la"],
        "unlockWhy": ["abri-lo"],
        "methodsBackup": ["bloqueie-o"],
        "routingAskExplainPage": ["abri-lo"],
        "lookalikeWhy3": ["removê-lo"],
        "warnDanger": ["excluí-lo"],
        "whatsNewOffline": ["lê-las"],
        "tabCloseFailed": ["Feche-a"],
    }
    # Strings that keep a plain pair although no settings page draws them, each with its reason.
    PLAIN: ClassVar[dict[str, str]] = {
        "bandSurfaceWelcome": "the band is one line (nowrap, ellipsis)",
        "aiWorkspaceBarPaused": "a Firefox notification bar, not a Shell page",
        "gallerySendLine": "«modelo-exemplo» is a model name",
    }
    # Names written as they are typed, never prose.
    IDENTIFIERS: ClassVar[set[str]] = {"nulavio-envelope"}
    # Built from a prefix: `err_*` (any surface shows them, and tests quote them), `connect_*` (settings.js) and
    # `aiConfigIntro_*` (settings/ai.js), both on the Shell's own settings page.
    PLAIN_PREFIXES: ClassVar[tuple[str, ...]] = ("err_", "connect_", "aiConfigIntro_")

    def test_the_chosen_pairs_keep_their_joiner_and_no_other_string_has_one(self):
        messages = {k: v["message"] for k, v in locale("pt_BR").items()}
        for key, pairs in self.JOINED.items():
            for pair in pairs:
                with self.subTest(key=key, pair=pair):
                    self.assertIn(pair.replace("-", "-\u2060"), messages[key])
                    self.assertNotIn(pair, messages[key])
        self.assertEqual(sorted(k for k, m in messages.items() if "\u2060" in m), sorted(self.JOINED))
        for key, message in messages.items():
            with self.subTest(key=key):
                # Only between a hyphen and a letter; never the non-breaking hyphen, which find does not match in
                # every engine.
                self.assertEqual(re.findall(r"(?<![^\W\d_]-)\u2060|\u2060(?![^\W\d_])", message), [])
                self.assertNotIn("\u2011", message)

    def test_every_other_pair_is_on_a_settings_page_or_listed(self):
        # A new page, panel or card string with a plain pair fails here: join it, or say why it stays plain.
        messages = {k: v["message"] for k, v in locale("pt_BR").items()}
        settings = "\n".join(p.read_text(encoding="utf-8") for p in sorted((SHELL / "settings").rglob("*")) if p.is_file())
        # Named as a string or in a data-i18n attribute ("placeholder:key"), not merely a variable of the same name.
        on_settings = {key for key in messages if re.search(rf"[\"'`:]{key}[\"'`]", settings)}
        self.assertEqual(sorted(on_settings & set(self.JOINED)), [])
        self.assertEqual(sorted(set(self.PLAIN) & (on_settings | set(self.JOINED))), [])
        for key, message in messages.items():
            if key in on_settings or key in self.PLAIN or key.startswith(self.PLAIN_PREFIXES):
                continue
            with self.subTest(key=key):
                plain = re.findall(r"[^\W\d_]+-(?!\u2060)[^\W\d_]+", message)
                self.assertEqual([pair for pair in plain if pair not in self.IDENTIFIERS], [])
        for key in self.PLAIN:
            with self.subTest(key=key):
                self.assertRegex(messages[key], r"[^\W\d_]-[^\W\d_]")

    def test_english_the_fluent_files_and_the_settings_panes_have_none(self):
        for key, entry in locale("en").items():
            with self.subTest(locale="en", key=key):
                self.assertNotIn("\u2060", entry["message"])
                self.assertNotIn("\u2011", entry["message"])
        for path in sorted((SHELL / "l10n").rglob("*.ftl")):
            with self.subTest(path=path.relative_to(SHELL).as_posix()):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("\u2060", text)
                self.assertNotIn("\u2011", text)
        # Firefox's settings search matches the text as written: «pop-ups» would not find «pop-\u2060ups».
        panes = (SHELL / "settings" / "native" / "panes.mjs").read_text(encoding="utf-8")
        used = set(re.findall(r"[\"'`]([A-Za-z]\w*)[\"'`]", panes))
        self.assertEqual(sorted(used & set(self.JOINED)), [])


def call_arguments(text: str, start: int) -> str:
    """The arguments of the call whose `(` ends just before `start`, up to its own `)`: nested calls,
    objects and brackets included, and a bracket inside a string literal, a comment or a regex literal
    not counted. A `/` after an operator or an opening bracket starts a regex literal, otherwise it divides."""
    depth, quote, index = 1, None, start
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = None
        elif char in "\"'`":
            quote = char
        elif text.startswith("//", index):
            index = text.find("\n", index)
            if index < 0:
                break
        elif text.startswith("/*", index):
            index = text.find("*/", index + 2) + 1
            if index <= 0:
                break
        elif char == "/" and (text[start:index].rstrip()[-1:] or "(") in "([{,;:=!&|?+-*%<>~^":
            klass, index = False, index + 1
            while index < len(text) and (klass or text[index] != "/"):
                if text[index] == "\\":
                    index += 1
                elif text[index] in "[]":
                    klass = text[index] == "["
                index += 1
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
            if depth == 0:
                return text[start:index]
        index += 1
    return text[start:]


class LastTabCloseTest(unittest.TestCase):
    """#700, #720: Close, Cancel and "Don't open" on a page that is its window's only tab. The engine refuses
    `tabs.update` to an about: address from an extension page, so the button did nothing; removing the tab
    closed the window. One function closes every such page."""

    PAGES = (
        "ai/request.js",
        "vault/unlock.js",
        "vault/create.js",
        "guard/review.js",
        "warning/warning.js",
        "passwords/lookalike.js",
        "routing/page.js",
    )
    ABOUT = r"""["'`]about:"""

    def test_the_scan_reads_the_whole_call(self):
        missed = 'tabs.update(Number(id), { url: "about:newtab" });'
        self.assertRegex(call_arguments(missed, missed.index("(") + 1), self.ABOUT)
        quoted = 'tabs.update(tab.id, { url: ")" + "about:blank" }); other("about:x");'
        self.assertEqual(call_arguments(quoted, quoted.index("(") + 1), 'tab.id, { url: ")" + "about:blank" }')
        # A comment or a regex literal is skipped whole: a bracket or a quote in it is not counted (OpenCodeReview, #735).
        for early in (
            'tabs.update(tab.id, /* ) */ { url: "about:newtab" });',
            'tabs.update(tab.id, // )\n  { url: "about:newtab" });',
            'tabs.update(tab.id, { url: s.replace(/[)]/, "") + "about:blank" });',
            'tabs.update(tab.id, { url: s.replace(/\\)/g, "") + "about:blank" });',
        ):
            with self.subTest(early=early):
                self.assertRegex(call_arguments(early, early.index("(") + 1), self.ABOUT)
        for late in (
            'tabs.update(tab.id, { url: web }); // (it\'s a web page)\nother("about:x");',
            'tabs.update(tab.id, /* ( */ { url: web }); other("about:x");',
            'tabs.update(tab.id, { url: web.replace(/[(]/, "") }); other("about:x");',
            'tabs.update(tab.id, { url: n / 2 }); other("about:x");',
        ):
            with self.subTest(late=late):
                self.assertNotRegex(call_arguments(late, late.index("(") + 1), self.ABOUT)

    def test_no_shell_script_loads_an_about_address_into_a_tab(self):
        for script in sorted(p for p in SHELL.rglob("*") if p.suffix in (".js", ".mjs")):
            text = script.read_text(encoding="utf-8")
            for call in re.finditer(r"tabs\.update\(", text):
                with self.subTest(script=str(script.relative_to(SHELL))):
                    self.assertNotRegex(call_arguments(text, call.end()), self.ABOUT)

    def test_every_page_with_close_or_cancel_uses_the_one_function(self):
        for page in self.PAGES:
            text = (SHELL / page).read_text(encoding="utf-8")
            with self.subTest(page=page):
                self.assertRegex(text, r'import \{ closeOwnTab(?:Soon)? \} from "\.\./lib/tabs\.js";')
                self.assertNotIn("tabs.remove(", text)
                self.assertNotIn("siblings", text)

    def test_the_page_asks_the_background_and_says_when_it_cannot(self):
        text = (SHELL / "lib" / "tabs.js").read_text(encoding="utf-8")
        body = text[text.index("export async function closeOwnTab(") :]
        body = body[: body.index("\n}\n")]
        # The page no longer counts or removes tabs itself (#741): the background decides, one close per window.
        for own in ("tabs.query(", "tabs.remove(", "tabs.create(", "tabs.getCurrent("):
            self.assertNotIn(own, body)
        self.assertIn('(await browser.runtime.sendMessage({ type: "close-own-tab" })) !== true', body)
        self.assertIn('failed(t("tabCloseFailed"))', body.split("catch", 1)[1])
        self.assertNotIn("about:", body)
        # The page asks once its own document has loaded: the background refuses a tab it finds loading (#1433).
        wait = 'if (document.readyState !== "complete") {'
        self.assertLess(body.index(wait), body.index("browser.runtime.sendMessage("))
        self.assertIn('window.addEventListener("load", resolve, { once: true })', body)
        # A second click while the tab closes does nothing; a failure lets the page try again.
        self.assertLess(body.index("if (closing) {"), body.index("browser.runtime.sendMessage("))
        self.assertLess(body.index("closing = true;"), body.index("try {"))
        self.assertIn("closing = false;", body.split("catch", 1)[1])
        for name in ("en", "pt_BR"):
            self.assertIn("tabCloseFailed", locale(name))

    def test_the_background_closes_only_the_asking_pages_own_tab(self):
        background = (SHELL / "background.js").read_text(encoding="utf-8")
        self.assertIn('import { tabCloser } from "./lib/tab-closer.js";', background)
        self.assertIn("const closeTab = tabCloser(browser.tabs);", background)
        listener = background[background.index('if (message?.type !== "close-own-tab") {') :]
        listener = listener[: listener.index("\n});\n")]
        # This extension's page, in a tab of its own, top frame; the tab it closes is the sender's, never one it names.
        self.assertIn("sender.id === browser.runtime.id", listener)
        self.assertIn('String(sender.url ?? "").startsWith(browser.runtime.getURL(""))', listener)
        self.assertIn("if (!page || !sender.tab || sender.frameId) {", listener)
        self.assertIn("return closeTab(sender.tab.id, sender.url);", listener)
        self.assertNotIn("message.tab", listener)
        # The one place that removes a Shell page's tab: no other Shell script counts and removes for a close.
        closer = (SHELL / "lib" / "tab-closer.js").read_text(encoding="utf-8")
        self.assertNotRegex(closer, r"(?m)^import ", "the closer runs in the background and in node, with no imports")
        self.assertNotRegex(closer, r"\bbrowser\.\w+\.\w+\(", "the closer only uses the tabs it is given")
        # Only visible tabs count (#720): the count, and the check before a new tab it opened is closed again (#774).
        self.assertIn("all.some(other => other.id !== tabId && !other.hidden)", closer)
        self.assertIn("(await tabs.query({ windowId })).filter(tab => !tab.hidden)", closer)

    def test_a_held_link_page_that_could_not_close_never_sends_the_link_twice(self):
        # "Open in …", "Try again" and "Unlock and open" send the link, then close the tab. When only the close
        # fails, the buttons that send it stay off for good; "Don't open" (which only closes) comes back.
        text = (SHELL / "routing" / "page.js").read_text(encoding="utf-8")
        # Each sends through openOrUnlock (lib/reach.js, #1040 review): openIn, then the unlock page when locked.
        # The page calls it in one place, send(), which takes away the buttons of a destination routing says is gone
        # (#1130 review); the buttons send through send().
        sender = text[text.index("async function send(") :]
        sender = sender[: sender.index("\n}\n")]
        self.assertEqual(text.count("openOrUnlock("), sender.count("openOrUnlock("))
        sends = [m.start() for m in re.finditer(r"await (?:routing\.openIn|browser\.nulavioVault\.openUnlockPage|send)\(", text)]
        self.assertEqual(len(sends), 2)
        for start in sends:
            after = text[start:]
            with self.subTest(call=after[: after.index("(")]):
                self.assertLess(after.index("sent = true;"), after.index("await closeThisTab();"))
                self.assertLess(after.index(";"), after.index("sent = true;"))  # the next statement
        enable = text[text.index("function enableActions(") :]
        self.assertIn('b.disabled = !enabled || (sent && !("close" in b.dataset));', enable[: enable.index("\n}\n")])
        dont_open = r'button\(t\("routingDontOpen"\), "button--quiet", closeThisTab\);\n\s+dontOpen\.dataset\.close = "";'
        self.assertRegex(text, dont_open)
        self.assertEqual(text.count("dataset.close"), 1)


# lib/tab-closer.js against fake tabs: each call settles one turn of the event loop later, so two closes started
# together interleave the same way every run. A window whose last visible tab is removed closes, as in the engine.
# Each tab shows `page:<id>` until the test navigates it. `hold` keeps a removal pending (as a page that warns
# before it is left does while the person answers) until the test lets it go; `fail` makes one removal fail once;
# `beforeQuery` runs once, as a count starts, and `afterQuery` once, right after one. A window left with no visible
# tab closes, whether its last one was removed or dragged out. The module is read as a data: address, which is always a module,
# so a node that does not tell a .js file's kind by its syntax runs it too.
# Tab events (#1394) travel as the engine's do, on one ordered channel with the answers: an event for a change made
# before a call's answer was read reaches the listeners before that answer; one for a change made after it comes
# a turn later, after the closer has acted on the answer. `startLoading` starts a navigation whose address has not
# changed yet, and the tab reads as loading until `stopLoading` (a load that ended without a new page, as a 204
# does); `reorder` moves a tab within its window.
TAB_CLOSER = r"""
const { readFileSync } = await import("node:fs");
const source = readFileSync(process.argv[1], "utf8");
const { tabCloser } = await import("data:text/javascript;charset=utf-8," + encodeURIComponent(source));
const later = () => new Promise(resolve => setImmediate(resolve));
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
const page = id => `page:${id}`;

function world(windows) {
  const shown = list => list.map(tab => ({ url: page(tab.id), ...tab }));
  const state = new Map(Object.entries(windows).map(([id, list]) => [Number(id), shown(list)]));
  const closed = [];
  const hold = new Map();
  const fail = new Set();
  const w = { closed, hold, fail, beforeQuery: null, afterQuery: null, asCounted: null, afterCreate: null, looks: 0 };
  let next = 100;
  const listeners = {};
  const outbox = [];
  const flush = () => {
    for (const [name, args] of outbox.splice(0)) {
      for (const listener of [...(listeners[name] ?? [])]) listener(...args);
    }
  };
  const emit = (name, ...args) => { outbox.push([name, args]); setImmediate(flush); };
  const event = name => ({
    addListener(listener) { (listeners[name] ??= new Set()).add(listener); },
    removeListener(listener) { listeners[name]?.delete(listener); },
  });
  w.listening = () => Object.values(listeners).reduce((n, set) => n + set.size, 0);
  const find = id => {
    for (const [windowId, list] of state) {
      const tab = list.find(t => t.id === id);
      if (tab) return { windowId, list, tab };
    }
    throw new Error(`no tab ${id}`);
  };
  w.tabs = {
    onUpdated: event("onUpdated"), onAttached: event("onAttached"), onDetached: event("onDetached"),
    onMoved: event("onMoved"), onRemoved: event("onRemoved"),
    async get(id) {
      await later();
      flush();
      const f = find(id);
      return { id, windowId: f.windowId, url: f.tab.url, status: f.tab.status ?? "complete" };
    },
    async query({ windowId, hidden }) {
      const first = w.beforeQuery;
      w.beforeQuery = null;
      first?.();
      await later();
      w.looks++;
      w.asCounted?.(); // not cleared: lands after a tabs.get issued with this query has read, before this reads
      flush();
      const found = (state.get(windowId) ?? [])
        .filter(t => hidden === undefined || Boolean(t.hidden) === hidden)
        .map(t => ({ id: t.id, windowId, url: t.url, hidden: Boolean(t.hidden), status: t.status ?? "complete" }));
      const then = w.afterQuery;
      w.afterQuery = null;
      then?.();
      return found;
    },
    async create({ windowId }) {
      await later();
      flush();
      const list = state.get(windowId);
      if (!list) throw new Error(`no window ${windowId}`);
      const tab = { id: next++, url: "new", fresh: true };
      list.push(tab);
      w.afterCreate?.(tab.id); // not cleared: the person acting right after the new tab opened
      return { id: tab.id, windowId };
    },
    async remove(id) {
      await later();
      await hold.get(id);
      if (fail.delete(id)) throw new Error("the engine refused");
      flush();
      const { windowId, list, tab } = find(id);
      list.splice(list.indexOf(tab), 1);
      emit("onRemoved", id, { windowId, isWindowClosing: false });
      emptied(windowId, list);
    },
  };
  w.tabsOf = id => state.has(id) ? state.get(id).map(t => t.fresh ? "new" : t.id) : null;
  const emptied = (windowId, list) => {
    if (!list.some(t => !t.hidden)) { state.delete(windowId); closed.push(windowId); }
  };
  w.move = (id, to) => {
    const { windowId, list, tab } = find(id);
    const oldPosition = list.indexOf(tab);
    list.splice(oldPosition, 1);
    emit("onDetached", id, { oldWindowId: windowId, oldPosition });
    state.get(to).push(tab);
    emit("onAttached", id, { newWindowId: to, newPosition: state.get(to).length - 1 });
    emptied(windowId, list);
  };
  w.drop = id => { // the person closes it
    const { windowId, list, tab } = find(id);
    list.splice(list.indexOf(tab), 1);
    emit("onRemoved", id, { windowId, isWindowClosing: false });
  };
  const info = (id, windowId, tab) => ({ id, windowId, url: tab.url, hidden: Boolean(tab.hidden) });
  w.navigate = (id, url) => {
    const { windowId, tab } = find(id);
    tab.url = url;
    tab.status = "loading";
    emit("onUpdated", id, { status: "loading", url }, info(id, windowId, tab));
  };
  w.startLoading = id => {
    const { windowId, tab } = find(id);
    tab.status = "loading";
    emit("onUpdated", id, { status: "loading" }, info(id, windowId, tab));
  };
  w.stopLoading = id => {
    const { windowId, tab } = find(id);
    tab.status = "complete";
    emit("onUpdated", id, { status: "complete" }, info(id, windowId, tab));
  };
  w.reorder = id => {
    const { windowId, list, tab } = find(id);
    const fromIndex = list.indexOf(tab);
    list.splice(fromIndex, 1);
    list.unshift(tab);
    emit("onMoved", id, { windowId, fromIndex, toIndex: 0 });
  };
  return w;
}

// What each page did from its own document before #741: count, then remove, with nothing shared.
async function perDocument(tabs, id) {
  const tab = await tabs.get(id);
  const visible = await tabs.query({ windowId: tab.windowId, hidden: false });
  if (!visible.some(other => other.id !== id)) await tabs.create({ windowId: tab.windowId });
  await tabs.remove(id);
}

const out = {};

{ // Before: two Shell pages, a window's only tabs, closing at once, each count the other: the window closes.
  const w = world({ 1: [{ id: 1 }, { id: 2 }] });
  await Promise.all([perDocument(w.tabs, 1), perDocument(w.tabs, 2)]);
  out.perDocument = { closed: w.closed, tabs: w.tabsOf(1) };
}
{ // Now: the second close counts after the first removal, and opens the new tab.
  const w = world({ 1: [{ id: 1 }, { id: 2 }] });
  const close = tabCloser(w.tabs);
  out.together = { answers: await Promise.all([close(1, page(1)), close(2, page(2))]), closed: w.closed, tabs: w.tabsOf(1) };
}
{ // Three at once, and a window with other tabs: nothing extra is opened there.
  const w = world({ 1: [{ id: 1 }, { id: 2 }, { id: 3 }], 2: [{ id: 4 }, { id: 5 }] });
  const close = tabCloser(w.tabs);
  await Promise.all([1, 2, 3, 4].map(id => close(id, page(id))));
  out.three = { closed: w.closed, one: w.tabsOf(1), two: w.tabsOf(2) };
}
{ // Only visible tabs count (#720): a window whose other tab is hidden keeps a new tab.
  const w = world({ 1: [{ id: 1 }, { id: 2, hidden: true }] });
  await tabCloser(w.tabs)(1, page(1));
  out.hidden = { closed: w.closed, tabs: w.tabsOf(1) };
}
{ // A removal that fails is reported to its page, and the next close in that window still runs.
  const w = world({ 1: [{ id: 1 }, { id: 2 }] });
  w.fail.add(1);
  const close = tabCloser(w.tabs);
  const [first, second] = await Promise.allSettled([close(1, page(1)), close(2, page(2))]);
  const reason = String(first.reason?.message);
  out.failed = { first: first.status, reason, second: second.value, closed: w.closed, tabs: w.tabsOf(1) };
}
{ // A removal still pending (the person has not answered a page's warning yet) holds the next close in its window
  // for as long as it takes, `wait` or not, and only there; once it is done, the next one counts without it.
  const w = world({ 1: [{ id: 1 }, { id: 2 }], 2: [{ id: 4 }, { id: 5 }] });
  let release;
  w.hold.set(1, new Promise(resolve => (release = resolve)));
  const close = tabCloser(w.tabs, { wait: 20 }); // the bound an earlier version had, which let the next one count
  const order = [];
  const pending = close(1, page(1)).then(() => order.push("held"));
  await pause(20);
  const same = close(2, page(2)).then(() => order.push("same window"));
  await close(4, page(4)).then(() => order.push("other window"));
  await pause(200);
  const whileHeld = { order: [...order], one: w.tabsOf(1) };
  release();
  await Promise.all([pending, same]);
  out.held = { whileHeld, order, closed: w.closed, one: w.tabsOf(1), two: w.tabsOf(2) };
}
{ // A tab moved to another window while its close waited is counted in the window it is now in.
  const w = world({ 1: [{ id: 1 }, { id: 2 }, { id: 3 }], 2: [{ id: 9, hidden: true }] });
  let release;
  w.hold.set(1, new Promise(resolve => (release = resolve)));
  const close = tabCloser(w.tabs);
  const first = close(1, page(1));
  await pause(20);
  const second = close(2, page(2)); // queued behind tab 1, in window 1
  await pause(20);
  w.move(2, 2); // window 2's only visible tab now
  release();
  await Promise.all([first, second]);
  out.moved = { closed: w.closed, one: w.tabsOf(1), two: w.tabsOf(2) };
}
{ // Moved while it was being counted: the window it left had another tab, the one it went to has none.
  const w = world({ 1: [{ id: 1 }, { id: 3 }], 2: [{ id: 9, hidden: true }] });
  w.afterQuery = () => w.move(1, 2);
  await tabCloser(w.tabs)(1, page(1));
  out.movedWhileCounted = { closed: w.closed, one: w.tabsOf(1), two: w.tabsOf(2) };
}
{ // A tab navigated to another page while its close waited is never removed for the page that left.
  const w = world({ 1: [{ id: 1 }, { id: 2 }, { id: 3 }] });
  let release;
  w.hold.set(1, new Promise(resolve => (release = resolve)));
  const close = tabCloser(w.tabs);
  const first = close(1, page(1));
  await pause(20);
  const second = close(2, page(2));
  await pause(20);
  w.navigate(2, "https://work.example/");
  release();
  await first;
  const left = await second.then(() => "removed", e => String(e.message));
  out.navigated = { left, closed: w.closed, one: w.tabsOf(1) };
}
{ // The window's other tab closed by the person right after the count: counted again, a new tab keeps the window.
  const w = world({ 1: [{ id: 1 }, { id: 3 }] });
  w.afterQuery = () => w.drop(3);
  const answer = await tabCloser(w.tabs)(1, page(1));
  out.otherClosedWhileCounted = { answer, closed: w.closed, one: w.tabsOf(1) };
}
{ // Navigated as it was counted, alone in its window: the same look sees it, and no new tab is opened for it.
  const w = world({ 1: [{ id: 1 }] });
  w.beforeQuery = () => w.navigate(1, "https://work.example/");
  const left = await tabCloser(w.tabs)(1, page(1)).then(() => "removed", e => String(e.message));
  out.navigatedWhileCounted = { left, closed: w.closed, one: w.tabsOf(1) };
}
{ // Dragged out alone right after the count, so its old window closed and the new tab could not open there:
  // counted again in the window it went to.
  const w = world({ 1: [{ id: 1 }], 2: [{ id: 9, hidden: true }] });
  w.afterQuery = () => w.move(1, 2);
  const answer = await tabCloser(w.tabs)(1, page(1)).then(String, e => String(e.message));
  out.movedOutAlone = { answer, closed: w.closed, two: w.tabsOf(2) };
}
{ // #774: dragged after the tab was read and before its window was counted, to a window where it is the only
  // visible tab. A count without it in the window it left, taken as still there, closed the window it went to.
  const w = world({ 1: [{ id: 1 }, { id: 3 }], 2: [{ id: 9, hidden: true }] });
  let looks = 0;
  w.asCounted = () => { if (++looks === 2) w.move(1, 2); };
  const answer = await tabCloser(w.tabs)(1, page(1)).then(String, e => String(e.message));
  out.draggedAsCounted = { answer, closed: w.closed, one: w.tabsOf(1), two: w.tabsOf(2) };
}
{ // #774: navigated after the tab was read and before its window was counted: never removed.
  const w = world({ 1: [{ id: 1 }, { id: 3 }] });
  let looks = 0;
  w.asCounted = () => { if (++looks === 2) w.navigate(1, "https://work.example/"); };
  const left = await tabCloser(w.tabs)(1, page(1)).then(() => "removed", e => String(e.message));
  out.navigatedAsCounted = { left, closed: w.closed, one: w.tabsOf(1) };
}
{ // #774: navigated, alone in its window, right after the closer opened a new tab for it: that tab goes again.
  const w = world({ 1: [{ id: 1 }] });
  w.afterCreate = () => w.navigate(1, "https://work.example/");
  const left = await tabCloser(w.tabs)(1, page(1)).then(() => "removed", e => String(e.message));
  out.navigatedAfterReplacement = { left, closed: w.closed, one: w.tabsOf(1) };
}
{ // #774: the person closes the first two new tabs as they open: the third is looked at, and the tab closes.
  const w = world({ 1: [{ id: 1 }] });
  let opened = 0;
  w.afterCreate = id => { if (++opened <= 2) w.drop(id); };
  const answer = await tabCloser(w.tabs)(1, page(1)).then(String, e => String(e.message));
  out.replacementsClosed = { answer, opened, closed: w.closed, one: w.tabsOf(1) };
}
{ // #774: a removal sent and then refused (it may have waited for the person to answer a page's warning) leaves
  // the new tab opened for it: by then it may hold what the person did there.
  const w = world({ 1: [{ id: 1 }] });
  w.fail.add(1);
  const answer = await tabCloser(w.tabs)(1, page(1)).then(String, e => String(e.message));
  out.refusedAfterReplacement = { answer, closed: w.closed, one: w.tabsOf(1) };
}
{ // #1394: a navigation started in the tab before the last count, its address not changed yet: never removed.
  const w = world({ 1: [{ id: 1 }, { id: 3 }] });
  let looks = 0;
  w.asCounted = () => { if (++looks === 2) w.startLoading(1); };
  const left = await tabCloser(w.tabs)(1, page(1)).then(() => "removed", e => String(e.message));
  out.loadingAsCounted = { left, closed: w.closed, one: w.tabsOf(1), listening: w.listening() };
}
{ // #1394: a navigation started while the close waited behind the one before it in its window: never removed.
  const w = world({ 1: [{ id: 1 }, { id: 2 }, { id: 3 }] });
  let release;
  w.hold.set(1, new Promise(resolve => (release = resolve)));
  const close = tabCloser(w.tabs);
  const first = close(1, page(1));
  await pause(20);
  const second = close(2, page(2));
  await pause(20);
  w.startLoading(2);
  release();
  await first;
  const left = await second.then(() => "removed", e => String(e.message));
  out.loadingWhileQueued = { left, closed: w.closed, one: w.tabsOf(1), listening: w.listening() };
}
{ // #1394: alone in its window, a navigation starts right after the closer opened a new tab for it: the tab stays,
  // and the new tab goes again.
  const w = world({ 1: [{ id: 1 }] });
  w.afterCreate = () => w.startLoading(1);
  const left = await tabCloser(w.tabs)(1, page(1)).then(() => "removed", e => String(e.message));
  out.loadingAfterReplacement = { left, closed: w.closed, one: w.tabsOf(1) };
}
{ // #1433: a navigation started in the tab, its address not changed yet, reported before the close was asked (the
  // page set its address and asked in one script): the look finds the tab loading, and it is never removed.
  const w = world({ 1: [{ id: 1 }, { id: 3 }] });
  w.startLoading(1);
  await later(); // the event reached the background before the close did, with no close listening yet
  const left = await tabCloser(w.tabs)(1, page(1)).then(() => "removed", e => String(e.message));
  out.loadingBeforeAsked = { left, closed: w.closed, one: w.tabsOf(1), listening: w.listening() };
}
{ // #1433: a load that ended before the close was asked, with no new page (a 204): the tab closes.
  const w = world({ 1: [{ id: 1 }, { id: 3 }] });
  w.startLoading(1);
  w.stopLoading(1);
  await later();
  const answer = await tabCloser(w.tabs)(1, page(1));
  out.loadEndedBeforeAsked = { answer, closed: w.closed, one: w.tabsOf(1) };
}
{ // #1394: dragged within its tab strip as it was counted: looked at once more before it is removed.
  const w = world({ 1: [{ id: 1 }, { id: 3 }] });
  let looks = 0;
  w.asCounted = () => { if (++looks === 2) w.reorder(1); };
  const answer = await tabCloser(w.tabs)(1, page(1));
  out.reorderedAsCounted = { answer, looks: w.looks, closed: w.closed, one: w.tabsOf(1), listening: w.listening() };
}
{ // #1394: the engine reports the window changing as the new tab is counted to be closed again: it stays.
  const w = world({ 1: [{ id: 1 }] });
  w.afterCreate = () => w.navigate(1, "https://work.example/");
  let looks = 0;
  w.asCounted = () => { if (++looks === 3) w.reorder(1); }; // the third count is takeBack's
  const left = await tabCloser(w.tabs)(1, page(1)).then(() => "removed", e => String(e.message));
  out.changedAsTakenBack = { left, looks: w.looks, closed: w.closed, one: w.tabsOf(1) };
}
{ // #1394: a tab moved again as every count is taken: the close is refused, and the tab stays.
  const w = world({ 1: [{ id: 1 }, { id: 3 }] });
  w.asCounted = () => w.reorder(1);
  const answer = await tabCloser(w.tabs)(1, page(1)).then(String, e => String(e.message));
  out.keptChanging = { answer, looks: w.looks, closed: w.closed, one: w.tabsOf(1), listening: w.listening() };
}
console.log(JSON.stringify(out));
"""


@requires_node
class TabCloserTest(unittest.TestCase):
    """#741: two Shell pages closing at once, from their own documents, could each count the other and close their
    window. The background now decides every close, one at a time per window (lib/tab-closer.js)."""

    @classmethod
    def setUpClass(cls):
        module = str(SHELL / "lib" / "tab-closer.js")
        done = subprocess.run(["node", "--input-type=module", "-e", TAB_CLOSER, module],
                              capture_output=True, text=True, timeout=60, check=True)  # fmt: skip
        cls.out = json.loads(done.stdout)

    def test_the_fake_shows_the_race_the_pages_had(self):
        # Without this, the next test could pass on a fake that never interleaves.
        self.assertEqual(self.out["perDocument"], {"closed": [1], "tabs": None})

    def test_two_pages_closing_at_once_leave_their_window_on_a_new_tab(self):
        self.assertEqual(self.out["together"], {"answers": [True, True], "closed": [], "tabs": ["new"]})
        self.assertEqual(self.out["three"], {"closed": [], "one": ["new"], "two": [5]})

    def test_only_visible_tabs_count(self):
        self.assertEqual(self.out["hidden"], {"closed": [], "tabs": [2, "new"]})

    def test_a_failed_close_is_reported_and_does_not_block_the_window(self):
        self.assertEqual(
            self.out["failed"],
            {"first": "rejected", "reason": "the engine refused", "second": True, "closed": [], "tabs": [1]},
        )

    def test_a_pending_removal_holds_its_window_until_it_is_done_and_no_other(self):
        held = self.out["held"]
        # While tab 1's removal is pending, tab 2 waits (however long), and window 2 does not.
        self.assertEqual(held["whileHeld"], {"order": ["other window"], "one": [1, 2]})
        self.assertEqual(held["order"], ["other window", "held", "same window"])
        # Tab 2 counted after tab 1 went: window 1 stays, on a new tab.
        self.assertEqual(held["closed"], [])
        self.assertEqual(held["one"], ["new"])
        self.assertEqual(held["two"], [5])

    def test_a_tab_moved_while_it_waited_is_counted_where_it_is(self):
        self.assertEqual(self.out["moved"], {"closed": [], "one": [3], "two": [9, "new"]})

    def test_a_tab_moved_while_it_was_counted_is_counted_again_where_it_is(self):
        self.assertEqual(self.out["movedWhileCounted"], {"closed": [], "one": [3], "two": [9, "new"]})

    def test_the_other_tab_closed_while_it_was_counted_is_counted_again(self):
        self.assertEqual(self.out["otherClosedWhileCounted"], {"answer": True, "closed": [], "one": ["new"]})

    def test_a_tab_navigated_as_it_was_counted_opens_nothing(self):
        left = "the page that asked left its tab"
        self.assertEqual(self.out["navigatedWhileCounted"], {"left": left, "closed": [], "one": [1]})

    def test_a_tab_dragged_out_alone_while_it_was_counted_is_closed_where_it_went(self):
        self.assertEqual(self.out["movedOutAlone"], {"answer": "true", "closed": [1], "two": [9, "new"]})

    def test_a_tab_that_left_the_page_is_never_removed(self):
        self.assertEqual(self.out["navigated"], {"left": "the page that asked left its tab", "closed": [], "one": [2, 3]})

    def test_a_tab_dragged_between_its_read_and_the_count_does_not_close_the_window_it_went_to(self):
        # #774: the tab and its window's tabs are read in one look, so the count includes where the tab is.
        expected = {"answer": "true", "closed": [], "one": [3], "two": [9, "new"]}
        self.assertEqual(self.out["draggedAsCounted"], expected)

    def test_a_tab_navigated_between_its_read_and_the_count_is_never_removed(self):
        left = "the page that asked left its tab"
        self.assertEqual(self.out["navigatedAsCounted"], {"left": left, "closed": [], "one": [1, 3]})

    def test_a_new_tab_opened_for_a_tab_that_then_left_the_page_is_closed_again(self):
        left = "the page that asked left its tab"
        self.assertEqual(self.out["navigatedAfterReplacement"], {"left": left, "closed": [], "one": [1]})

    def test_new_tabs_the_person_closes_do_not_make_the_close_fail(self):
        # #774: each new tab is looked at after it opens; the close ends on the third, with the window kept.
        self.assertEqual(self.out["replacementsClosed"], {"answer": "true", "opened": 3, "closed": [], "one": ["new"]})

    def test_a_new_tab_stays_once_the_removal_was_sent(self):
        expected = {"answer": "the engine refused", "closed": [], "one": [1, "new"]}
        self.assertEqual(self.out["refusedAfterReplacement"], expected)

    def test_a_tab_whose_navigation_has_started_is_never_removed(self):
        # #1394: the engine reports the load before the address changes, which no count can see yet.
        left = "the page that asked left its tab"
        self.assertEqual(self.out["loadingAsCounted"], {"left": left, "closed": [], "one": [1, 3], "listening": 0})
        self.assertEqual(self.out["loadingWhileQueued"], {"left": left, "closed": [], "one": [2, 3], "listening": 0})
        self.assertEqual(self.out["loadingAfterReplacement"], {"left": left, "closed": [], "one": [1]})

    def test_a_tab_already_loading_when_its_close_is_asked_is_never_removed(self):
        # #1433: on the engine, a page that sets its address and asks to close in one script starts the load before
        # its message reaches the background, so the engine reports the load before the close listens: the look
        # finds the tab loading. A load that ended before the close (no new page) does not keep the tab.
        left = "the page that asked left its tab"
        self.assertEqual(self.out["loadingBeforeAsked"], {"left": left, "closed": [], "one": [1, 3], "listening": 0})
        self.assertEqual(self.out["loadEndedBeforeAsked"], {"answer": True, "closed": [], "one": [3]})

    def test_a_tab_moved_as_it_was_counted_is_counted_again_before_it_is_removed(self):
        # #1394: two counts to decide, and one more because the engine reported the move before the second answer.
        expected = {"answer": True, "looks": 3, "closed": [], "one": [3], "listening": 0}
        self.assertEqual(self.out["reorderedAsCounted"], expected)

    def test_a_new_tab_is_left_open_when_the_window_changed_as_it_was_counted(self):
        # #1394: the takeBack count (the third) came with a reported change, so the new tab is not closed again.
        left = "the page that asked left its tab"
        expected = {"left": left, "looks": 3, "closed": [], "one": [1, "new"]}
        self.assertEqual(self.out["changedAsTakenBack"], expected)

    def test_a_window_that_keeps_changing_refuses_the_close(self):
        # #1394: two counts, then three more after reported changes (AGAIN), then refused with the tab kept.
        expected = {
            "answer": "the window kept changing while the tab closed",
            "looks": 5,
            "closed": [],
            "one": [1, 3],
            "listening": 0,
        }
        self.assertEqual(self.out["keptChanging"], expected)


class PasswordsTest(unittest.TestCase):
    """Flows B and D: pinned providers, and a content script that never reads what is typed."""

    def test_provider_data_matches_the_pins(self):
        data = make_shell.providers()["providers"]
        lock = {
            e["key"]: e
            for e in json.loads((ROOT / "browser" / "distribution" / "extensions.lock.json").read_text())["extensions"]
        }
        config = json.loads((ROOT / "browser" / "config" / "providers.json").read_text())["providers"]
        self.assertEqual(set(data), set(config))
        for key, provider in data.items():
            with self.subTest(provider=key):
                ext_key = config[key]["extension"]
                if ext_key is None:
                    self.assertIsNone(provider["extension"])
                    continue
                self.assertEqual(provider["extension"]["sha256"], lock[ext_key]["sha256"])
                self.assertEqual(provider["extension"]["version"], lock[ext_key]["version"])
                # The ID the Shell passes to the engine's install (#1556).
                self.assertEqual(provider["extension"]["id"], lock[ext_key]["id"])
                self.assertTrue(provider["extension"]["id"])
                self.assertTrue(provider["extension"]["url"].startswith("https://addons.mozilla.org/"))
                self.assertEqual(provider["prefs"]["signon.rememberSignons"], False)

    def test_the_install_passes_the_locks_hash_version_and_id_to_the_engine(self):
        """#1556: the engine refuses a file whose SHA-256, version or add-on ID is not the lock's before it installs
        anything, and only with each passed to getInstallForURL; a refused install is reported as install-failed."""
        source = module_text("NulavioPasswords.sys.mjs")
        call = source[source.index("lazy.AddonManager.getInstallForURL(pinned.url, {") :]
        call = call[: call.index("});")]
        for option in ("hash: `sha256:${pinned.sha256}`,", "id: pinned.id,", "version: pinned.version,"):
            with self.subTest(option=option):
                self.assertIn(option, call)
        after = source[source.index("addon = await install.install().catch(() => null);") :]
        after = after[: after.index("if (!addon.isActive)")]
        self.assertEqual(after.count('fail("install-failed");'), 2, after)
        self.assertLess(after.index("if (!addon) {"), after.index("if (addon.id !== pinned.id) {"))

    def test_new_tab_knows_every_provider(self):
        """The new tab's password status names each external provider (review of #478: it had no 1Password)."""
        config = json.loads((ROOT / "browser" / "config" / "providers.json").read_text())["providers"]
        lock = {
            e["key"]: e["id"]
            for e in json.loads((ROOT / "browser" / "distribution" / "extensions.lock.json").read_text())["extensions"]
        }
        expected = {lock[p["extension"]] for p in config.values() if p["extension"]}
        newtab = (SHELL / "newtab" / "newtab.js").read_text(encoding="utf-8")
        block = newtab[newtab.index("const PROVIDERS = [") : newtab.index("];", newtab.index("const PROVIDERS = ["))]
        self.assertEqual(set(re.findall(r'\["([^"]+)", "', block)), expected)

    def test_lookalike_check_reads_nothing_from_pages(self):
        child = module_text("NulavioLookalikeChild.sys.mjs")
        code = re.sub(r"//.*", "", child.rsplit("*/", 1)[1])  # without the comments
        page_reads = (".value", "innerText", "textContent", "location", "form", "fetch(", ".key", ".code", ".which", ".data")
        for forbidden in (*page_reads, "clipboard"):
            self.assertNotIn(forbidden, code)
        # Of the document, only whether the person has just interacted with it (the engine's transient user activation).
        self.assertEqual(re.findall(r"document\b\.?\w*", code), ["document.hasValidTransientUserGestureActivation"])
        self.assertEqual(code.count("sendQuery("), 1)
        self.assertNotIn("sendAsyncMessage(", code)
        parent = module_text("NulavioLookalikeParent.sys.mjs")
        # The addresses come from the engine: each document's own address, or its principal's site.
        code = re.sub(r"//.*", "", parent.rsplit("*/", 1)[1])
        self.assertEqual(set(re.findall(r"global\??\.(document\w+)", code)), {"documentURI", "documentPrincipal"})
        self.assertIn("for (let global = this.manager; global; global = global.browsingContext?.parentWindowContext)", code)
        self.assertNotIn("message.data", parent)
        self.assertNotIn("content_scripts", make_shell.manifest())

    def test_lookalike_check_runs_in_every_frame_of_a_web_page(self):
        """The child runs in the tab's page and in its frames, for the documents that have a site or take one from
        the page that made them; never in an extension's page or a browser page."""
        source = module_text("NulavioPasswords.sys.mjs")
        options = source[source.index('registerWindowActor("NulavioLookalike"') :]
        options = options[: options.index("});")]
        matches = json.loads(re.search(r"matches: (\[[^\]]*\])", options).group(1))
        self.assertEqual(matches, ["http://*/*", "https://*/*", "about:blank", "about:srcdoc", "blob:*", "data:*"])
        self.assertIn("allFrames: true,", options)
        # Only an actor that exists hears pageshow (a document shown again); none is made for it.
        self.assertIn("pageshow: { createActor: false }", options)
        self.assertIn('messageManagerGroups: ["browsers"],', options)
        self.assertNotIn("moz-extension", "".join(matches))

    def test_the_warning_page_names_only_what_the_module_finds(self):
        """The look-alike warning is opened with the site's address only, and a flag with no address when the field
        was in a frame; the passwords module finds the saved site it imitates again from its origin, and "continue"
        passes the pair the page shows, which the module remembers only if it still finds that same pair (#762); a
        refusal keeps the page. "Continue" goes to that address or back in the tab's history, never to an address of
        its own."""
        parent = module_text("NulavioLookalikeParent.sys.mjs")
        self.assertIn("new URLSearchParams({ url })", parent)
        self.assertEqual(re.findall(r'query\.set\(("\w+", "\w+")\)', parent), ['"in", "frame"'])
        page = (SHELL / "passwords" / "lookalike.js").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r'params\.get\("(\w+)"\)', page), ["url"])
        self.assertEqual(re.findall(r'params\.has\("(\w+)"\)', page), ["in"])
        # The module needs only the host: the origin stays under the experiment API's length limit.
        self.assertIn('const origin = url ? `${url.origin}/` : "";', page)
        self.assertIn("browser.nulavioPasswords.check(origin)", page)
        self.assertIn("browser.nulavioPasswords.dismiss(origin, site, similar, back)", page)
        # Only a saved choice goes on: an answer of { dismissed: false } is a refusal, as a thrown error is.
        refused = page.index("if (answer?.dismissed !== true) {")
        self.assertLess(refused, page.index("history.back()"))
        self.assertIn('announce(t("lookalikeDismissFailed"), "error");\n      return;', page[refused:])
        # Back only when the engine's session history has an entry before the warning; the module checks it again.
        self.assertIn("await browser.nulavioPasswords.canGoBack()", page)
        self.assertNotIn("history.length", page)
        self.assertEqual(re.findall(r"location\.replace\(([^)]*)\)", page), ["`https://${similar}/`", "url.href"])
        self.assertEqual(page.count("history.back()"), 1)
        # One title whether or not the module finds a pair: another extension reads a tab's title.
        self.assertNotIn("document.title", page)
        # What "continue" keeps (in the profile, or in a private window in memory only) is written once the module
        # answers, never before: the reason is hidden, with no text of its own, while the page waits (#652).
        html = (SHELL / "passwords" / "lookalike.html").read_text(encoding="utf-8")
        self.assertIn('<li id="why-continue" hidden></li>', html)
        shown = page.index('why.textContent = t(inPrivate ? "lookalikeWhy3Private" : "lookalikeWhy3");')
        self.assertGreater(page.index("button.hidden = note.hidden = why.hidden = !onward;"), shown)
        schema = json.loads((SHELL / "experiments" / "passwords" / "schema.json").read_text(encoding="utf-8"))[0]
        params = {f["name"]: [p["name"] for p in f["parameters"]] for f in schema["functions"]}
        self.assertEqual(params["dismiss"], ["url", "site", "similar", "back"])
        self.assertEqual((params["check"], params["canGoBack"]), (["url"], []))

    def test_the_warning_says_you_can_continue_only_when_continue_is_offered(self):
        """#862: the third reason under "Why am I seeing this?" says, in both languages, that the person can continue.
        It is hidden with the button and its note: at load when there is no page to go back to, and when "continue"
        fails with `no-way-back`. Other failures keep all three, since the button is offered again."""
        page = (SHELL / "passwords" / "lookalike.js").read_text(encoding="utf-8")
        for locale in ("en", "pt_BR"):
            messages = json.loads((SHELL / "_locales" / locale / "messages.json").read_text(encoding="utf-8"))
            for key in ("lookalikeWhy3", "lookalikeWhy3Private"):
                with self.subTest(locale=locale, key=key):
                    self.assertIn("continu", messages[key]["message"].lower())
                    self.assertIn(f'"{key}"', page)
        self.assertEqual(
            re.findall(r"^\s*(button\.hidden = [^;]+);$", page, re.M),
            [
                "button.hidden = note.hidden = why.hidden = !onward",
                'button.hidden = note.hidden = why.hidden = e?.message === "no-way-back"',
            ],
        )
        self.assertNotIn("why.hidden = false", page)


@requires_node
class LookalikeContinueFocusTest(unittest.TestCase):
    """#836: "Continue" on the look-alike warning, pressed from the keyboard, when the choice cannot be saved. The page
    runs under Node on a stand-in document that drops the focus off a button that becomes disabled or hidden, as the
    HTML focus rules say (tests/lib/lookalike_page_driver.mjs); the real engine runs the page in
    tests/integration/test_passwords.py."""

    @classmethod
    def setUpClass(cls):
        driver = ROOT / "tests" / "lib" / "lookalike_page_driver.mjs"
        with tempfile.TemporaryDirectory() as tmp:
            # A copy in a package that says its files are ES modules, as test_assistant's shell_package does: a node
            # without module syntax detection (before 22.7 and 20.19) would read the page's `.js` files as CommonJS.
            root = Path(tmp)
            (root / "package.json").write_text('{"type": "module"}\n')
            for part in ("passwords", "lib"):
                shutil.copytree(SHELL / part, root / part)
            (root / "modules").mkdir()
            shutil.copy2(SHELL / "modules" / "NulavioAvatars.sys.mjs", root / "modules")  # ui.js imports it
            page = root / "passwords" / "lookalike.js"
            done = subprocess.run(["node", str(driver), str(page)], capture_output=True, text=True, timeout=60, check=True)
        cls.out = json.loads(done.stdout)

    def test_the_focus_stays_on_continue_after_a_failed_save(self):
        """Both failures the issue names: the save throws, and the module answers that nothing was remembered."""
        for name in ("thrown", "refused"):
            with self.subTest(name):
                case = self.out[name]
                self.assertEqual(case["before"], "continue")
                self.assertEqual(case["pending"]["focused"], "continue", "the focus left Continue while it saved")
                after = case["after"]
                self.assertEqual((after["focused"], after["hidden"]), ("continue", False), case)
                self.assertEqual((after["level"], after["went"]), ("error", None), "the failure is said, the site not opened")

    def test_a_second_press_while_the_save_is_pending_does_nothing(self):
        for name in ("thrown", "refused", "no_way_back"):
            with self.subTest(name):
                case = self.out[name]
                self.assertEqual(case["pending"]["calls"], 1, case)
                self.assertEqual(case["after"]["calls"], 1, case)

    def test_the_pending_state_is_aria_disabled_and_the_button_never_disabled(self):
        for name in ("thrown", "refused", "no_way_back"):
            with self.subTest(name):
                case = self.out[name]
                self.assertEqual(case["pending"]["aria"], "true", "assistive technology hears the save is pending")
                self.assertIsNone(case["after"]["aria"], "offered again after the failure")
                self.assertFalse(case["after"]["everDisabled"], "a disabled button loses the keyboard focus")

    def test_continue_works_again_after_a_failed_save(self):
        for name in ("thrown", "refused"):
            with self.subTest(name):
                self.assertEqual(self.out[name]["again"], {"calls": 2, "went": "https://paypa1.example/login"})

    def test_with_no_way_back_the_focus_goes_to_the_real_site(self):
        """`no-way-back` hides Continue: the focus it had goes to the one way left, the real site's button."""
        case = self.out["no_way_back"]["after"]
        self.assertEqual((case["hidden"], case["focused"], case["level"]), (True, "go-real", "error"), case)
        self.assertEqual(self.out["no_way_back"]["again"], {"calls": 1, "went": None})

    def test_a_failure_does_not_take_the_focus_from_where_the_person_moved_it(self):
        case = self.out["tabbed_away"]["after"]
        self.assertEqual((case["focused"], case["level"]), ("go-real", "error"), case)

    def test_continue_works_on_a_page_shown_again_from_the_back_forward_cache(self):
        """#1281: after a saved choice the page goes on with Continue still pending. Shown again from the
        back/forward cache (Back, or Forward after going back to the tab's page), Continue is offered again and a
        press saves the choice again."""
        for name, went in (("restored", "https://paypa1.example/login"), ("restored_frame", "back")):
            with self.subTest(name):
                case = self.out[name]
                self.assertEqual(case["gone"], {"calls": 1, "aria": "true", "went": went}, case)
                self.assertEqual(case["goingOn"], {"calls": 1}, "a press while the page goes on does nothing")
                self.assertEqual(case["shown"], {"aria": None, "hidden": False}, "pending after the page came back")
                self.assertEqual(case["pressed"], {"calls": 2, "aria": "true"}, case)
                self.assertEqual(case["went"], went, case)

    def test_only_a_show_from_the_cache_ends_a_pending_press_and_its_late_answer_is_dropped(self):
        case = self.out["shown_while_saving"]
        self.assertEqual(case["fresh"], {"calls": 1, "aria": "true"}, "a pageshow that is not from the cache")
        self.assertIsNone(case["restoredAria"], case)
        self.assertEqual(case["late"], {"went": None, "aria": None, "level": None}, "the late answer went on or spoke")
        self.assertEqual(case["again"], {"calls": 2, "aria": "true"}, case)
        self.assertEqual(case["went"], "https://paypa1.example/login", case)

    def test_a_late_failure_of_a_press_dropped_by_the_cache_leaves_the_new_press_pending(self):
        """The first press's save fails (`no-way-back`) after the page came back and Continue was pressed again: the
        failure neither ends the new press, hides Continue nor speaks; the new press's answer goes on."""
        case = self.out["failed_after_restore"]
        late = {"calls": 2, "aria": "true", "hidden": False, "level": None, "went": None}
        self.assertEqual(case["late"], late, "the late failure ended the press in flight")
        self.assertEqual(case["went"], "https://paypa1.example/login", case)


class PendingButtonLookTest(unittest.TestCase):
    """#1281: a button that is aria-disabled while its press is handled (the look-alike warning's Continue, the new
    tab's layout card) is never disabled (#836: the focus stays on it), so `:disabled` does not draw it: it has a
    pending look of its own, without the hover and pressed overlays, and GrayText in forced colours."""

    @classmethod
    def setUpClass(cls):
        shared = SHELL / "shared"
        cls.components = (shared / "components.css").read_text(encoding="utf-8")
        cls.accessibility = (shared / "accessibility.css").read_text(encoding="utf-8")

    def test_a_pending_button_is_dimmed_with_a_busy_cursor(self):
        rule = re.search(r'^\.button\[aria-disabled="true"\] \{([^}]*)\}', self.components, re.M)
        self.assertIsNotNone(rule, "no pending look in components.css")
        self.assertIn("cursor: progress;", rule.group(1))
        self.assertIn("box-shadow: none;", rule.group(1))
        self.assertNotIn("opacity", rule.group(1), "the dimming would fade the focus ring too")
        dimmed = re.search(r'^\.button\[aria-disabled="true"\]:not\(:focus-visible\) \{([^}]*)\}', self.components, re.M)
        self.assertIsNotNone(dimmed, "a pending button without the focus ring is not dimmed")
        self.assertIn("opacity: var(--nv-state-disabledOpacity);", dimmed.group(1))

    def test_a_pending_button_with_the_focus_ring_keeps_it_at_full_contrast_and_dashed(self):
        """The disabled opacity (0.45) would take the light theme's focus ring to 1.95:1 on the surface, below 3:1."""
        layer = self.accessibility.index("@layer nv-accessibility {")
        rule = self.accessibility.index('.button[aria-disabled="true"]:focus-visible { outline-style: dashed; }')
        self.assertLess(layer, rule)

    def test_hover_and_press_overlays_skip_a_pending_button(self):
        for state in ("hover", "active"):
            with self.subTest(state):
                self.assertIn(f'.button:{state}:not(:disabled, [aria-disabled="true"]) {{', self.components)
                self.assertNotIn(f".button:{state}:not(:disabled) {{", self.components)
        self.assertIn('.button--link:hover:not(:disabled, [aria-disabled="true"]) {', self.components)

    def test_forced_colours_draw_a_pending_button_as_disabled(self):
        forced = self.accessibility[self.accessibility.index("@media (forced-colors: active) {") :]
        rule = re.search(r'^\s*([^{}]*\.button\[aria-disabled="true"\][^{}]*)\{([^}]*)\}', forced, re.M)
        self.assertIsNotNone(rule, "no forced-colours rule for a pending button")
        self.assertIn("color: GrayText;", rule.group(2))
        self.assertIn("opacity: 1;", rule.group(2))


def run_unlock_page_driver() -> dict:
    """The unlock page under Node on a stand-in document (tests/lib/vault_unlock_page_driver.mjs): every case's result."""
    driver = ROOT / "tests" / "lib" / "vault_unlock_page_driver.mjs"
    with tempfile.TemporaryDirectory() as tmp:
        # A copy in a package that says its files are ES modules, as LookalikeContinueFocusTest's is.
        root = Path(tmp)
        (root / "package.json").write_text('{"type": "module"}\n')
        for part in ("vault", "lib"):
            shutil.copytree(SHELL / part, root / part)
        (root / "modules").mkdir()
        shutil.copy2(SHELL / "modules" / "NulavioAvatars.sys.mjs", root / "modules")  # ui.js imports it
        page = root / "vault" / "unlock.js"
        done = subprocess.run(["node", str(driver), str(page)], capture_output=True, text=True, timeout=60, check=True)
    return json.loads(done.stdout)


@requires_node
class VaultUnlockPhoneStartTest(unittest.TestCase):
    """#844: "Use phone" on a locked profile's unlock page, pressed again while the first start is pending. Each start
    begins a helper whose request replaces the earlier one's, so the page showed whichever answer came last, maybe a
    QR already replaced. Run under Node on a stand-in document (tests/lib/vault_unlock_page_driver.mjs); the real
    engine runs the page in tests/integration/test_vault_ui.py."""

    @classmethod
    def setUpClass(cls):
        cls.out = run_unlock_page_driver()

    def test_a_second_press_while_a_start_is_pending_starts_nothing(self):
        case = self.out["double_click"]
        self.assertEqual(case["starts"], 1, case)
        self.assertEqual(case["pending"], {"aria": "true", "disabled": False, "focused": True}, "pending, the focus kept")
        self.assertEqual((case["qr"], case["panel"], case["timers"]), (["code-1"], True, 1), case)
        self.assertEqual(case["polled"], ["s1"], "the page polls the session whose QR it shows")
        self.assertIsNone(case["aria"], "usable again once the start answered")

    def test_a_failed_start_leaves_the_button_usable(self):
        case = self.out["failed_then_again"]
        self.assertEqual(case["failed"], {"aria": None, "level": "error"})
        self.assertEqual((case["starts"], case["qr"], case["timers"]), (2, ["code-2"], 1), case)


@requires_node
class VaultUnlockRefusedAfterUnlockTest(unittest.TestCase):
    """#1389: after a right password or the phone's approval, the window that follows was refused (routing's openIn,
    switchTo(): a refusal at the staging path, "migrating", an agent's window...). The page said only the refusal, as
    if the unlock had failed, and kept the fields for a secret of a profile now unlocked. The Vault answers that refusal
    now (`refused`), and the page says the profile is unlocked, then why its window was not opened; it reads the profile
    again, so the fields go, its Open button is there, and the recovery guide is offered for the staging path's codes.
    Run under Node on a stand-in document (tests/lib/vault_unlock_page_driver.mjs)."""

    GUIDED = ("staging_refused", "staging_unproven", "profile_folder_refused", "staging_mounted_inside", "phone_staging_unproven")

    @classmethod
    def setUpClass(cls):
        cls.cases = run_unlock_page_driver()["after_unlock"]

    def test_the_page_says_the_profile_is_unlocked_and_why_its_window_was_not_opened(self):
        for name, code in (
            ("staging_refused", "staging_refused"),
            ("staging_unproven", "staging_unproven"),
            ("profile_folder_refused", "profile_folder_refused"),
            ("staging_mounted_inside", "staging_mounted_inside"),  # #1493: the guide offered for it too
            ("migrating", "migrating"),
            ("agent_window", "agent_window"),
            ("phone_staging_unproven", "staging_unproven"),
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["status"], f"vaultUnlockedNotOpened Cofre err_{code}", case)
                self.assertEqual((case["state"], case["level"]), ("error", "error"), case)
                # Shown as unlocked: no field for a secret, none marked as refused, its Open button.
                self.assertEqual(case["headline"], "vaultNotLockedHeadline Cofre", case)
                self.assertEqual((case["forms"], case["invalid"]), ([], []), case)
                self.assertEqual(case["alternatives"], ["vaultOpenProfile Cofre"], case)
                self.assertEqual(case["guide"], name in self.GUIDED, case)
                # Not "already open or not protected"; the secret that worked is not kept; the keyboard is on "Open".
                self.assertEqual((case["explain"], case["values"]), ("", []), case)
                self.assertEqual(case["focused"], "vaultOpenProfile Cofre", case)

    def test_what_the_unlock_settled_is_still_said(self):
        self.assertEqual(
            self.cases["settled"]["status"], "vaultUnlockedNotOpened Cofre err_migrating vaultRecoveryUndone err_not_recorded"
        )
        phone = self.cases["phone_migrating"]["status"]
        self.assertEqual(phone, "vaultUnlockedNotOpened Cofre err_migrating vaultRecoveryFinished")

    def test_a_refusal_with_no_words_of_its_own_does_not_say_nothing_was_changed(self):
        """Review of #1389: the generic message ("Something went wrong. Nothing was changed.") after "is unlocked" said
        the opposite of the unlock that had just changed the profile's state. A refusal with no words of its own (an
        uncoded error, which the Vault answers as "unexpected", or a code the Shell has no message for) is said as the
        window's failure instead."""
        for name in ("unexpected", "no_words", "phone_unexpected"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["status"], "vaultUnlockedNotOpened Cofre vaultNotOpenedUnexpected", case)
                self.assertNotIn("err_unexpected", case["status"], case)
                self.assertEqual((case["state"], case["level"]), ("error", "error"), case)
                self.assertEqual((case["headline"], case["forms"]), ("vaultNotLockedHeadline Cofre", []), case)
                self.assertEqual(case["alternatives"], ["vaultOpenProfile Cofre"], case)
                self.assertFalse(case["guide"], case)

    def test_a_profile_that_reads_as_locked_again_is_not_said_to_be_unlocked(self):
        case = self.cases["relocked"]
        self.assertEqual((case["status"], case["headline"]), ("err_migrating", "vaultLockedHeadline"), case)
        self.assertEqual(case["forms"], ["password-form"], case)
        case = self.cases["gone"]
        self.assertEqual((case["status"], case["headline"], case["forms"]), ("vaultGone", "vaultGoneHeadline", []), case)

    def test_a_profile_that_cannot_be_read_again_is_not_said_to_be_unlocked(self):
        """Review of #1389: when the profile's `status` failed after the window was refused (the same entry at the
        staging path, which a lock request can go on past while it closes the profile), the page drew it as not locked,
        with its Open button and words that it is unlocked, a state the engine did not report. It now says what is
        true: the unlock went through, the window was refused (in the refusal's own words, with the recovery guide for
        the staging path's codes), and the profile could not be read again; it offers to read it again, not "Open"."""
        for name, lead, code, guided in (
            ("status_refused", "vaultUnlockedNotReadAgain Cofre", "err_staging_refused", True),
            ("phone_status_refused", "vaultUnlockedNotReadAgain Cofre", "err_staging_unproven", True),
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["status"], f"{lead} {code}", case)
                self.assertNotIn("vaultUnlockedNotOpened", case["status"], case)
                self.assertEqual((case["state"], case["level"]), ("error", "error"), case)
                self.assertEqual((case["headline"], case["explain"]), ("vaultUnreadHeadline", ""), case)
                self.assertEqual((case["forms"], case["invalid"], case["values"]), ([], [], []), case)
                self.assertEqual(case["alternatives"], ["vaultReadAgain"], case)
                self.assertNotIn("vaultOpenProfile Cofre", case["alternatives"], case)
                self.assertEqual(case["guide"], guided, case)
                self.assertEqual(case["focused"], "vaultReadAgain", case)

    def test_reading_again_shows_what_the_profile_reads_as_then(self):
        for name in ("again_unlocked", "again_locked", "again_refused", "again_gone"):
            with self.subTest(name):
                before = self.cases[name]["before"]
                self.assertEqual(before["alternatives"], ["vaultReadAgain"], before)
                self.assertEqual(before["reads"], 2, before)
                self.assertEqual(self.cases[name]["after"]["reads"], 3, self.cases[name])
                self.assertEqual(self.cases[name]["after"]["switches"], 0, self.cases[name])
        after = self.cases["again_unlocked"]["after"]
        self.assertEqual(after["status"], "vaultUnlockedNotOpened Cofre err_staging_refused", after)
        self.assertEqual((after["headline"], after["forms"]), ("vaultNotLockedHeadline Cofre", []), after)
        self.assertEqual((after["alternatives"], after["guide"]), (["vaultOpenProfile Cofre"], True), after)
        after = self.cases["again_locked"]["after"]
        self.assertEqual((after["status"], after["headline"]), ("err_staging_refused", "vaultLockedHeadline"), after)
        self.assertEqual(after["forms"], ["password-form"], after)
        after = self.cases["again_refused"]["after"]
        self.assertEqual(after["status"], "vaultUnlockedNotReadAgain Cofre err_staging_refused", after)
        self.assertEqual((after["headline"], after["forms"]), ("vaultUnreadHeadline", []), after)
        self.assertEqual((after["alternatives"], after["focused"]), (["vaultReadAgain"], "vaultReadAgain"), after)
        after = self.cases["again_gone"]["after"]
        self.assertEqual((after["status"], after["headline"], after["forms"]), ("vaultGone", "vaultGoneHeadline", []), after)

    def test_an_opened_window_and_a_failed_unlock_are_said_as_before(self):
        for name in ("opened", "phone_opened"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["state"], case["status"], case["level"]), ("unlocked", "vaultUnlocked Cofre", "ok"), case)
        case = self.cases["wrong_secret"]
        shown = (case["status"], case["invalid"], case["forms"])
        self.assertEqual(shown, ("vaultWrongPassword", ["password"], ["password-form"]), case)

    def test_its_words_exist_in_both_languages(self):
        for name in ("en", "pt_BR"):
            with self.subTest(locale=name):
                entry = locale(name)["vaultUnlockedNotOpened"]
                self.assertEqual(set(entry["placeholders"]), {"profile"})
                self.assertIn("$PROFILE$", entry["message"])
                # Its words for a refusal that has none of its own: not the generic "Nothing was changed".
                words = locale(name)["vaultNotOpenedUnexpected"]
                self.assertNotIn("placeholders", words)
                self.assertNotEqual(words["message"], locale(name)["err_unexpected"]["message"])
                # When the profile could not be read again: not "is unlocked", and a button that reads it again.
                entry = locale(name)["vaultUnlockedNotReadAgain"]
                self.assertEqual(set(entry["placeholders"]), {"profile"})
                self.assertIn("$PROFILE$", entry["message"])
                self.assertNotEqual(entry["message"], locale(name)["vaultUnlockedNotOpened"]["message"])
                self.assertNotIn("placeholders", locale(name)["vaultReadAgain"])


@requires_node
class VaultUnlockOpenButtonTest(unittest.TestCase):
    """#1169: the unlock page the engine's menus open is bound to the directory whose lock they read, with no link too
    (#1130), and its "Open" for a profile that reads as not locked switched by id alone, so a profile that got the id
    between the page drawing and the click was started or brought forward. "Open" passes the directory now, switchTo()
    refuses another profile with the id as "not-found" (tests/unit/test_routing_open_in.py runs the module), and the
    page reads itself again and says the profile is gone, with nothing left to press. Run under Node on a stand-in
    document (tests/lib/vault_unlock_page_driver.mjs)."""

    @classmethod
    def setUpClass(cls):
        cls.cases = run_unlock_page_driver()["open_button"]

    def test_open_passes_the_directory_the_page_is_bound_to(self):
        for name in ("bound", "bound_gone"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["before"], "vaultOpenProfile Cofre", case)
                self.assertEqual(case["switched"], [[3, "/profiles/three"]], case)
                self.assertEqual(case["statusArgs"][0], [3, "/profiles/three"], case)

    def test_a_profile_that_got_the_id_since_is_shown_as_gone(self):
        case = self.cases["bound_gone"]
        self.assertEqual((case["status"], case["headline"], case["level"]), ("vaultGone", "vaultGoneHeadline", "error"), case)
        self.assertEqual((case["alternatives"], case["forms"]), ([], []), case)
        self.assertEqual(case["reads"], 2, case)  # read again, bound to the same directory
        self.assertEqual(case["statusArgs"][1], [3, "/profiles/three"], case)

    def test_a_page_with_no_directory_opens_by_id_as_before(self):
        """Only while no read has named a directory: the stand-in's read here names none."""
        case = self.cases["unbound"]
        self.assertEqual(case["switched"], [[3, None]], case)
        self.assertEqual(case["headline"], "vaultNotLockedHeadline Cofre", case)
        self.assertEqual(case["alternatives"], ["vaultOpenProfile Cofre"], case)

    def test_a_bare_id_binds_the_page_to_the_directory_its_first_read_found(self):
        """#1169 review: the popup, Settings and a new profile open the page with a bare `p`. Its first `status` is asked
        by id alone; the page then binds itself to the directory that read found, so "Open" passes it, and a profile that
        got the id since is shown as gone, with nothing left to press."""
        case = self.cases["first_read"]
        self.assertEqual(case["statusArgs"], [[3, None]], case)
        self.assertEqual(case["switched"], [[3, "/profiles/three"]], case)
        case = self.cases["first_read_gone"]
        self.assertEqual(case["statusArgs"], [[3, None], [3, "/profiles/three"]], case)
        self.assertEqual(case["switched"], [[3, "/profiles/three"]], case)
        self.assertEqual((case["status"], case["headline"], case["level"]), ("vaultGone", "vaultGoneHeadline", "error"), case)
        self.assertEqual((case["alternatives"], case["forms"]), ([], []), case)


@requires_node
class VaultUnlockReplacedWhileUnlockingTest(unittest.TestCase):
    """#1169 review: on a page opened with a bare `p`, a profile deleted and its id given to a new profile at another
    directory while the helper unlocked (or the phone was asked) was refused by the Vault's window ("not-found"), and
    the page read the new profile again by id alone: it showed it as not locked, said "That way of unlocking is no longer
    there" (vaultMethodGone) and offered "Open" for it, which switched by id. Bound to the directory its first read
    found, the page sends that directory with the unlock, the phone's start and its window, reads again with it, and says
    the profile is gone, with nothing to press. Run under Node on a stand-in document."""

    @classmethod
    def setUpClass(cls):
        cls.cases = run_unlock_page_driver()["replaced_while_unlocking"]

    def test_the_unlock_and_the_phone_carry_the_directory_first_read(self):
        self.assertEqual(self.cases["typed"]["unlockArgs"], [[3, "password", "secret", None, "/profiles/three"]])
        phone = self.cases["phone"]
        self.assertEqual(phone["phoneStartArgs"], [[3, "unlock", {"path": "/profiles/three"}]], phone)
        self.assertEqual(phone["phoneOpenArgs"], [[3, None, "/profiles/three"]], phone)

    def test_the_page_says_the_profile_is_gone(self):
        for name in ("typed", "phone"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["statusArgs"], [[3, None], [3, "/profiles/three"]], case)
                shown = (case["status"], case["headline"], case["level"])
                self.assertEqual(shown, ("vaultGone", "vaultGoneHeadline", "error"), case)
                self.assertEqual((case["alternatives"], case["forms"], case["switches"]), ([], [], 0), case)


@requires_node
class RequestPageRemovedTest(unittest.TestCase):
    """#863: an open permission request page notices that the bridge removed its request (the call that asked
    ended) and shows it as expired, with no answer left to press. Run under Node against a stand-in document on a
    clock the driver moves (tests/lib/ai_request_page_driver.mjs); the real engine runs the page in
    tests/integration/test_ai_ui.py."""

    @classmethod
    def setUpClass(cls):
        driver = ROOT / "tests" / "lib" / "ai_request_page_driver.mjs"
        with tempfile.TemporaryDirectory() as tmp:
            # A copy in a package that says its files are ES modules, as LookalikeFocusTest's is.
            root = Path(tmp)
            (root / "package.json").write_text('{"type": "module"}\n')
            for part in ("ai", "lib"):
                shutil.copytree(SHELL / part, root / part)
            (root / "modules").mkdir()
            shutil.copy2(SHELL / "modules" / "NulavioAvatars.sys.mjs", root / "modules")  # ui.js imports it
            page = root / "ai" / "request.js"
            done = subprocess.run(["node", str(driver), str(page)], capture_output=True, text=True, timeout=60, check=True)
        cls.out = json.loads(done.stdout)

    def test_a_removed_request_turns_the_page_to_expired_without_a_click(self):
        case = self.out["removed"]
        self.assertEqual(case["asking"]["state"], "asking")
        for when in ("soon", "later"):
            with self.subTest(when):
                seen = case[when]
                self.assertEqual((seen["state"], seen["level"], seen["status"]), ("expired", "warn", "aiRequestExpired"), seen)
                self.assertEqual(seen["answers"], 0)
                self.assertTrue(seen["expiresHidden"] and seen["onlyIfHidden"], seen)
                for name, button in seen["buttons"].items():
                    self.assertEqual(button, {"hidden": True, "disabled": True}, name)

    def test_allow_is_not_armed_again_after_the_request_went(self):
        """Noticed before Allow's arming moment: the arming timer does not enable Allow afterwards."""
        later = self.out["removed"]["later"]
        self.assertTrue(later["buttons"]["once"]["disabled"] and later["buttons"]["session"]["disabled"], later)

    def test_a_request_that_stays_keeps_its_page_asking(self):
        case = self.out["kept"]
        self.assertEqual((case["state"], case["everExpired"]), ("asking", False), case)
        self.assertGreater(case["lookups"], 1, "the page looks again while it asks")
        self.assertEqual(case["buttons"]["once"], {"hidden": False, "disabled": False}, "Allow is armed after its moment")

    def test_an_answer_the_bridge_took_is_never_shown_as_expired(self):
        case = self.out["answered"]
        self.assertFalse(case["pending"]["everExpired"], case["pending"])
        self.assertEqual(case["after"]["state"], "answered")
        self.assertEqual(case["after"]["states"], ["asking", "answered"])

    def test_another_failure_of_the_look_keeps_the_page_asking(self):
        case = self.out["other_error"]
        self.assertEqual((case["failing"]["state"], case["failing"]["everExpired"]), ("asking", False), case)
        self.assertEqual(case["after"]["state"], "expired")


@requires_node
class RequestWatcherTest(unittest.TestCase):
    """#850, #863 and #838: the Shell's request watcher (NulavioAI.sys.mjs, its poll) opens no page for a request
    whose time has passed or that cannot be read, and removes its files; a request that ends between the watcher's
    listing and its claim leaves no marker and no page; one that ends before the claim gets no marker at all; one the
    bridge has not published yet is left alone. Run under Node against an in-memory request folder
    (tests/lib/ai_request_poll_driver.mjs)."""

    @classmethod
    def setUpClass(cls):
        driver = ROOT / "tests" / "lib" / "ai_request_poll_driver.mjs"
        module = (SHELL / "modules" / "NulavioAI.sys.mjs").as_uri()
        done = subprocess.run(["node", str(driver), module], capture_output=True, text=True, timeout=60, check=True)
        cls.out = json.loads(done.stdout)

    def test_an_expired_request_left_behind_opens_no_page_and_is_removed(self):
        self.assertEqual(self.out["expired"], {"opened": [], "left": []})

    def test_an_unreadable_request_opens_no_page_and_is_removed(self):
        self.assertEqual(self.out["unreadable"], {"opened": [], "left": []})

    def test_a_waiting_request_is_opened_once_and_kept(self):
        self.assertEqual(
            self.out["live"], {"opened": ["dddddddddddddddd"], "left": ["dddddddddddddddd.json", "dddddddddddddddd.seen"]}
        )

    def test_a_request_removed_at_the_claim_leaves_no_marker_and_no_page(self):
        self.assertEqual(self.out["removed_at_claim"], {"opened": [], "left": []})

    def test_a_request_removed_before_the_claim_gets_no_marker_and_no_page(self):
        self.assertEqual(self.out["removed_after_read"], {"opened": [], "left": [], "claims": 0})

    def test_a_request_not_published_yet_is_left_to_its_bridge(self):
        self.assertEqual(self.out["unpublished"], {"opened": [], "left": ["1111111111111111.tmp"], "claims": 0})

    def test_a_file_that_is_not_a_request_is_left_alone(self):
        self.assertEqual(self.out["foreign"], {"opened": [], "left": ["notes.json"]})


AGENT = "ag-0123456789ab"
# What a bridge driving one of the user's profiles writes in it (launcher/nulavio_launcher/ai/workspace.py ProfileTarget).
PROFILE_MARKS = {
    "remote.prefs.recommended": False,
    "nulavio.ai.workspace": f"{AGENT}:4242",
    "nulavio.ai.target": "profile",
    "nulavio.ai.target.label": "Pessoal",
}
WORKSPACE_MARK_CASES = {
    # A bridge killed while it drove the profile: its marks stayed in prefs.js, and an ordinary start reads them.
    "stale": {"prefs": PROFILE_MARKS, "alive": False},
    # The same, with another process under the bridge's old PID (audit A13).
    "stale_reused_pid": {"prefs": PROFILE_MARKS, "alive": True},
    # The engine a live bridge started in that profile: its environment names the agent.
    "driven_profile": {"env": f"{AGENT}:4242", "prefs": PROFILE_MARKS, "alive": True},
    # An AI Workspace: the agent's own profile, its mark in its user.js for good.
    "workspace": {"prefs": {"remote.prefs.recommended": False, "nulavio.ai.workspace": AGENT, "nulavio.ai.target": "workspace"}},
    "ordinary": {},
    # remote.prefs.recommended without an agent's mark is not the Bridge's to take away.
    "recommended_only": {"prefs": {"remote.prefs.recommended": False}},
}


@requires_node
class WorkspaceMarkReadersTest(unittest.TestCase):
    """#827: the Shell's readers of "an agent drives this window" go by NulavioAI's test of the mark (the engine's
    environment first; an "agent:pid" mark in one of the user's profiles counts only in the engine that bridge started),
    never by the nulavio.ai.workspace pref alone; and an ordinary start of a profile a killed bridge left its marks in
    takes them out (R36). Run under Node against stand-ins for the engine (tests/lib/workspace_mark_driver.mjs); the
    real engine runs the quick actions in tests/integration/test_ai_bridge.py."""

    @classmethod
    def setUpClass(cls):
        driver = ROOT / "tests" / "lib" / "workspace_mark_driver.mjs"
        cls.out = {}
        for name, case in WORKSPACE_MARK_CASES.items():
            done = subprocess.run(["node", str(driver), str(SHELL / "modules"), json.dumps(case)],
                                  capture_output=True, text=True, timeout=60, check=True)  # fmt: skip
            cls.out[name] = json.loads(done.stdout)

    STALE = ("stale", "stale_reused_pid")

    def test_a_killed_bridges_mark_names_no_agent_and_no_target(self):
        """NulavioAI.workspaceAgent() and workspaceTarget(): the target goes by the same mark."""
        for name in self.STALE:
            with self.subTest(name):
                seen = self.out[name]
                self.assertEqual((seen["agent"], seen["target"]), ("", None))

    def test_a_killed_bridges_mark_leaves_the_first_run_interactive(self):
        """NulavioPrivacy.firstRun()."""
        for name in self.STALE:
            with self.subTest(name):
                seen = self.out[name]
                self.assertTrue(seen["firstRun"], "first run counted as non-interactive")

    def test_a_killed_bridges_mark_leaves_the_layout_card_offered(self):
        """NulavioLayout.state()."""
        for name in self.STALE:
            with self.subTest(name):
                seen = self.out[name]
                self.assertTrue(seen["choiceCard"], "the layout's one-time card withheld")

    def test_a_killed_bridges_mark_leaves_the_layout_adoption_interactive(self):
        """NulavioLayout.adoptInitialLayout()."""
        for name in self.STALE:
            with self.subTest(name):
                seen = self.out[name]
                self.assertEqual((seen["adoption"], seen["adoptionCard"]), ("adopted", True))

    def test_a_killed_bridges_mark_leaves_the_quick_actions_offered(self):
        """NulavioWindow's quick actions: the assistant's, Nulavio settings and the others through workspace()."""
        for name in self.STALE:
            with self.subTest(name):
                seen = self.out[name]
                self.assertGreaterEqual(len(seen["quickActions"]), 7)
                self.assertEqual([name for name, withheld in seen["quickActions"].items() if withheld], [])

    def test_the_shells_start_takes_a_killed_bridges_marks_out(self):
        """NulavioAI.clearStaleMarks(), at the Shell's start: all four, so the engine saves a prefs.js without them."""
        for name in self.STALE:
            with self.subTest(name):
                seen = self.out[name]
                self.assertEqual((seen["cleared"], seen["left"]), (True, []))

    def assert_driven(self, seen: dict, target: dict) -> None:
        self.assertEqual(seen["agent"], AGENT)
        self.assertEqual(seen["target"], target)
        self.assertFalse(seen["firstRun"])
        self.assertFalse(seen["choiceCard"])
        self.assertEqual((seen["adoption"], seen["adoptionCard"]), ("adopted", False))
        self.assertGreaterEqual(len(seen["quickActions"]), 7)
        self.assertEqual([name for name, withheld in seen["quickActions"].items() if not withheld], [])
        self.assertFalse(seen["cleared"])

    def test_an_engine_a_bridge_started_in_a_users_profile_is_the_agents(self):
        seen = self.out["driven_profile"]
        self.assert_driven(seen, {"kind": "profile", "profile": "Pessoal"})
        self.assertEqual(seen["left"], list(PROFILE_MARKS))

    def test_an_ai_workspace_is_the_agents_by_its_pref(self):
        seen = self.out["workspace"]
        self.assert_driven(seen, {"kind": "workspace", "profile": None})
        self.assertEqual(seen["left"], ["remote.prefs.recommended", "nulavio.ai.workspace", "nulavio.ai.target"])

    def test_an_ordinary_profile_stays_ordinary_and_keeps_what_is_not_an_agents_mark(self):
        for name, left in (("ordinary", []), ("recommended_only", ["remote.prefs.recommended"])):
            with self.subTest(name):
                seen = self.out[name]
                self.assertEqual((seen["agent"], seen["target"], seen["firstRun"], seen["choiceCard"]), ("", None, True, True))
                self.assertEqual((seen["adoption"], seen["adoptionCard"]), ("adopted", True))
                self.assertEqual([name for name, withheld in seen["quickActions"].items() if withheld], [])
                self.assertEqual((seen["cleared"], seen["left"]), (False, left))


class LayoutModuleTest(unittest.TestCase):
    """D-UX2 and UX3E: safe new-profile Lateral adoption, P3-1 listener safety and P3-2 window swap."""

    def test_layout_module_writes_only_sidebar_presets_and_adoption_markers(self):
        source = module_text("NulavioLayout.sys.mjs")
        writes = set(re.findall(r"Services\.prefs\.set(?:Bool|Int|String)Pref\(([^,]+),", source))
        self.assertEqual(
            writes,
            # UX3G N-4 (provisional): the new-profile start-page flag is written with the adoption markers.
            {
                '"sidebar.verticalTabs"',
                '"sidebar.visibility"',
                "PREF_ADOPTION_VERSION",
                "PREF_BEFORE_FOCUS",
                "PREF_CHOICE_PENDING",
                "PREF_IMMERSIVE",  # ADR 0009: the Immersive switch, a layout pref and no protection
                "PREF_SHELL_START",
            },
        )
        self.assertIn('"SwapDocShells"', source)
        self.assertIn('"EndSwapDocShells"', source)
        privacy = module_text("NulavioPrivacy.sys.mjs")
        self.assertLess(privacy.index("lazy.NulavioLayout.adoptInitialLayout()"), privacy.index("setIntPref(PREF_SEEDED"))

    def test_layout_pictures_exist_in_settings_and_in_the_first_run(self):
        """UX6 S1: each preset has its picture on both surfaces (the first-run card and the settings page's picker)."""

        def pictures(page: str) -> dict[str, str]:
            html = (SHELL / page).read_text(encoding="utf-8")
            found = {}
            for label in re.findall(r'<label class="layout-option">(.*?)</label>', html, re.S):
                svg = re.search(r"<svg .*?</svg>", label, re.S).group(0)
                value = re.search(r'type="radio" name="[^"]+" value="([a-z]+)"', label).group(1)
                found[value] = re.sub(r"\s+", " ", svg).strip()
            return found

        # The first-run card draws each arrangement inline; the settings page's picker shows a picture file per
        # arrangement (settings/native). Both exist for the same three.
        self.assertEqual(set(pictures("newtab/newtab.html")), {"lateral", "top", "focus"})
        for value in ("lateral", "top", "focus"):
            self.assertTrue((SHELL / "settings" / "native" / f"layout-{value}.svg").is_file(), value)

    def test_layout_names_bridge_to_the_engine_settings(self):
        # ADR 0008: there is one Settings, and the engine's own two-way "Vertical/Horizontal tabs" control is
        # replaced there by Nulavio's picker (QA B-9's bridge to the engine's words went with the second
        # control). The first-run card's link names the pane the choice lives in.
        for name, pane in (("pt_BR", "Aparência"), ("en", "Appearance")):
            with self.subTest(locale=name):
                msg = {k: v["message"] for k, v in locale(name).items()}
                self.assertIn(pane, msg["layoutChoiceSettings"])

    def test_layout_surfaces_guard_listener_registration(self):
        # The new tab's card listens through the extension API; the settings page's picker subscribes in the module,
        # inside its own try (settings/native/panes.mjs).
        source = (SHELL / "newtab/newtab.js").read_text(encoding="utf-8")
        self.assertRegex(source, r"try\s*\{\s*api\.onChanged\.addListener\(")
        panes = (SHELL / "settings/native/panes.mjs").read_text(encoding="utf-8")
        self.assertRegex(panes, r"try\s*\{\s*stops\.push\(shell\.NulavioLayout\.subscribe\(")


class ImmersiveDevicesTest(unittest.TestCase):
    """#627: Immersive keeps the toolbar while the engine draws an in-use icon in it. Besides capture (camera,
    microphone, screen: the tab's `sharing` attribute), the engine 160 draws one for the location, a serial port and
    a VR device from the browser's `_sharingState` keys `geo`, `serial` and `xr`, on `#geo-sharing-icon`,
    `#serial-sharing-icon` and `#xr-sharing-icon`, for the selected tab only (browser-sitePermissionPanel.js,
    updateSharingIndicator), and marks no tab for them. `test_immersive` 06d drives the real path."""

    SOURCE = (SHELL / "modules" / "NulavioWindow.sys.mjs").read_text(encoding="utf-8")

    def constant(self, name: str) -> list[str]:
        found = re.search(rf"const {name} = Object\.freeze\(\[([^\]]*)\]\);", self.SOURCE)
        self.assertIsNotNone(found, name)
        return re.findall(r'"([^"]+)"', found.group(1))

    def method(self, name: str) -> str:
        start = self.SOURCE.index(f"  {name}(")
        end = self.SOURCE.index("\n  }\n", start)
        return self.SOURCE[start:end]

    def test_every_in_use_icon_of_the_engine_is_read(self):
        self.assertEqual(self.constant("DEVICE_STATES"), ["geo", "serial", "xr"])
        self.assertEqual(self.constant("DEVICE_ICONS"), ["geo-sharing-icon", "serial-sharing-icon", "xr-sharing-icon"])

    def test_the_selected_tab_is_what_counts_and_the_reason_is_sharing(self):
        block = self.method("#immersiveBlock")
        self.assertRegex(
            block,
            r"const devices = win\.gBrowser\.selectedBrowser\?\._sharingState;\s*"
            r"if \(DEVICE_STATES\.some\(key => devices\?\.\[key\]\)\) \{\s*return \"sharing\";",
        )

    def test_a_change_of_icon_decides_again_and_the_observer_goes_with_the_window(self):
        attach = self.SOURCE[self.SOURCE.index("const deviceIcons = new win.MutationObserver") :]
        self.assertRegex(attach, r"^const deviceIcons = new win\.MutationObserver\(\(\) => this\.#applyImmersive\(win\)\);")
        self.assertRegex(attach, r"for \(const id of \[CAPTURE_ICON, \.\.\.DEVICE_ICONS\]\) \{")
        self.assertRegex(attach, r'deviceIcons\.observe\(icon, \{ attributes: true, attributeFilter: \["sharing"\] \}\);')
        self.assertIn("deviceIcons, opened,", self.SOURCE)
        self.assertIn("state.deviceIcons.disconnect();", self.method("#detach"))

    def test_the_docs_name_the_devices_and_no_longer_say_any_device(self):
        risks = (ROOT / "docs/security/residual-risks.md").read_text(encoding="utf-8")
        r64 = next(line for line in risks.splitlines() if line.startswith("| R64 |"))
        principles = (ROOT / "docs/design/ux-principles.md").read_text(encoding="utf-8")
        for name, text in (("R64", r64), ("ux-principles", principles)):
            with self.subTest(doc=name):
                self.assertNotIn("while a device is shared", text)
                for device in ("the camera, the microphone or the screen", "location", "serial"):
                    self.assertIn(device, text)
        adr = (ROOT / "docs/adr/0009-immersive-layout.md").read_text(encoding="utf-8")
        self.assertIn("(#627): while the engine draws its in-use icon for the location, a serial port", adr)
        model = (ROOT / "docs/security/threat-model.md").read_text(encoding="utf-8")
        s6 = model[model.index("### S6") : model.index("### S7")]
        limitations = next(line for line in s6.splitlines() if line.startswith("| Limitations |"))
        self.assertIn("[R64](residual-risks.md)", limitations)
        matrix = (ROOT / "docs/security/threat-matrix.md").read_text(encoding="utf-8")
        self.assertIn("R64", next(line for line in matrix.splitlines() if line.startswith("| S6 |")))


class ImmersiveGracePeriodTest(unittest.TestCase):
    """#821: after a capture ends, the engine keeps a camera or microphone grace period for the tab (a temporary
    permission, `privacy.webrtc.deviceGracePeriodTimeoutMs`) and draws its capture icon `#webrtc-sharing-icon` with
    `sharing` and `paused` while it lasts, for the selected tab only (browser-sitePermissionPanel.js,
    updateSharingIndicator and hasMicCamGracePeriodsSolely). Neither the browser's sharing state nor the tab says
    so, so Immersive reads the icon the engine drew. `test_immersive` 06e drives the real path."""

    SOURCE = ImmersiveDevicesTest.SOURCE

    def method(self, name: str) -> str:
        start = self.SOURCE.index(f"  {name}(")
        end = self.SOURCE.index("\n  }\n", start)
        return self.SOURCE[start:end]

    def test_the_capture_icon_is_the_engines(self):
        self.assertRegex(self.SOURCE, r'(?m)^const CAPTURE_ICON = "webrtc-sharing-icon";$')

    def test_the_icon_drawn_for_the_selected_tab_keeps_the_toolbar_as_sharing(self):
        block = self.method("#immersiveBlock")
        found = re.search(
            r'if \(win\.document\.getElementById\(CAPTURE_ICON\)\?\.hasAttribute\("sharing"\)\) \{\s*return "sharing";',
            block,
        )
        self.assertIsNotNone(found, "the grace-period icon does not keep the toolbar")
        # It is decided with the other in-use icons, before the reasons that would name something else.
        self.assertLess(block.index("DEVICE_STATES.some"), found.start())
        self.assertLess(found.start(), block.index('return "prompt"'))

    def test_a_redraw_of_the_icon_decides_again(self):
        attach = self.SOURCE[self.SOURCE.index("const deviceIcons = new win.MutationObserver") :]
        loop = attach[: attach.index("// ...and a tab opened in the background")]
        self.assertIn("for (const id of [CAPTURE_ICON, ...DEVICE_ICONS]) {", loop)
        self.assertIn('deviceIcons.observe(icon, { attributes: true, attributeFilter: ["sharing"] });', loop)

    def test_the_docs_say_the_grace_period_keeps_the_toolbar(self):
        adr = (ROOT / "docs/adr/0009-immersive-layout.md").read_text(encoding="utf-8")
        self.assertIn("(#821): while the engine draws its capture icon for a camera or microphone grace period", adr)
        risks = (ROOT / "docs/security/residual-risks.md").read_text(encoding="utf-8")
        r64 = next(line for line in risks.splitlines() if line.startswith("| R64 |"))
        principles = (ROOT / "docs/design/ux-principles.md").read_text(encoding="utf-8")
        for name, text in (("R64", r64), ("ux-principles", principles)):
            with self.subTest(doc=name):
                self.assertIn("camera or microphone grace period", text)
        self.assertIn("06e", r64)
        changelog = (ROOT / "docs/security/changelog.md").read_text(encoding="utf-8")
        self.assertIn("(#821)", changelog)


if __name__ == "__main__":
    unittest.main()
