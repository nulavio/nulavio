"""The web-services menu items of background.js (#156) across the lives of its event page (#1145).

background.js is an MV3 event page: the engine suspends it when idle (30 s by default) and keeps its menu items
meanwhile, on disk and across restarts too (ExtensionMenus), then wakes a fresh page for a click or a menu shown.
Settings writes the services' preference directly, and a suspended page gets no event for it. On `main` at 54e313bd an
item's id was the drawing's number and the item's place in the list (`nulavio-svc-<drawing>-<i>`), resolved through a
map kept in the page: a woken page counted from 1 again, removed none of the items an earlier page had drawn, and
could not create an id that was still there. So an item kept its old label while the new map gave its id to another
service: "Translate selection with DeepL", once DeepL was removed, sent the selection to Google Translate.

Now an item's id is the SHA-256 of the module's item id (service and use) as JSON text, so the id the engine keeps on
disk carries no service's address (round 3; the item's title still names a LibreTranslate instance's host). The click
finds the item of the list now with that id and asks the module to open it (it refuses an id no longer in the list), and
each drawing first removes every web-services item the engine holds. The real engine runs this in
tests/integration/test_web_services.py (test_08).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "lib"))

from node_tool import requires_node  # noqa: E402

BACKGROUND = ROOT / "browser" / "shell" / "background.js"
MODULE = ROOT / "browser" / "shell" / "modules" / "NulavioServices.sys.mjs"
SCHEMA = ROOT / "browser" / "shell" / "experiments" / "services" / "schema.json"
PARENT = ROOT / "browser" / "shell" / "experiments" / "services" / "parent.js"

# background.js's web-services section (to the end of the file), run under Node with a fake `browser`. Each "life" is
# a fresh page (a new context: nothing drawn, nothing counted, no map) over the same engine menus, which the engine
# keeps while the page is suspended. The services' list is the preference, shared by every life; a change made while
# no page lives fires nothing. The fake module answers as NulavioServices does: `menu()` lists one item per service
# and use (`<use>|<service id>`), and `check` and `open` refuse an item id that is not in the list now.
DRIVER = r"""
const vm = await import("node:vm");
const { readFileSync } = await import("node:fs");
const text = readFileSync(process.argv[1], "utf8");
const section = text.slice(text.indexOf('const SERVICE_MENU = "'));
const [schema] = JSON.parse(readFileSync(process.argv[2], "utf8"));
const maxItemId = name => schema.functions.find(fn => fn.name === name).parameters[0].maxLength ?? Infinity;
// A menu id's digest is WebCrypto's, done on a worker thread: a count of event-loop turns alone ends before it on a
// busy machine (the CI's first digest in a fresh process), so settling also waits for every digest under way.
const digests = new Set();
const subtle = {
  digest(...args) {
    const done = globalThis.crypto.subtle.digest(...args);
    digests.add(done);
    done.then(() => digests.delete(done), () => digests.delete(done));
    return done;
  },
};
const settle = async (n = 60) => {
  for (let i = 0; i < n; i++) {
    while (digests.size) { await Promise.allSettled([...digests]); }
    await new Promise(resolve => setImmediate(resolve));
  }
};
const PREFIX = "nulavio-svc-";
const PRIVATE_TAB = 9;
const menus = new Map(); // id -> { title, contexts, visible, enabled }, as the engine keeps them across lives
let services = []; // the preference: { id, name, selection, page }

const LABELS = {
  menuTranslateSelection: name => `Translate selection with ${name}`,
  menuTranslatePage: name => `Translate page with ${name}`,
  menuServiceRefused: ([title, reason]) => `${title} - ${reason}`,
};
const t = (key, subs) => (LABELS[key] ? LABELS[key](subs) : key);

function menuItems() {
  const items = [];
  for (const s of services) {
    if (s.selection) {
      items.push({ id: `translate-selection|${s.id}`, use: "translate-selection", name: s.name, contexts: ["selection"] });
    }
    if (s.page) {
      items.push({ id: `translate-page|${s.id}`, use: "translate-page", name: s.name, contexts: ["page"] });
    }
  }
  return items;
}

function life({ hold = false, holdChecks = false } = {}) {
  const calls = [];
  const timers = [];
  const answers = []; // menu() calls held for the driver
  const checks = []; // check() calls held for the driver
  const on = {};
  const listen = name => ({ addListener(fn) { on[name] = fn; } });
  const browser = {
    runtime: { lastError: null },
    menus: {
      create(props, done) {
        // Made in the parent process, after this call returns; the callback says how it went.
        setImmediate(() => {
          const error = menus.has(props.id) ? new Error(`duplicate id ${props.id}`) : null;
          if (!error) {
            menus.set(props.id, { title: props.title, contexts: props.contexts, visible: true, enabled: true });
          }
          browser.runtime.lastError = error;
          done?.();
          browser.runtime.lastError = null;
        });
        return props.id;
      },
      async remove(id) {
        if (!menus.delete(id)) { throw new Error(`Cannot find menu item with id ${id}`); }
      },
      async update(id, props) {
        if (!menus.has(id)) { throw new Error(`Cannot find menu item with id ${id}`); }
        Object.assign(menus.get(id), props);
      },
      refresh() { calls.push(["refresh"]); },
      onShown: listen("shown"),
      onClicked: listen("clicked"),
    },
    nulavioServices: {
      menu() {
        const now = menuItems();
        return hold ? new Promise(resolve => answers.push(() => resolve(now))) : Promise.resolve(now);
      },
      async heldMenuIds() { return [...menus.keys()].filter(id => typeof id === "string" && id.startsWith(PREFIX)); },
      async check(itemId, target, tabId) {
        if (itemId.length > maxItemId("check")) { throw new Error("itemId is too long"); }
        if (holdChecks) { await new Promise(resolve => checks.push(resolve)); }
        const item = menuItems().find(each => each.id === itemId);
        if (!item) { return { usable: false, reason: "not-found" }; }
        if (tabId === PRIVATE_TAB) { return { usable: false, reason: "off-in-private", hidden: true }; }
        if (item.use === "translate-page" && target.startsWith("http://127.")) {
          return { usable: false, reason: "private-address" };
        }
        return { usable: true, reason: null };
      },
      async open(itemId, clicked) {
        if (itemId.length > maxItemId("open")) { throw new Error("itemId is too long"); }
        calls.push(["open", itemId]);
        const item = menuItems().find(each => each.id === itemId);
        if (!item) { throw new Error("not-found"); }
        calls.push(["sent", item.name, item.use, item.use === "translate-selection" ? clicked.text : clicked.target]);
        return { done: true };
      },
      onChanged: listen("changed"),
    },
  };
  const context = vm.createContext({
    browser, t, console: { error() {} }, crypto: { subtle }, TextEncoder,
    setTimeout: fn => timers.push(fn), clearTimeout: () => timers.splice(0),
  });
  vm.runInContext(section, context);
  return {
    calls,
    sent: () => calls.filter(call => call[0] === "sent").map(call => call.slice(1)),
    pending: () => answers.length,
    // The latest call's answer first: a drawing that started later must not finish before an earlier one.
    releaseLast: async () => { answers.pop()?.(); await settle(); },
    checking: () => checks.length,
    releaseChecks: async () => { while (checks.length) { checks.shift()(); await settle(); } },
    refreshed: () => calls.some(call => call[0] === "refresh"),
    // The list changed while this page lives: the module's event, then the drawing it calls for.
    change: async list => { services = list; on.changed?.(); for (const fn of timers.splice(0)) { fn(); } await settle(); },
    // The menu is built from the items the engine holds now (menuIds: the visible ones its contexts call for), then
    // the page hears of it.
    show: async (contexts, { pageUrl = "https://news.example/", tabId = 1 } = {}) => {
      const drawn = ([id, m]) => id.startsWith(PREFIX) && m.visible && m.contexts.some(c => contexts.includes(c));
      const menuIds = [...menus].filter(drawn).map(([id]) => id);
      await on.shown?.({ contexts, pageUrl, menuIds }, { id: tabId, incognito: tabId === PRIVATE_TAB });
      await settle();
    },
    // The list changes while a menu is open: the menu was built before the drawing the change calls for.
    changeWhileShown: async (list, contexts) => {
      services = list;
      on.changed?.();
      for (const fn of timers.splice(0)) { fn(); }
      const drawn = ([id, m]) => id.startsWith(PREFIX) && m.visible && m.contexts.some(c => contexts.includes(c));
      const menuIds = [...menus].filter(drawn).map(([id]) => id);
      await on.shown?.({ contexts, pageUrl: "https://news.example/", menuIds }, { id: 1, incognito: false });
      await settle();
    },
    click: async id => {
      const info = { menuItemId: id, selectionText: "Olá", pageUrl: "https://news.example/a" };
      await on.clicked?.(info, { id: 1, incognito: false }); // the listener's whole work, then the engine's turns
      await settle();
    },
  };
}

const deepl = { id: "deepl", name: "DeepL", selection: true, page: false };
const google = { id: "google", name: "Google Translate", selection: true, page: true };
const own = { id: "custom:Mine|50% (a)", name: "Mine|50% (a)", selection: true, page: true };
const held = () => [...menus].filter(([id]) => id.startsWith(PREFIX)).map(([, m]) => m.title).sort();
const itemFor = title => [...menus].find(([id, m]) => id.startsWith(PREFIX) && m.title === title)?.[0]; // as a person picks it
const fresh = list => { menus.clear(); services = list; };
const out = {};

// A click wakes a fresh page before it drew anything: the item says what it is.
{
  fresh([deepl, google]);
  life();
  await settle();
  const item = itemFor("Translate selection with DeepL");
  const woken = life();
  await woken.click(item);
  out.woken = { item, sent: woken.sent() };
}

// Issue scenario A: the list was [DeepL, Google] when a page drew it and was suspended; DeepL was removed in Settings
// (no event reaches a suspended page); the menu wakes a fresh page and each old item is clicked.
{
  fresh([deepl, google]);
  life();
  await settle();
  const ids = [
    "Translate selection with DeepL", "Translate selection with Google Translate", "Translate page with Google Translate",
  ].map(itemFor);
  services = [google];
  const woken = life();
  await woken.show(["selection"]);
  const clicks = [];
  for (const id of ids) {
    const before = woken.sent().length;
    await woken.click(id);
    clicks.push(woken.sent().slice(before));
  }
  out.removed = { clicks, held: held(), refreshed: woken.calls.some(call => call[0] === "refresh") };
}

// Scenario A, the other way: DeepL removed and added again, so it moved to the end of the list.
{
  fresh([deepl, google]);
  life();
  await settle();
  const id = itemFor("Translate selection with DeepL");
  services = [google, deepl];
  const woken = life();
  await settle();
  await woken.click(id);
  out.readded = { sent: woken.sent(), held: held() };
}

// Issue scenario B: the list changes while the page is awake, in two successive lives.
{
  fresh([deepl, google]);
  const first = life();
  await settle();
  await first.change([google, own]);
  services = [deepl, google, own]; // while suspended
  const second = life();
  await settle();
  await second.change([own]);
  const id = itemFor("Translate selection with Mine|50% (a)");
  await second.click(id);
  out.lives = { held: held(), count: [...menus.keys()].filter(each => each.startsWith(PREFIX)).length, sent: second.sent() };
}

// An item left disabled by an earlier page (a page on this computer) is usable on a public page after a wake.
{
  fresh([google]);
  const first = life();
  await settle();
  await first.show(["page"], { pageUrl: "http://127.0.0.1:8000/" });
  const before = { ...menus.get(itemFor("Translate page with Google Translate - menuServiceReason_private_address")) };
  const woken = life();
  await woken.show(["page"]);
  out.stale = {
    before, after: menus.get(itemFor("Translate page with Google Translate")) ?? null, held: held(), refreshed: woken.refreshed(),
  };
}

// A service added while the page was suspended: the menu that wakes the page showed only the earlier items, and the
// drawing made the new one, so the open menu is drawn again with it.
{
  fresh([google]);
  life();
  await settle();
  services = [google, deepl];
  const woken = life();
  await woken.show(["selection"]);
  out.added = { held: held(), refreshed: woken.refreshed() };
}

// A drawing due while an open menu's items are being checked: it waits for that menu, whose update then ends.
{
  fresh([deepl, google]);
  const page = life({ holdChecks: true });
  await settle();
  const showing = page.show(["selection"], { tabId: PRIVATE_TAB }).then(() => null, error => String(error));
  await settle();
  const checking = page.checking();
  await page.change([google]); // Settings removed DeepL while the menu is open
  await page.releaseChecks();
  out.during = { error: await showing, checking, held: held(), visible: [...menus.values()].map(m => m.visible) };
}

// A menu in a private window wakes the page: the items an earlier page drew are hidden there, as the module says.
{
  fresh([deepl]);
  life();
  await settle();
  const woken = life();
  await woken.show(["selection"], { tabId: PRIVATE_TAB });
  out.private = [...menus.values()].map(m => m.visible);
}

// Ids an older Shell drew (drawing and index), or malformed: nothing is sent, whatever the list holds now.
{
  fresh([deepl, google]);
  const page = life();
  await settle();
  const older = ["nulavio-svc-1-0", "nulavio-svc-1-1", "nulavio-svc-%E0%A4%A", "nulavio-svc-", "nulavio-svc-3",
                 "nulavio-svc-%22%22", "nulavio-svc-null", "nulavio-svc-translate-selection%7Cdeepl",
                 "nulavio-svc-%22translate-selection%7Cdeepl%22",
                 "nulavio-svc-A30C78A07D0D2DE398A4308933CF21BB9E390AE8A6AB44ADAD39813647F35392"];
  for (const id of [...older, "nulavio-svc-%22translate-selection%7Cgone%22"]) {
    await page.click(id);
  }
  await page.click("nulavio-open-link-in:2:%2Fprofiles%2Fwork"); // another menu's item
  out.older = page.calls.filter(call => call[0] !== "refresh");
}

// Two drawings due at once: the first waits for the module's answer while the list changes again.
{
  fresh([deepl, google]);
  const page = life({ hold: true });
  await settle();
  await page.change([google]); // a second drawing is due while the first still waits
  const waiting = page.pending();
  while (page.pending()) { await page.releaseLast(); }
  out.overlap = { held: held(), waiting };
}

// Two saved names that differ only by a lone surrogate (a hand edit) and U+FFFD (round 2): two services, two items.
{
  const lone = { id: "custom:Mine \ud800", name: "Mine \ud800", selection: true, page: false };
  const mark = { id: "custom:Mine \ufffd", name: "Mine \ufffd", selection: true, page: false };
  fresh([lone, mark, deepl]);
  life();
  await settle();
  const ids = [...menus.keys()].filter(id => id.startsWith(PREFIX));
  const woken = life();
  for (const id of ids) { await woken.click(id); }
  out.surrogate = { count: ids.length, opened: woken.calls.filter(call => call[0] === "open").map(call => call[1]) };
}

// A LibreTranslate instance on a path of its own (round 3): the engine keeps the ids on disk, also after the instance
// is removed while the page sleeps, so no id carries its address. Its item still goes to it, and once it is removed,
// nowhere.
{
  const lt = {
    id: "libretranslate:https://lt.example/private-route/", name: "LibreTranslate (lt.example)", selection: true, page: false,
  };
  fresh([lt, deepl]);
  life();
  await settle();
  const ids = [...menus.keys()].filter(id => id.startsWith(PREFIX));
  const decoded = ids.map(id => { try { return decodeURIComponent(id); } catch { return id; } });
  const item = itemFor("Translate selection with LibreTranslate (lt.example)");
  const woken = life();
  await woken.click(item);
  services = [deepl]; // removed while the page sleeps
  const later = life();
  await later.click(item);
  out.instance = {
    leaked: [...ids, ...decoded].filter(id => id.includes("private-route") || id.includes("lt.example")),
    sent: woken.sent(), after: later.sent(), opened: later.calls.filter(call => call[0] === "open").length,
  };
}

// No service at all (round 3): a drawing that removed and made nothing leaves every menu as it is, the assistant's
// item included. The last service removed, while the page lives or sleeps, still draws the menu again.
{
  fresh([]);
  const page = life();
  await settle();
  await page.show(["selection"]);
  const first = page.refreshed();
  await page.change([]);
  await page.show(["selection"]);
  const none = { first, again: page.refreshed() };
  fresh([deepl]);
  const awake = life();
  await settle();
  await awake.show(["selection"]); // the drawing's own first menu
  const before = awake.calls.length;
  await awake.changeWhileShown([], ["selection"]); // DeepL's item is in the open menu
  const removedAwake = awake.calls.slice(before).some(call => call[0] === "refresh");
  fresh([deepl]);
  life();
  await settle();
  services = [];
  const woken = life();
  await woken.show(["selection"]);
  out.empty = { ...none, removedAwake, removedAsleep: woken.refreshed(), held: held() };
}

// A menu with none of the services' items (a link's, or a page's with only a selection service): the drawing could
// change nothing in it, so it is left alone, the Shell's own link items under the pointer included. The next menu
// that shows a service's item is built from the items drawn, so it is left alone too.
{
  fresh([deepl]);
  life();
  await settle();
  const woken = life();
  await woken.show(["link"]); // wakes the page
  const link = woken.refreshed();
  await woken.show(["page"]);
  const page = woken.refreshed();
  await woken.show(["selection"]);
  const later = woken.refreshed();
  const awake = life();
  await settle();
  await awake.show(["selection"]);
  await awake.change([deepl, { ...google, selection: false }]); // a page service added while the page lives
  const before = awake.calls.length;
  await awake.show(["link"]);
  out.unaffected = { link, page, later, linkAfterChange: awake.calls.slice(before).some(call => call[0] === "refresh") };
}

// On either side of the old schema limit, and beyond the limit for custom templates, instance items stay usable.
out.instanceLengths = {};
for (const length of [300, 301, 4096]) {
  const prefix = "libretranslate:https://lt.example/";
  const id = prefix + "a".repeat(length - "translate-selection|".length - prefix.length - 1) + "/";
  const name = "LibreTranslate (lt.example)";
  fresh([{ id, name, selection: true, page: false }]);
  const page = life();
  await settle();
  const item = itemFor("Translate selection with " + name);
  await page.show(["selection"]);
  await page.click(item);
  out.instanceLengths[length] = { visible: menus.get(item)?.visible, sent: page.sent() };
}

console.log(JSON.stringify(out));
"""


@requires_node
class ServiceMenuLivesTest(unittest.TestCase):
    """The web-services section of background.js under Node (DRIVER): each life a fresh page over the same menus."""

    @classmethod
    def setUpClass(cls):
        done = subprocess.run(
            ["node", "--input-type=module", "-e", DRIVER, str(BACKGROUND), str(SCHEMA)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if done.returncode:
            raise AssertionError(done.stderr)
        cls.out = json.loads(done.stdout)

    def test_a_click_that_wakes_a_fresh_page_sends_to_its_service(self):
        woken = self.out["woken"]
        self.assertEqual(woken["sent"], [["DeepL", "translate-selection", "Olá"]], woken)
        # The digest of the module's item id as JSON text: the id names no address.
        digest = hashlib.sha256(json.dumps("translate-selection|deepl").encode()).hexdigest()
        self.assertEqual(woken["item"], f"nulavio-svc-{digest}")

    def test_a_removed_service_s_item_sends_nothing_and_the_others_go_where_their_label_says(self):
        removed = self.out["removed"]
        self.assertEqual(
            removed["clicks"],
            [
                [],  # "Translate selection with DeepL": DeepL is no longer in the list
                [["Google Translate", "translate-selection", "Olá"]],
                [["Google Translate", "translate-page", "https://news.example/a"]],
            ],
            removed,
        )
        self.assertEqual(
            removed["held"], ["Translate page with Google Translate", "Translate selection with Google Translate"], removed
        )
        # The menu that woke the page showed DeepL's item, which the drawing removed: it is drawn again without it.
        self.assertTrue(removed["refreshed"], removed)

    def test_a_service_added_again_gets_its_own_item_s_clicks(self):
        readded = self.out["readded"]
        self.assertEqual(readded["sent"], [["DeepL", "translate-selection", "Olá"]], readded)
        self.assertEqual(len(readded["held"]), 3, readded)

    def test_after_two_lives_the_engine_holds_exactly_the_current_list(self):
        lives = self.out["lives"]
        self.assertEqual(lives["held"], ["Translate page with Mine|50% (a)", "Translate selection with Mine|50% (a)"], lives)
        self.assertEqual(lives["count"], 2, lives)
        self.assertEqual(lives["sent"], [["Mine|50% (a)", "translate-selection", "Olá"]], lives)

    def test_an_item_an_earlier_page_disabled_is_drawn_again_for_this_page(self):
        stale = self.out["stale"]
        self.assertFalse(stale["before"]["enabled"], stale)  # the earlier page did disable it
        self.assertIsNotNone(stale["after"], stale)  # its plain label is back
        self.assertTrue(stale["after"]["enabled"], stale)
        self.assertEqual(
            stale["held"], ["Translate page with Google Translate", "Translate selection with Google Translate"], stale
        )
        # The open menu showed the earlier page's disabled item, made again with the same id: it is drawn again.
        self.assertTrue(stale["refreshed"], stale)

    def test_a_service_added_while_the_page_slept_reaches_the_menu_that_wakes_it(self):
        added = self.out["added"]
        self.assertEqual(
            added["held"],
            [
                "Translate page with Google Translate",
                "Translate selection with DeepL",
                "Translate selection with Google Translate",
            ],
            added,
        )
        self.assertTrue(added["refreshed"], added)

    def test_a_drawing_due_while_a_menu_is_checked_waits_for_it(self):
        during = self.out["during"]
        self.assertEqual(during["checking"], 1, during)  # the menu's update had started
        self.assertIsNone(during["error"], during)  # it ended, though the list changed meanwhile
        self.assertEqual(
            during["held"], ["Translate page with Google Translate", "Translate selection with Google Translate"], during
        )

    def test_a_private_window_s_menu_that_wakes_the_page_hides_the_items(self):
        self.assertEqual(self.out["private"], [False])

    def test_an_id_from_an_older_shell_or_malformed_sends_nothing(self):
        older = self.out["older"]
        self.assertEqual([call for call in older if call[0] == "sent"], [], older)
        # Only an id that is the digest of an item in the list now reaches the module. An older Shell's (`1-0`), round
        # 1's (`translate-selection%7Cdeepl`), round 2's (JSON text, encoded) or a digest in capitals never reach it.
        self.assertEqual([call for call in older if call[0] == "open"], [], older)

    def test_names_that_differ_only_by_a_lone_surrogate_keep_their_own_items(self):
        surrogate = self.out["surrogate"]
        # Every item is drawn (encodeURIComponent throws on a lone surrogate), and each click names its own service.
        self.assertEqual(surrogate["count"], 3, surrogate)
        self.assertEqual(
            surrogate["opened"],
            ["translate-selection|custom:Mine \ud800", "translate-selection|custom:Mine \ufffd", "translate-selection|deepl"],
            surrogate,
        )

    def test_no_menu_id_carries_an_instance_s_address(self):
        instance = self.out["instance"]
        # The engine keeps the ids on disk, after the instance is removed too: none names its host or its path.
        self.assertEqual(instance["leaked"], [], instance)
        self.assertEqual(instance["sent"], [["LibreTranslate (lt.example)", "translate-selection", "Olá"]], instance)
        self.assertEqual(instance["after"], [], instance)  # removed: its item goes nowhere
        self.assertEqual(instance["opened"], 0, instance)  # and names nothing the module would be asked to open

    def test_a_drawing_without_any_service_leaves_the_menu_alone(self):
        empty = self.out["empty"]
        # Nothing removed and nothing made: an open menu (the assistant's item in it) is not drawn again.
        self.assertFalse(empty["first"], empty)
        self.assertFalse(empty["again"], empty)
        # The last service removed, while the page lives or while it sleeps: its item left the menu, which is redrawn.
        self.assertTrue(empty["removedAwake"], empty)
        self.assertTrue(empty["removedAsleep"], empty)
        self.assertEqual(empty["held"], [], empty)

    def test_instance_items_work_beyond_the_old_schema_limit(self):
        for length in (300, 301, 4096):
            with self.subTest(length=length):
                self.assertEqual(
                    self.out["instanceLengths"][str(length)],
                    {"visible": True, "sent": [["LibreTranslate (lt.example)", "translate-selection", "Olá"]]},
                )

    def test_a_menu_without_any_service_item_is_not_drawn_again(self):
        unaffected = self.out["unaffected"]
        # A link's menu that wakes the page, and a page's menu with only DeepL (a selection service): nothing shown in
        # them was removed or made, so their items (the Shell's link items) are not replaced under the pointer.
        self.assertFalse(unaffected["link"], unaffected)
        self.assertFalse(unaffected["page"], unaffected)
        # A selection menu after them is built from the drawn items: nothing to draw again.
        self.assertFalse(unaffected["later"], unaffected)
        # A service added while the page lives: a link's menu after it is left alone too.
        self.assertFalse(unaffected["linkAfterChange"], unaffected)

    def test_overlapping_drawings_leave_only_the_latest_list(self):
        overlap = self.out["overlap"]
        self.assertEqual(
            overlap["held"], ["Translate page with Google Translate", "Translate selection with Google Translate"], overlap
        )
        self.assertEqual(overlap["waiting"], 1, overlap)  # the second drawing asks only once the first is done (#443)


@requires_node
class ServiceNameTest(unittest.TestCase):
    """A custom service's name is its identity (re-adding replaces it): a saved name is kept as it is, so two names
    that differ only by a lone surrogate and U+FFFD stay two services (round 2). The menu ids digest its JSON text."""

    def test_a_saved_name_with_a_lone_surrogate_is_kept_as_it_is(self):
        module = MODULE.read_text(encoding="utf-8")
        start = module.index("function normalizeName(raw) {")
        source = module[start : module.index("\n}\n", start) + 3]
        script = (
            "const fail = code => { throw new Error(code); };\n"
            + source
            + "\nconsole.log(JSON.stringify(JSON.parse(process.argv[1]).map(normalizeName)));"
        )
        done = subprocess.run(
            ["node", "--input-type=module", "-e", script, '["Mine \\ud800 one", "Mine \\ufffd one"]'],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), ["Mine \ud800 one", "Mine \ufffd one"])


class ServiceMenuSourceTest(unittest.TestCase):
    """What the driver cannot see: the module, the experiment and background.js name the same items."""

    def test_the_prefix_is_the_same_in_the_page_and_the_module(self):
        page = BACKGROUND.read_text(encoding="utf-8")
        module = MODULE.read_text(encoding="utf-8")
        self.assertIn('const SERVICE_MENU = "nulavio-svc-";', page)
        self.assertIn('export const MENU_PREFIX = "nulavio-svc-";', module)

    def test_the_module_lists_only_the_shell_s_own_web_services_items(self):
        module = MODULE.read_text(encoding="utf-8")
        self.assertIn('ExtensionMenus: "resource://gre/modules/ExtensionMenus.sys.mjs",', module)
        self.assertIn(
            '.filter(id => typeof id === "string" && id.startsWith(MENU_PREFIX));',
            module[module.index("async heldMenuIds(extension) {") :],
        )
        # It only reads: the page removes the items through the menus API, which keeps the engine's two records in step.
        self.assertNotRegex(module, r"ExtensionMenus\.(?:deleteMenus|deleteAllMenus|addMenu|updateMenu)")
        self.assertIn("heldMenuIds: call(() => services.heldMenuIds(context.extension)),", PARENT.read_text(encoding="utf-8"))
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))[0]
        held = next(f for f in schema["functions"] if f["name"] == "heldMenuIds")
        self.assertEqual(held["parameters"], [])

    def test_a_click_needs_nothing_the_page_kept(self):
        page = BACKGROUND.read_text(encoding="utf-8")
        handler = page[page.index("browser.menus.onClicked.addListener(async (info, tab) => {\n    // The item names") :]
        self.assertNotIn("serviceItems", handler)
        self.assertNotIn("serviceDrawing", handler)
        self.assertNotIn("serviceDrawings", page)


# parent.js (the experiment's bridge) under Node, with stand-ins for the engine: a tab whose address is `live` now, the
# click's own data, and a module that answers as NulavioServices does in the part that matters here: `check` refuses an
# address that is not a public web page (as `refusedAddress` does for "" and a private address) and an item in a
# private window unless allowed, and `build` checks what it is given, as the module's own does, before it builds.
PARENT_DRIVER = r"""
const vm = await import("node:vm");
const { readFileSync } = await import("node:fs");
const source = readFileSync(process.argv[1], "utf8");
const ITEMS = { "translate-page|google": "url", "translate-selection|google": "text" };
const fail = code => { throw Object.assign(new Error(code), { code }); };
function refused(spec) {
  let url;
  try { url = new URL(spec); } catch { return "not-web"; }
  if (!/^https?:$/.test(url.protocol)) { return "not-web"; }
  return url.hostname === "localhost" || url.hostname.startsWith("192.168.") ? "private-address" : null;
}
async function run({ live, clicked, item = "translate-page|google", isPrivate = false, allowPrivate = false, via = "open" }) {
  const seen = { checked: [], built: [], opened: [], error: null, result: null };
  const services = {
    menu: () => Object.keys(ITEMS).map(id => ({ id, sends: ITEMS[id] })),
    isPrivate: browser => browser.private,
    check(itemId, { target = null, isPrivate = false } = {}) {
      seen.checked.push({ itemId, target, isPrivate });
      if (!(itemId in ITEMS)) { return { usable: false, reason: "not-found" }; }
      if (isPrivate && !allowPrivate) { return { usable: false, reason: "off-in-private", hidden: true }; }
      const reason = ITEMS[itemId] === "url" ? refused(String(target ?? "")) : null;
      return reason ? { usable: false, reason } : { usable: true, reason: null };
    },
    build(itemId, { text = "", target = "", isPrivate = false } = {}) {
      seen.built.push({ itemId, text, target, isPrivate });
      const verdict = services.check(itemId, { target, isPrivate });
      if (!verdict.usable) { fail(verdict.reason); }
      const sent = ITEMS[itemId] === "url" ? `u=${encodeURIComponent(target.split("#")[0])}` : `t=${encodeURIComponent(text)}`;
      return { open: `https://service.example/?${sent}` };
    },
  };
  class ExtensionError extends Error {}
  const sandbox = {
    console: { error() {} },
    ExtensionAPI: class {},
    ExtensionUtils: { ExtensionError },
    ExtensionCommon: { EventManager: class { api() { return {}; } } },
    ChromeUtils: { importESModule: () => ({ NulavioServices: services }) },
  };
  vm.createContext(sandbox);
  vm.runInContext(source, sandbox);
  const nativeTab = { linkedBrowser: { currentURI: { spec: live }, private: isPrivate } };
  const window = { openTrustedLinkIn: (...args) => seen.opened.push(args) };
  const context = { extension: { tabManager: { get: id => (id === 7 ? { nativeTab, window } : fail("no tab")) } } };
  const api = new sandbox.nulavioServices().getAPI(context).nulavioServices;
  try {
    seen.result = via === "open" ? await api.open(item, clicked, 7) : await api.check(item, clicked ?? "", 7);
  } catch (e) {
    seen.error = e.message;
  }
  return seen;
}
const page = "https://news.example/story?id=1";
const out = {
  same: await run({ live: page, clicked: { target: page } }),
  fragment: await run({ live: `${page}#comments`, clicked: { target: `${page}#top` } }),
  moved: await run({ live: "https://news.example/other?session=secret", clicked: { target: page } }),
  movedToPrivate: await run({ live: "http://192.168.0.1/admin", clicked: { target: page } }),
  privateHere: await run({ live: "http://192.168.0.1/admin", clicked: { target: "http://192.168.0.1/admin" } }),
  privateWindow: await run({ live: page, clicked: { target: page }, isPrivate: true }),
  privateAllowed: await run({ live: page, clicked: { target: page }, isPrivate: true, allowPrivate: true }),
  noTarget: await run({ live: page, clicked: {} }),
  selectionMoved: await run({
    live: "https://news.example/other", clicked: { text: "Olá", target: page }, item: "translate-selection|google",
  }),
  checkNoTarget: await run({ via: "check", live: page, clicked: "" }),
  checkSame: await run({ via: "check", live: `${page}#x`, clicked: page }),
  checkMoved: await run({ via: "check", live: "https://news.example/other", clicked: page }),
};
console.log(JSON.stringify(out));
"""


@requires_node
class ServiceOpenTest(unittest.TestCase):
    """The experiment's `check` and `open` (parent.js) send the page the menu was opened on (#1176): the menu's
    `pageUrl`, and only while the tab still shows it. Before, they read the tab's address when the click reached the
    parent: a tab that had moved on since (a redirect, a script, a link) sent the new page's address, query included."""

    @classmethod
    def setUpClass(cls):
        done = subprocess.run(
            ["node", "--input-type=module", "-e", PARENT_DRIVER, str(PARENT)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if done.returncode:
            raise AssertionError(done.stderr)
        cls.out = json.loads(done.stdout)

    def test_the_clicked_page_is_the_one_sent(self):
        same = self.out["same"]
        self.assertEqual(same["result"], {"done": True}, same)
        self.assertEqual([b["target"] for b in same["built"]], ["https://news.example/story?id=1"], same)
        self.assertEqual(same["opened"][0][0], "https://service.example/?u=https%3A%2F%2Fnews.example%2Fstory%3Fid%3D1")
        self.assertEqual(same["opened"][0][1:], ["tab", {"relatedToCurrent": True, "inBackground": False}])

    def test_the_same_page_at_another_fragment_is_still_the_clicked_one(self):
        fragment = self.out["fragment"]
        self.assertEqual(fragment["result"], {"done": True}, fragment)
        self.assertEqual([b["target"] for b in fragment["built"]], ["https://news.example/story?id=1#top"], fragment)

    def test_a_tab_that_moved_after_the_click_sends_nothing(self):
        moved = self.out["moved"]
        self.assertEqual(moved["opened"], [], moved)
        self.assertEqual(moved["error"], "not-web", moved)
        # The check ran on what would be sent, and the address the tab moved to reached nothing.
        self.assertEqual([c["target"] for c in moved["checked"]], [""], moved)
        self.assertNotIn("secret", json.dumps(moved))

    def test_a_tab_that_moved_to_a_private_address_sends_nothing(self):
        moved = self.out["movedToPrivate"]
        self.assertEqual(moved["opened"], [], moved)
        self.assertNotIn("192.168", json.dumps(moved["built"]), moved)

    def test_the_public_address_check_runs_on_the_address_sent(self):
        here = self.out["privateHere"]
        self.assertEqual(here["opened"], [], here)
        self.assertEqual(here["error"], "private-address", here)
        self.assertEqual([c["target"] for c in here["checked"]], ["http://192.168.0.1/admin"], here)

    def test_the_private_window_check_still_runs(self):
        private = self.out["privateWindow"]
        self.assertEqual(private["opened"], [], private)
        self.assertEqual(private["error"], "off-in-private", private)
        self.assertEqual([c["isPrivate"] for c in private["checked"]], [True], private)
        allowed = self.out["privateAllowed"]
        self.assertEqual(allowed["result"], {"done": True}, allowed)
        self.assertEqual([(b["target"], b["isPrivate"]) for b in allowed["built"]], [("https://news.example/story?id=1", True)])

    def test_a_click_without_its_page_sends_no_page(self):
        none = self.out["noTarget"]
        self.assertEqual(none["opened"], [], none)
        self.assertEqual([b["target"] for b in none["built"]], [""], none)

    def test_a_selection_goes_as_it_was_and_carries_no_page(self):
        # Deliberate: a selection's text is what was clicked on, whatever the tab shows now; it never sends a page.
        moved = self.out["selectionMoved"]
        self.assertEqual(moved["result"], {"done": True}, moved)
        self.assertEqual([(b["text"], b["target"]) for b in moved["built"]], [("Olá", "")], moved)
        self.assertEqual(moved["opened"][0][0], "https://service.example/?t=Ol%C3%A1")

    def test_a_menu_is_checked_for_the_page_it_was_opened_on(self):
        # A menu shown with no `pageUrl` (no host permission for the page): the tab's address now.
        self.assertEqual([c["target"] for c in self.out["checkNoTarget"]["checked"]], ["https://news.example/story?id=1"])
        self.assertEqual(self.out["checkNoTarget"]["result"], {"usable": True, "reason": None})
        self.assertEqual([c["target"] for c in self.out["checkSame"]["checked"]], ["https://news.example/story?id=1"])
        self.assertEqual(self.out["checkSame"]["result"], {"usable": True, "reason": None})
        moved = self.out["checkMoved"]
        self.assertEqual([c["target"] for c in moved["checked"]], [""], moved)
        self.assertEqual(moved["result"], {"usable": False, "reason": "not-web"}, moved)


if __name__ == "__main__":
    unittest.main()
