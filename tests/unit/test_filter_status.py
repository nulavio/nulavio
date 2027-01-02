"""The new tab's content-filter line on a new profile's first start (#898, R91).

uBlock Origin is active seconds before it filters: on the first start it only holds requests while it loads its lists
(and up to 1.77.4 let them through unfiltered when it released them: docs/security/residual-risks.md, R91). The Shell
tells the two apart by uBlock Origin's own toolbar button, whose icon is its loading one until its request listener
takes over (NulavioPrivacy.filterReady). Here that reading runs under Node on the engine's data shapes, and the new
tab's words are read from the sources; tests/integration/test_first_start_filter.py checks the line on a real first start.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SHELL = ROOT / "browser" / "shell"
LIB = ROOT / "tests" / "lib"
sys.path.insert(0, str(LIB))

import first_start_record  # noqa: E402
import trace_clock  # noqa: E402
from node_tool import requires_node  # noqa: E402

READY = """
globalThis.ChromeUtils = { defineESModuleGetters() {}, generateQI() { return () => {}; } };
globalThis.Ci = { nsIDNSService: {} }; // the module reads the DNS modes when it loads
const { filterReady } = await import(process.argv[1]);
const cases = JSON.parse(process.argv[2]);
console.log(JSON.stringify(Object.fromEntries(Object.entries(cases).map(([name, globals]) => {
  // The engine's global data inherits the manifest's icon from its defaults: only an icon the extension set is its own.
  const data = Object.create({ icon: { 16: "moz-extension://u/img/icon_16.png" } });
  return [name, filterReady(globals === null ? null : Object.assign(data, globals))];
}))));
"""

BASE = "moz-extension://5d1c2a9e/img/"

# NulavioPrivacy.filter()'s `private` (#1275) on stand-ins for the engine: uBlock Origin's WebExtensionPolicy and the
# enterprise policies' ExtensionSettings entry for it (Services.policies.getExtensionSettings).
PRIVATE = """
globalThis.ChromeUtils = { defineESModuleGetters() {}, generateQI() { return () => {}; } };
globalThis.Ci = { nsIDNSService: {} };
console.error = () => {}; // the toolbar button is not there in these stand-ins (ublockReady says why on the console)
const cases = JSON.parse(process.argv[2]);
const out = {};
let now;
globalThis.WebExtensionPolicy = { getByID: id => (id === "uBlock0@raymondhill.net" ? now.policy : null) };
globalThis.Services = { policies: { getExtensionSettings: id => {
  if (now.settings === "throws") throw new Error("no policies");
  return id === "uBlock0@raymondhill.net" ? now.settings : null;
} } };
const { NulavioPrivacy } = await import(process.argv[1]);
for (const [name, state] of Object.entries(cases)) {
  now = state;
  const filter = NulavioPrivacy.filter();
  out[name] = { private: filter.private, by_policy: filter.privateByPolicy, version: filter.version };
}
console.log(JSON.stringify(out));
"""

# NulavioPrivacy.firstRun()'s `privateUntold` (#1369) on stand-in prefs: the profile's own first run, an agent's
# window or a temporary profile, and whether "filter-private" is recorded; firstRunDone() records it.
FIRSTRUN = """
let agent = null;
globalThis.ChromeUtils = { defineESModuleGetters(lazy) {
  Object.defineProperty(lazy, "NulavioAI", { value: { workspaceAgentNow: () => agent } });
}, generateQI() { return () => {}; } };
globalThis.Ci = { nsIDNSService: {} };
const prefs = new Map();
globalThis.Services = { prefs: {
  getStringPref: (name, fallback) => prefs.get(name) ?? fallback,
  getBoolPref: (name, fallback) => prefs.get(name) ?? fallback,
  setStringPref: (name, value) => prefs.set(name, value),
} };
const { NulavioPrivacy } = await import(process.argv[1]);
const cases = JSON.parse(process.argv[2]);
const out = {};
for (const [name, state] of Object.entries(cases)) {
  prefs.clear();
  for (const [pref, value] of Object.entries(state.prefs)) prefs.set(pref, value);
  agent = state.agent ? { id: "a" } : null;
  out[name] = NulavioPrivacy.firstRun();
}
prefs.clear();
prefs.set("nulavio.startpage.shellFirstTab", true);
prefs.set("nulavio.firstrun.done", "welcome,finished");
out.recorded = NulavioPrivacy.firstRunDone(["filter-private"]);
out.recorded_pref = prefs.get("nulavio.firstrun.done");
console.log(JSON.stringify(out));
"""

# The new tab's own functions for the line (show, showFilter, readFilter, summarise), cut from newtab.js and run on a
# small stand-in for its page: readings that end out of order, a person who closed the details, the first run's copy
# of the line, its welcome row, and what the polite status line says (OpenCodeReview on #939, #945).
SETUP = r"""
const source = process.argv[1];
const cut = (from, to) => source.slice(source.indexOf(from), source.indexOf(to, source.indexOf(from)));
const code = [cut("function show(", "async function setting("), cut("let filterAgain", "// A tab opened before"),
  cut("let warned", '// "Você está em')].join("\n");
const el = (text = "", name = null) =>
  ({ textContent: text, dataset: {}, closest: () => null, previousElementSibling: name && { textContent: name } });
const rows = { gpc: el("…", "GPC"), filter: el("…", "Content filter"), tracking: el("…", "Tracking protection") };
const byId = { "filter-now": el(), "firstrun-welcome-filter-now": el(), "firstrun-filter-now": el(), "here-summary": el(),
  "here-details": { open: false } };
const copy = el();
// The welcome's row, as firstRun() draws it once the line says "active".
const welcome = el("Content filter: filterActive 1.77.4");
welcome.dataset.level = "ok";
// The lines that say uBlock Origin runs in private windows too (#1275): under the welcome's row and under "Tudo
// pronto"'s summary (whose filter row is the copy above), hidden in the page.
const note = el("firstrunFilterPrivate");
note.hidden = true;
const doneNote = el("firstrunFilterPrivate");
doneNote.hidden = true;
byId["firstrun-filter-private"] = note;
byId["firstrun-done-filter-private"] = doneNote;
// The normal new tab's copy of it, under its one line of facts, until the line has been on screen (#1369).
const hereNote = el("firstrunFilterPrivate");
hereNote.hidden = true;
byId["here-filter-private"] = hereNote;
// The welcome's facts as drawn (its filter row among them), and "Tudo pronto"'s summary, drawn with its copy of the line.
const lists = { "#status [data-status]": Object.values(rows), '[data-copy="filter"]': [copy], '[data-fact="filter"]': [welcome],
  "#firstrun-facts li": [welcome] };
const document = {
  getElementById: id => byId[id],
  querySelector: sel => rows[/data-status="(\w+)"/.exec(sel)[1]],
  querySelectorAll: sel => lists[sel] ?? [],
  visibilityState: "visible",
};
// What the page records through NulavioPrivacy.firstRunDone (#1369: the private-window line has been on screen).
const recorded = [];
const browser = { nulavioPrivacy: { firstRunDone: async steps => { recorded.push(steps); } } };
// Each reading takes the next answer; a case decides when each answer comes, so in which order readings end.
const pending = [];
let current;
const answer = () => { let done; const promise = new Promise(r => (done = r)); pending.push(done); return promise; };
const extension = () => { current = answer(); return current.then(a => a.ublock); };
// NulavioPrivacy.filter() as the page reads it: whether it filters yet, and whether it runs in private windows (#1275).
const filtering = () => current.then(a => ({ ready: a.ready, private: a.private ?? null, privateByPolicy: a.byPolicy === true,
  running: a.running ?? null }));
// The readings the page asks to do again later: counted, never run.
let rereads = 0;
// start() is what firstRun() does with NulavioPrivacy.firstRun()'s answer, stage() what its show() does (#1369).
const page = new Function("document", "t", "extension", "filtering", "setTimeout", "UBLOCK_ID", "browser",
  `${code}\nreturn { show, readFilter, summarise, notePrivate, seePrivate, factsRead: () => { factsRead = true; },
    start: (untold, active) => { privateUntold = untold; firstRunHere = active; notePrivate(); },
    stage: step => { firstRunHere = Boolean(step); notePrivate(); }, seenOn: () => privateSeenOn };`)(
  document, (key, args = []) => [key, ...args].join(" "), extension, filtering, () => ++rereads,
  "uBlock0@raymondhill.net", browser);
const ublock = { enabled: true, version: "1.77.4" };
const settle = () => new Promise(r => setTimeout(r, 0));
const state = () => ({ line: rows.filter.textContent, said: byId["filter-now"].textContent, copy: copy.textContent,
  said_firstrun: byId["firstrun-filter-now"].textContent, said_welcome: byId["firstrun-welcome-filter-now"].textContent,
  open: byId["here-details"].open,
  summary: byId["here-summary"].textContent, row: welcome.textContent, row_level: welcome.dataset.level,
  note_hidden: note.hidden, done_note_hidden: doneNote.hidden,
  note_room: "keepRoom" in note.dataset, done_note_room: "keepRoom" in doneNote.dataset,
  here_note_hidden: hereNote.hidden, here_note_room: "keepRoom" in hereNote.dataset, recorded: recorded.length,
  seen_on: page.seenOn() });
const out = {};
"""
PAGE = (
    SETUP
    + r"""

// First reading: loading. It is not said; the summary names the filter and opens the details.
let first = page.readFilter();
pending.shift()({ ublock, ready: false });
await first;
page.show("gpc", "off", "warn");
page.show("tracking", "on", "ok");
page.factsRead(); // what the page does once refresh() has read every fact
page.summarise();
out.first = state();

// The person closes the details. A slow reading (asked first, still loading) ends after a newer one that says active.
byId["here-details"].open = false;
const slow = page.readFilter();
const fast = page.readFilter();
const [answerSlow, answerFast] = pending.splice(0);
answerFast({ ublock, ready: true });
await fast;
out.fast = state();
answerSlow({ ublock, ready: false });
await slow;
await settle();
out.after_slow = state();

// A fact that comes to need attention opens the details again.
page.show("tracking", "off", "warn");
page.summarise();
out.new_warning = state();
console.log(JSON.stringify(out));
"""
)
# The poll says "active" while the other facts are still being read (a slow password-provider lookup): the line and
# its status line change, the summary waits for every fact (OpenCodeReview round 2 on #939).
EARLY = (
    SETUP
    + r"""
let reading = page.readFilter();
pending.shift()({ ublock, ready: false });
await reading;
reading = page.readFilter();
pending.shift()({ ublock, ready: true });
await reading;
out.before_facts = state();
page.show("gpc", "off", "warn");
page.show("tracking", "on", "ok");
page.factsRead();
page.summarise();
out.facts = state();
console.log(JSON.stringify(out));
"""
)
# uBlock Origin is disabled while a reading that saw it on is still pending (the poll while it loads its lists): the
# add-on event's reading drops it, also when it ends first; then it is removed, and enabled again (#945).
EVENT = (
    SETUP
    + r"""
const off = { enabled: false, version: "1.77.4" };
let reading = page.readFilter();
pending.shift()({ ublock, ready: false, private: "policy" });
await reading;
page.show("gpc", "on", "ok");
page.show("tracking", "on", "ok");
page.factsRead();
page.summarise();
out.loading = state();

const poll = page.readFilter();
const disabled = page.readFilter(true); // management.onDisabled
const [answerPoll, answerDisabled] = pending.splice(0);
answerPoll({ ublock, ready: true, private: "policy" }); // sampled before the disable, ends first
await poll;
await settle();
out.old_ended = state();
answerDisabled({ ublock: off, ready: true, private: false });
await disabled;
out.disabled = state();

reading = page.readFilter(true); // management.onUninstalled
pending.shift()({ ublock: null, ready: null });
await reading;
out.uninstalled = state();

reading = page.readFilter(true); // management.onInstalled, then it filters
pending.shift()({ ublock, ready: true, private: "policy" });
await reading;
out.again = state();
console.log(JSON.stringify(out));
"""
)
# uBlock Origin is installed by the policy while the page is open: when the install's event comes, the add-on manager
# cannot describe it yet (management.get() fails while the extension reads its manifest), and no event follows (#1601).
STARTING = (
    SETUP
    + r"""
const running = { enabled: true, version: "1.77.4" };
let reading = page.readFilter();
pending.shift()({ ublock: null, ready: null });
await reading;
out.starting_before = { ...state(), rereads };
reading = page.readFilter(true); // management.onInstalled
pending.shift()({ ublock: null, ready: false, private: "policy", running });
await reading;
out.starting = { ...state(), rereads };
reading = page.readFilter(); // the reading a second later
pending.shift()({ ublock, ready: true, private: "policy", running });
await reading;
out.started = { ...state(), rereads };
// Nothing can describe it and the engine says it filters: still not "active" before the add-on manager's word.
reading = page.readFilter(true);
pending.shift()({ ublock: null, ready: true, private: "policy", running });
await reading;
out.undescribed = { ...state(), rereads };
console.log(JSON.stringify(out));
"""
)
# The event comes before the page's first reading ends: that reading is dropped, so the line is first shown by the
# event's. The page's reading ends only once that line is shown, so refresh(), the summary, the ready mark and the
# first run's welcome wait for it; the summary stays pending until then (OpenCodeReview rounds 1 and 2 on #977).
EVENT_FIRST = (
    SETUP
    + r"""
const first = page.readFilter();
let firstEnded = false;
first.then(() => { firstEnded = true; });
const disabled = page.readFilter(true);
const [answerFirst, answerDisabled] = pending.splice(0);
answerFirst({ ublock, ready: true });
await settle();
page.show("gpc", "on", "ok");
page.show("tracking", "on", "ok");
page.summarise();
out.first_dropped = { ...state(), ended: firstEnded };
answerDisabled({ ublock: { enabled: false, version: "1.77.4" }, ready: true });
await first; // what refresh() waits for
out.first_ended = state();
page.factsRead();
page.summarise();
await disabled;
out.first_shown = state();
console.log(JSON.stringify(out));
"""
)
# The welcome was drawn without the filter's row (uBlock Origin still loading its lists): when the line changes, the
# welcome's status line says nothing, as it lists no such fact; the other status lines say it (OpenCodeReview on #977).
NO_ROW = (
    SETUP
    + r"""
lists['[data-fact="filter"]'] = [];
let reading = page.readFilter();
pending.shift()({ ublock, ready: false });
await reading;
reading = page.readFilter();
pending.shift()({ ublock, ready: true });
await reading;
out.no_row = state();
console.log(JSON.stringify(out));
"""
)
# #1275 on a new profile: the welcome is drawn before the policy has installed uBlock Origin, so it lists no filter
# row, and uBlock Origin arrives, loads its lists and filters while the welcome is shown ("Tudo pronto"'s summary is
# drawn too here: its copy of the line). The engine's word on private windows comes with each reading of the line.
LATE = (
    SETUP
    + r"""
lists['[data-fact="filter"]'] = [];
lists["#firstrun-facts li"] = [];
// The build's policy grants it private windows: its entry is read before uBlock Origin is installed (byPolicy).
let reading = page.readFilter();
pending.shift()({ ublock: null, ready: null, private: false, byPolicy: true });
await reading;
lists["#firstrun-facts li"] = [el("firstrunNothingSent")]; // firstRun() draws the welcome, with no filter row
page.notePrivate();
out.late_drawn = state();
reading = page.readFilter(true); // management.onInstalled
pending.shift()({ ublock, ready: false, private: "policy", byPolicy: true });
await reading;
out.late_loading = state();
reading = page.readFilter(); // the recheck while it loads its lists
pending.shift()({ ublock, ready: true, private: "policy", byPolicy: true });
await reading;
out.late_active = state();
// The same line, with another word on private windows: the line does not change, the note follows the engine's word.
// The policy's entry could not be read with the unreadable one: the room it kept stays.
for (const [name, granted, byPolicy] of [["late_by_hand", "person", true], ["late_not_allowed", false, true],
  ["late_unreadable", null, null], ["late_policy_again", "policy", true]]) {
  reading = page.readFilter();
  pending.shift()({ ublock, ready: true, private: granted, byPolicy });
  await reading;
  out[name] = state();
}
reading = page.readFilter(true); // management.onDisabled
pending.shift()({ ublock: { enabled: false, version: "1.77.4" }, ready: true, private: false, byPolicy: true });
await reading;
out.late_disabled = state();
console.log(JSON.stringify(out));
"""
)
# #1275: a build whose policy does not grant uBlock Origin private windows (or a person who allowed it by hand): the
# line never shows and keeps no room, so the welcome has no blank space where it would be.
NO_POLICY = (
    SETUP
    + r"""
lists['[data-fact="filter"]'] = [];
lists["#firstrun-facts li"] = [];
let reading = page.readFilter();
pending.shift()({ ublock: null, ready: null, private: false, byPolicy: false });
await reading;
lists["#firstrun-facts li"] = [el("firstrunNothingSent")];
page.notePrivate();
out.no_policy_drawn = state();
reading = page.readFilter(true);
pending.shift()({ ublock, ready: true, private: "person", byPolicy: false });
await reading;
out.no_policy_active = state();
console.log(JSON.stringify(out));
"""
)
# #1275: uBlock Origin filters before the first run is drawn. The welcome, drawn then, lists its row and has the
# line; "Tudo pronto", drawn later by fillSummary(), has it too once its summary is there.
DRAWN = (
    SETUP
    + r"""
lists["#firstrun-facts li"] = [];
lists['[data-copy="filter"]'] = [];
const reading = page.readFilter();
pending.shift()({ ublock, ready: true, private: "policy" });
await reading;
out.drawn_before = state();
lists["#firstrun-facts li"] = [welcome];
page.notePrivate(); // firstRun() draws the welcome
out.drawn = state();
lists['[data-copy="filter"]'] = [copy];
page.notePrivate(); // fillSummary() draws "Tudo pronto"
out.drawn_summary = state();
console.log(JSON.stringify(out));
"""
)

# #1369: a person leaves the welcome before uBlock Origin is active ("Usar os padrões", or "Configurar em 1 minuto"
# and "Começar a navegar" before it): the stage's cards are hidden, the normal new tab comes back, and uBlock Origin
# arrives then. The new tab says the line under its facts, said with the filter's change in its status line, and
# records it once.
LEFT_EARLY = (
    SETUP
    + r"""
lists['[data-fact="filter"]'] = [];
lists["#firstrun-facts li"] = [];
let reading = page.readFilter();
pending.shift()({ ublock: null, ready: null, private: false, byPolicy: true });
await reading;
page.start(true, true); // NulavioPrivacy.firstRun(): active, the line not yet told
lists["#firstrun-facts li"] = [el("firstrunNothingSent")];
page.notePrivate();
page.stage("welcome");
out.early_welcome = state();
note.closest = doneNote.closest = () => ({}); // leave(): the stage's cards are hidden
page.stage(null);
out.early_left = state();
reading = page.readFilter(true); // management.onInstalled
pending.shift()({ ublock, ready: false, private: "policy", byPolicy: true });
await reading;
out.early_loading = state();
reading = page.readFilter();
pending.shift()({ ublock, ready: true, private: "policy", byPolicy: true });
await reading;
out.early_active = state();
reading = page.readFilter(); // read again: the line stays where it was said, and is not recorded again
pending.shift()({ ublock, ready: true, private: "policy", byPolicy: true });
await reading;
out.early_again = state();
console.log(JSON.stringify(out));
"""
)
# #1369: the welcome showed the line (uBlock Origin active when it was drawn): that is recorded, and the normal new tab
# that comes back in that tab once the person leaves does not say it again. While the stage is shown, the new tab's copy
# is never shown.
TOLD_IN_WELCOME = (
    SETUP
    + r"""
lists["#firstrun-facts li"] = [];
lists['[data-copy="filter"]'] = []; // "Tudo pronto" is not drawn
let reading = page.readFilter();
pending.shift()({ ublock, ready: true, private: "policy", byPolicy: true });
await reading;
page.start(true, true);
out.told_before_drawn = state(); // the welcome is not drawn yet, and this tab is the stage
lists["#firstrun-facts li"] = [welcome];
note.closest = () => ({}); // drawn, but its card is not shown yet
page.notePrivate();
out.told_drawn_hidden = state();
note.closest = () => null;
page.stage("welcome");
out.told_welcome = state();
note.closest = doneNote.closest = () => ({});
page.stage(null);
out.told_left = state();
console.log(JSON.stringify(out));
"""
)
# #1369: a new tab after the line was told (or in a profile without a first run): nothing said, nothing recorded.
TOLD_BEFORE = (
    SETUP
    + r"""
page.start(false, false);
const reading = page.readFilter();
pending.shift()({ ublock, ready: true, private: "policy", byPolicy: true });
await reading;
out.told_already = state();
console.log(JSON.stringify(out));
"""
)
# #1369: a new tab opened in the background shows the line, and records it only once it is looked at.
BACKGROUND = (
    SETUP
    + r"""
document.visibilityState = "hidden";
page.start(true, false);
const reading = page.readFilter();
pending.shift()({ ublock, ready: true, private: "policy", byPolicy: true });
await reading;
out.background = state();
document.visibilityState = "visible";
page.seePrivate(); // the page's visibilitychange listener
out.background_shown = state();
console.log(JSON.stringify(out));
"""
)

# #985: the page's startup on its own refresh(), cut from newtab.js with the settings it reads (all on, one of them
# answered when a case says), then what the startup does once refresh() ends: the summary, the ready mark and the
# welcome's choice of rows (the filter's row only while its line says "active"). uBlock Origin is enabled while the new
# tab reads its facts, then disabled from another window: the enable event's reading ends first and shows "active", the
# disable event's is pending. Every timer the startup sets is kept, to fire the bound on the wait by hand.
STARTUP = (
    SETUP
    + r"""
lists['[data-fact="filter"]'] = [];
const off = { enabled: false, version: "1.77.4" };
const timers = [];
const startupPage = slowTracking => {
  let trackingAnswer;
  const tracking = slowTracking ? new Promise(r => (trackingAnswer = r)) : Promise.resolve("always");
  const on = value => ({ get: async () => ({ value: await value }) });
  const browser = { privacy: { websites: { trackingProtectionMode: on(tracking) },
    network: { httpsOnlyMode: on("always"), globalPrivacyControl: on(true) }, services: { passwordSavingEnabled: on(true) } } };
  const other = { https: el("…", "HTTPS-Only"), passwords: el("…", "Passwords") };
  const fact = sel => /data-status="(\w+)"/.exec(sel)[1];
  const doc = { ...document, querySelector: sel => rows[fact(sel)] ?? other[fact(sel)] };
  const code = [cut("function show(", "async function extension("), cut("let filterAgain", "// A tab opened before"),
    cut("async function refresh(", "/* One line of facts"), cut("let warned", '// "Você está em')].join("\n");
  const made = new Function("document", "t", "extension", "filtering", "setTimeout", "UBLOCK_ID", "browser", "PROVIDERS",
    `${code}\nreturn { refresh, readFilter, summarise, factsRead: () => { factsRead = true; } };`)(
    doc, (key, args = []) => [key, ...args].join(" "), extension, filtering, (f, ms) => timers.push({ f, ms }),
    "uBlock0@raymondhill.net", browser, []);
  return { ...made, answerTracking: () => trackingAnswer("always") };
};
// The startup once refresh() ends: the summary, then the welcome lists the filter's row only from an "active" line.
const started = (tab, refreshed) => refreshed.then(() => {
  tab.factsRead();
  tab.summarise();
  return { ...state(), welcome_lists_filter: rows.filter.dataset.level === "ok" };
});
const watch = promise => { const seen = { ended: false }; promise.then(() => (seen.ended = true)); return seen; };
// A new tab for the next case: no line, summary or status line shown yet.
const newTab = slowTracking => {
  for (const row of Object.values(rows)) { row.textContent = "…"; delete row.dataset.level; }
  for (const id of ["filter-now", "firstrun-welcome-filter-now", "firstrun-filter-now", "here-summary"]) {
    byId[id].textContent = "";
  }
  byId["here-details"].open = false;
  return startupPage(slowTracking);
};

// The issue's order: the page's reading starts, the enable event's ends first, the disable event's is still pending
// when the page's reading ends (and is dropped).
let tab = newTab(false);
let refreshed = tab.refresh();
let ended = watch(refreshed);
let atStartup = started(tab, refreshed);
const answerPage = pending.shift();
let reading = tab.readFilter(true); // management.onEnabled
pending.shift()({ ublock, ready: true });
await reading;
out.startup_enabled = state();
const disabled = tab.readFilter(true); // management.onDisabled, from another window
const answerDisabled = pending.shift();
answerPage({ ublock, ready: true }); // sampled before the disable
await settle();
out.startup_page_dropped = { ...state(), ended: ended.ended };
answerDisabled({ ublock: off, ready: true });
await disabled;
out.startup = await atStartup;

// The page's reading ends first and shows "active"; the disable event comes while another fact is still being read.
tab = newTab(true);
refreshed = tab.refresh();
ended = watch(refreshed);
atStartup = started(tab, refreshed);
pending.shift()({ ublock, ready: true });
await settle();
const late = tab.readFilter(true); // management.onDisabled
const answerLate = pending.shift();
tab.answerTracking(); // the last fact is read
await settle();
out.startup_late_waiting = { ...state(), ended: ended.ended };
answerLate({ ublock: off, ready: true });
await late;
out.startup_late = await atStartup;

// A disable reading whose answer never comes holds the startup only until its bound fires, and only once: the startup
// waits again later (once every fact is read, the welcome, its passwords step), and does not wait for it again.
timers.length = 0;
tab = newTab(true);
refreshed = tab.refresh();
ended = watch(refreshed);
pending.shift()({ ublock, ready: true });
await settle();
tab.readFilter(true); // management.onDisabled
pending.shift(); // its answer never comes
tab.answerTracking();
await settle();
out.startup_stuck = { ended: ended.ended, bounds: timers.map(timer => timer.ms) };
for (const timer of timers) timer.f();
await settle();
out.startup_stuck_bound = { ended: ended.ended };
const again = watch(tab.refresh());
pending.shift()({ ublock, ready: true });
await settle();
out.startup_stuck_again = { ended: again.ended, bounds: timers.length };

// #1422: the page's own reading is dropped for an event's reading before any line is shown, and that reading does not
// answer: the startup waits for the line only until the bound fires, then goes on without it (the summary stays
// pending, the welcome lists no filter row); the line still comes when the reading ends.
timers.length = 0;
tab = newTab(false);
refreshed = tab.refresh();
ended = watch(refreshed);
const startup = { state: null };
started(tab, refreshed).then(seen => (startup.state = seen));
const answerUnread = pending.shift();
tab.readFilter(true); // management.onDisabled
const answerSilent = pending.shift(); // no answer until the bound has fired
answerUnread({ ublock, ready: true }); // sampled before the disable: dropped
await settle();
out.unread_waiting = { ...state(), ended: ended.ended, bounds: timers.map(timer => timer.ms) };
for (const timer of timers) timer.f();
await settle();
out.unread_bound = { ...(startup.state ?? state()), ran: startup.state !== null, ended: ended.ended,
  bounds: timers.length };
answerSilent({ ublock: off, ready: true });
await settle();
out.unread_late = state();

// #1422: an event's reading that is dropped before any line is shown starts no bound: nobody waits for it, and a bound it
// started would cut the page's own wait short. Disabled, then enabled from another window: the disable event's reading
// ends first (dropped for the enable's), then the page's own (dropped too); the page's bound starts only then, and the
// startup waits within it for the enable event's reading.
timers.length = 0;
tab = newTab(false);
refreshed = tab.refresh();
ended = watch(refreshed);
const twoEvents = { state: null };
started(tab, refreshed).then(seen => (twoEvents.state = seen));
const answerOwn = pending.shift();
tab.readFilter(true); // management.onDisabled
const answerFirstEvent = pending.shift();
tab.readFilter(true); // management.onEnabled
const answerSecondEvent = pending.shift();
answerFirstEvent({ ublock: off, ready: true }); // dropped for the enable's reading
await settle();
out.event_dropped = { ...state(), ended: ended.ended, bounds: timers.map(timer => timer.ms) };
answerOwn({ ublock, ready: true }); // dropped too
await settle();
out.own_dropped = { ...state(), ended: ended.ended, bounds: timers.map(timer => timer.ms) };
answerSecondEvent({ ublock, ready: true });
await settle();
out.second_event = { ...(twoEvents.state ?? state()), ran: twoEvents.state !== null, ended: ended.ended };
console.log(JSON.stringify(out));
"""
)


def icon(flavour: str) -> dict:
    return {size: f"{BASE}icon_{size}{flavour}.png" for size in ("16", "32", "64")}


@requires_node
class FilterReadyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cases = {
            "no_button": None,
            "manifest_icon_only": {},  # its background has not set an icon yet
            "loading": {"icon": icon("-loading"), "badgeText": ""},
            "loading_with_warning": {"icon": icon("-loading"), "badgeText": "!"},  # requests went out unfiltered
            "filtering": {"icon": icon(""), "badgeText": ""},
            "theme_icons_loading": {
                "icon": {"16": {"light": f"{BASE}icon_16-loading.png", "dark": f"{BASE}icon_16-loading.png"}}
            },
            "theme_icons": {"icon": {"16": {"light": f"{BASE}icon_16.png", "dark": f"{BASE}icon_16.png"}}},
        }
        module = (SHELL / "modules" / "NulavioPrivacy.sys.mjs").as_uri()
        done = subprocess.run(["node", "--input-type=module", "-e", READY, module, json.dumps(cases)],
                              capture_output=True, text=True, timeout=60, check=True)  # fmt: skip
        cls.ready = json.loads(done.stdout)

    def test_it_filters_only_once_its_own_icon_is_back(self):
        self.assertEqual(self.ready["filtering"], True)
        self.assertEqual(self.ready["theme_icons"], True)

    def test_while_it_loads_its_lists_it_does_not_filter(self):
        for name in ("loading", "loading_with_warning", "theme_icons_loading"):
            self.assertIs(self.ready[name], False, name)

    def test_before_its_background_sets_an_icon_it_does_not_filter(self):
        self.assertIs(self.ready["manifest_icon_only"], False)
        self.assertIs(self.ready["no_button"], False)


@requires_node
class PrivateLineUntoldTest(unittest.TestCase):
    """#1369: whether the normal new tab still has to say that uBlock Origin runs in private windows."""

    @classmethod
    def setUpClass(cls):
        new = "nulavio.startpage.shellFirstTab"
        cases = {
            "new_profile": {"prefs": {new: True}},
            "left_with_the_defaults": {"prefs": {new: True, "nulavio.firstrun.done": "welcome,finished"}},
            "closed_the_welcome": {"prefs": {new: True, "nulavio.firstrun.done": ""}},
            "closed_a_step": {"prefs": {new: True, "nulavio.firstrun.done": "welcome,layout"}},
            "told": {"prefs": {new: True, "nulavio.firstrun.done": "finished,filter-private"}},
            "told_during": {"prefs": {new: True, "nulavio.firstrun.done": "welcome,filter-private"}},
            "older_profile": {"prefs": {}},
            "temporary": {"prefs": {new: True, "nulavio.profile.temporary": True}},
            "agent": {"prefs": {new: True}, "agent": True},
        }
        module = (SHELL / "modules" / "NulavioPrivacy.sys.mjs").as_uri()
        done = subprocess.run(["node", "--input-type=module", "-e", FIRSTRUN, module, json.dumps(cases)],
                              capture_output=True, text=True, timeout=60, check=True)  # fmt: skip
        cls.out = json.loads(done.stdout)

    def test_said_after_the_first_run_until_told(self):
        self.assertIs(self.out["new_profile"]["privateUntold"], True)
        left = self.out["left_with_the_defaults"]
        self.assertEqual((left["active"], left["privateUntold"]), (False, True), "the first run is over, not the line")
        self.assertIs(self.out["told"]["privateUntold"], False)
        told = self.out["told_during"]
        self.assertEqual((told["active"], told["privateUntold"]), (True, False), "told in the welcome: the run goes on")

    def test_closing_the_tab_is_not_a_way_out_of_the_first_run(self):
        # #1369 (review of 1870bedf): closing the welcome or a step records nothing, so the next new tab is the first
        # run's stage again, where the new tab's copy is not shown; the person is told there or after it.
        for name in ("closed_the_welcome", "closed_a_step"):
            start = self.out[name]
            self.assertEqual((start["active"], start["privateUntold"]), (True, True), name)

    def test_never_where_there_is_no_first_run(self):
        for name in ("older_profile", "temporary", "agent"):
            self.assertIs(self.out[name]["privateUntold"], False, name)

    def test_recording_it_ends_nothing_else(self):
        recorded = self.out["recorded"]
        self.assertEqual(recorded["done"], ["welcome", "finished", "filter-private"])
        self.assertIs(recorded["privateUntold"], False)
        self.assertEqual(self.out["recorded_pref"], "welcome,finished,filter-private")


@requires_node
class FilterPrivateWindowsTest(unittest.TestCase):
    """#1275: the welcome says uBlock Origin runs in private windows only when the engine says the policy grants it."""

    @classmethod
    def setUpClass(cls):
        active = {"active": True, "privateBrowsingAllowed": True}
        cases = {
            "not_installed": {"policy": None, "settings": None},
            "off": {"policy": {"active": False, "privateBrowsingAllowed": True}, "settings": {"private_browsing": True}},
            "by_policy": {
                "policy": {**active, "extension": {"version": "1.78.2"}},
                "settings": {"installation_mode": "normal_installed", "private_browsing": True},
            },
            "by_hand": {"policy": active, "settings": {"installation_mode": "normal_installed"}},
            "by_hand_no_policies": {"policy": active, "settings": None},
            "not_allowed": {"policy": {"active": True, "privateBrowsingAllowed": False}, "settings": {"private_browsing": False}},
            "unreadable": {"policy": active, "settings": "throws"},
            # The policy's entry is there before the policy has installed uBlock Origin.
            "not_installed_policy": {"policy": None, "settings": {"private_browsing": True}},
        }
        module = (SHELL / "modules" / "NulavioPrivacy.sys.mjs").as_uri()
        done = subprocess.run(["node", "--input-type=module", "-e", PRIVATE, module, json.dumps(cases)],
                              capture_output=True, text=True, timeout=60, check=True)  # fmt: skip
        read = json.loads(done.stdout)
        cls.private = {name: value["private"] for name, value in read.items()}
        cls.by_policy = {name: value.get("by_policy") for name, value in read.items()}
        cls.version = {name: value["version"] for name, value in read.items()}

    def test_its_version_is_the_running_extensions_own(self):
        # #1601: what the new tab says while the add-on manager cannot describe it yet.
        self.assertEqual(self.version["by_policy"], "1.78.2")
        self.assertIsNone(self.version["not_installed"])

    def test_granted_by_the_policy_is_told_apart_from_allowed_by_hand(self):
        self.assertEqual(self.private["by_policy"], "policy")
        self.assertEqual(self.private["by_hand"], "person")
        self.assertEqual(self.private["by_hand_no_policies"], "person")

    def test_nothing_is_said_where_it_does_not_run_there(self):
        for name in ("not_installed", "off", "not_allowed"):
            self.assertIs(self.private[name], False, name)
        self.assertIsNone(self.private["unreadable"], "a reading that fails is not a 'no'")

    def test_the_policy_s_grant_is_read_also_before_it_is_installed(self):
        # #1275 (recheck): the first run keeps the line's room from its first frame, before uBlock Origin is there.
        self.assertIs(self.by_policy["not_installed_policy"], True)
        self.assertIs(self.private["not_installed_policy"], False, "nothing runs yet: 'private' stays false")
        for name in ("by_policy", "off"):
            self.assertIs(self.by_policy[name], True, name)
        for name in ("not_installed", "by_hand", "by_hand_no_policies", "not_allowed"):
            self.assertIs(self.by_policy[name], False, name)
        self.assertIsNone(self.by_policy["unreadable"], "a reading that fails is not a 'no'")


@requires_node
class FilterLineBehaviourTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        newtab = (SHELL / "newtab" / "newtab.js").read_text(encoding="utf-8")
        cls.out = {}
        scripts = (PAGE, EARLY, EVENT, STARTING, EVENT_FIRST, NO_ROW, LATE, DRAWN, NO_POLICY, STARTUP)
        for script in (*scripts, LEFT_EARLY, TOLD_IN_WELCOME, TOLD_BEFORE, BACKGROUND):  # the last four: #1369
            done = subprocess.run(["node", "--input-type=module", "-e", script, newtab],
                                  capture_output=True, text=True, timeout=60, check=True)  # fmt: skip
            cls.out.update(json.loads(done.stdout))

    def test_an_install_the_add_on_manager_cannot_describe_yet_is_read_again(self):
        # #1601: without this the welcome of a new profile said "no filter installed" until the page was loaded again.
        before, starting, started = (self.out[name] for name in ("starting_before", "starting", "started"))
        self.assertEqual((before["line"], before["rereads"]), ("filterMissing", 0))
        self.assertEqual(starting["line"], "filterLoading 1.77.4")
        self.assertEqual(starting["rereads"], 1, "nothing reads the line again, and no event follows the install's")
        self.assertTrue(starting["note_hidden"])
        self.assertEqual(started["line"], "filterActive 1.77.4")
        self.assertFalse(started["note_hidden"])
        self.assertEqual(self.out["undescribed"]["line"], "filterLoading 1.77.4")

    def test_the_first_reading_is_not_announced(self):
        first = self.out["first"]
        self.assertEqual(first["line"], "filterLoading 1.77.4")
        self.assertEqual(first["said"], "", "the first reading is not a change (SPA-23)")
        self.assertTrue(first["open"], "a fact that needs attention opens the details")

    def test_a_reading_that_ends_late_does_not_put_loading_back(self):
        self.assertEqual(self.out["fast"]["line"], "filterActive 1.77.4")
        self.assertEqual(self.out["after_slow"]["line"], "filterActive 1.77.4")

    def test_the_change_to_active_is_announced_and_copied(self):
        after = self.out["after_slow"]
        self.assertEqual(after["said"], "Content filter: filterActive 1.77.4")
        self.assertEqual(after["copy"], "filterActive 1.77.4", "the first run's 'Tudo pronto' says it too")
        self.assertEqual(after["summary"], "protectionsAttention GPC")
        # The first run's "Tudo pronto" hides the details' card: its own status line says the change there.
        self.assertEqual(after["said_firstrun"], "Content filter: filterActive 1.77.4")

    def test_the_summary_waits_for_every_fact(self):
        early = self.out["before_facts"]
        self.assertEqual(early["line"], "filterActive 1.77.4")
        self.assertEqual(early["said"], "Content filter: filterActive 1.77.4")
        self.assertEqual(early["summary"], "", "a summary before the other facts are read would say they are on")
        self.assertEqual(self.out["facts"]["summary"], "protectionsAttention GPC")

    def test_a_reading_from_before_a_disable_never_shows_active(self):
        loading = self.out["loading"]
        self.assertEqual(self.out["old_ended"], loading, "the old reading ended after the event: not shown or said")
        disabled = self.out["disabled"]
        self.assertEqual(disabled["line"], "filterDisabled")
        self.assertEqual(disabled["said"], "Content filter: filterDisabled")
        # The welcome's row changes while the details' card is hidden: its own status line says it (#977).
        self.assertEqual(disabled["said_welcome"], "Content filter: filterDisabled")
        self.assertEqual(disabled["summary"], "protectionsAttention Content filter")
        self.assertEqual(self.out["uninstalled"]["line"], "filterMissing")
        self.assertEqual(self.out["again"]["line"], "filterActive 1.77.4")
        self.assertEqual(self.out["again"]["summary"], "protectionsOn")

    def test_the_welcome_row_follows_the_line_words_and_mark(self):
        for name, line, level in (
            ("disabled", "filterDisabled", "warn"),
            ("uninstalled", "filterMissing", "warn"),
            ("again", "filterActive 1.77.4", "ok"),
        ):
            self.assertEqual((self.out[name]["row"], self.out[name]["row_level"]), (f"Content filter: {line}", level))

    def test_the_private_windows_line_shows_only_while_the_row_says_active(self):
        # #1275: under the welcome's row only while it says "active"; gone while uBlock Origin loads, is off or is
        # missing, and back with "active", which the welcome's status line then says together with it.
        for name, hidden in (("loading", True), ("disabled", True), ("uninstalled", True), ("again", False)):
            self.assertIs(self.out[name]["note_hidden"], hidden, name)
            self.assertIs(self.out[name]["done_note_hidden"], hidden, name)
        self.assertEqual(self.out["again"]["said_welcome"], "Content filter: filterActive 1.77.4. firstrunFilterPrivate")
        self.assertEqual(self.out["disabled"]["said_welcome"], "Content filter: filterDisabled")

    def test_the_first_run_drawn_once_it_filters_says_it(self):
        before = self.out["drawn_before"]
        self.assertTrue(before["note_hidden"] and before["done_note_hidden"], "nothing drawn yet: nothing shown")
        self.assertEqual((self.out["drawn"]["row_level"], self.out["drawn"]["note_hidden"]), ("ok", False))
        self.assertTrue(self.out["drawn"]["done_note_hidden"], "'Tudo pronto' is not drawn yet")
        self.assertFalse(self.out["drawn_summary"]["done_note_hidden"])
        self.assertEqual(self.out["drawn_summary"]["said_firstrun"], "", "drawn with its card, not a change to say")

    def test_a_filter_that_arrives_after_the_welcome_is_drawn_is_said_there(self):
        # #1275 (independent review): on a new profile the welcome is drawn before the policy installs uBlock Origin.
        drawn = self.out["late_drawn"]
        self.assertEqual(drawn["line"], "filterMissing")
        self.assertTrue(drawn["note_hidden"] and drawn["done_note_hidden"], drawn)
        loading = self.out["late_loading"]
        self.assertTrue(loading["note_hidden"] and loading["done_note_hidden"], "not while it loads its lists")
        active = self.out["late_active"]
        self.assertEqual(active["line"], "filterActive 1.77.4")
        self.assertFalse(active["note_hidden"], "the welcome says it once uBlock Origin is active")
        self.assertFalse(active["done_note_hidden"], "and so does 'Tudo pronto'")
        # The welcome lists no filter row: its status line says the private-window line alone, not the row's change.
        self.assertEqual(active["said_welcome"], "firstrunFilterPrivate")
        self.assertEqual(active["said_firstrun"], "Content filter: filterActive 1.77.4. firstrunFilterPrivate")

    def test_the_line_follows_the_engine_s_word_on_private_windows(self):
        for name, hidden in (("late_by_hand", True), ("late_not_allowed", True), ("late_unreadable", True),
                             ("late_policy_again", False), ("late_disabled", True)):  # fmt: skip
            self.assertIs(self.out[name]["note_hidden"], hidden, name)
            self.assertIs(self.out[name]["done_note_hidden"], hidden, name)
        # The engine's word changes and the line does not: the private-window line alone is said when it comes back.
        self.assertEqual(self.out["late_policy_again"]["said_firstrun"], "firstrunFilterPrivate")
        self.assertEqual(self.out["late_policy_again"]["said_welcome"], "firstrunFilterPrivate")
        self.assertEqual(self.out["late_disabled"]["said_firstrun"], "Content filter: filterDisabled")

    def test_the_private_windows_line_keeps_its_room_where_the_policy_grants_it(self):
        # #1275 (recheck): the line comes in place, seconds after the welcome is drawn, so the facts and the hint under
        # it do not move while they are read (ADR 0010 item 5): its room is kept from the card's first frame while
        # it is hidden, and stays so when it hides again or a reading of the policy fails.
        for name in ("late_drawn", "late_loading", "late_active", "late_by_hand", "late_unreadable", "late_disabled"):
            self.assertIs(self.out[name]["note_room"], True, name)
            self.assertIs(self.out[name]["done_note_room"], True, name)
        self.assertIs(self.out["late_drawn"]["note_hidden"], True, "kept, not shown: uBlock Origin is not there yet")
        # No policy grant: no room, and nothing shown.
        for name in ("no_policy_drawn", "no_policy_active"):
            self.assertIs(self.out[name]["note_room"], False, name)
            self.assertIs(self.out[name]["done_note_room"], False, name)
            self.assertIs(self.out[name]["note_hidden"], True, name)

    def test_a_person_who_leaves_the_welcome_early_is_told_on_the_new_tab(self):
        # #1369: the welcome and "Tudo pronto" said it only while they were shown; one who left the welcome before
        # uBlock Origin was active saw neither. The normal new tab says it once uBlock Origin is active, until told.
        welcome = self.out["early_welcome"]
        self.assertEqual((welcome["note_hidden"], welcome["here_note_hidden"], welcome["recorded"]), (True, True, 0))
        left = self.out["early_left"]
        self.assertTrue(left["here_note_hidden"], "not before uBlock Origin is active (ADR 0010 item 5's rule)")
        self.assertEqual(left["recorded"], 0)
        self.assertFalse(left["here_note_room"], "the new tab keeps no room for it")
        loading = self.out["early_loading"]
        self.assertTrue(loading["here_note_hidden"], "not while it loads its lists")
        self.assertEqual(loading["recorded"], 0)
        active = self.out["early_active"]
        self.assertFalse(active["here_note_hidden"], "the normal new tab says it once uBlock Origin is active")
        self.assertEqual(active["said"], "Content filter: filterActive 1.77.4. firstrunFilterPrivate")
        self.assertEqual((active["recorded"], active["seen_on"]), (1, "here-filter-private"))
        again = self.out["early_again"]
        self.assertFalse(again["here_note_hidden"], "the tab that said it keeps it")
        self.assertEqual(again["recorded"], 1, "recorded once")

    def test_a_line_told_in_the_welcome_is_not_said_again_on_the_new_tab(self):
        # #1369: told on the stage, recorded there; the new tab that the same tab becomes does not repeat it.
        before = self.out["told_before_drawn"]
        self.assertTrue(before["here_note_hidden"], "never on the new tab while this tab is the first run's stage")
        self.assertEqual(before["recorded"], 0)
        self.assertEqual(self.out["told_drawn_hidden"]["recorded"], 0, "drawn in a card not shown: not told")
        welcome = self.out["told_welcome"]
        self.assertFalse(welcome["note_hidden"])
        self.assertEqual((welcome["recorded"], welcome["seen_on"]), (1, "firstrun-filter-private"))
        left = self.out["told_left"]
        self.assertTrue(left["here_note_hidden"], "said in the welcome: not again")
        self.assertEqual(left["recorded"], 1)

    def test_once_told_the_new_tab_does_not_say_it(self):
        told = self.out["told_already"]
        self.assertTrue(told["here_note_hidden"])
        self.assertEqual((told["recorded"], told["seen_on"]), (0, None))

    def test_a_tab_in_the_background_records_it_once_it_is_looked_at(self):
        background = self.out["background"]
        self.assertFalse(background["here_note_hidden"])
        self.assertEqual(background["recorded"], 0, "not told while nobody can see it")
        self.assertEqual(self.out["background_shown"]["recorded"], 1)

    def test_a_private_windows_line_that_goes_is_no_longer_said(self):
        # #1275 (recheck): the status lines said the private-window line when it came. Once it is hidden, a status
        # line still saying it would be read as true by a screen reader, with uBlock Origin off or not granted
        # private windows (#945): the engine's word changes with the line unchanged, and uBlock Origin is disabled.
        for name in ("late_by_hand", "late_not_allowed", "late_unreadable"):
            self.assertEqual(self.out[name]["said_welcome"], "", name)
            self.assertEqual(self.out[name]["said_firstrun"], "", name)
        # Disabled: "Tudo pronto" lists the filter and says its change; the welcome has no row, so it says nothing.
        self.assertEqual(self.out["late_disabled"]["said_firstrun"], "Content filter: filterDisabled")
        self.assertEqual(self.out["late_disabled"]["said_welcome"], "", "no row and the line gone: nothing left said")

    def test_a_first_line_shown_by_an_event_s_reading_is_summarised(self):
        self.assertEqual(self.out["first_dropped"]["line"], "…", "the first reading started before the event")
        self.assertEqual(self.out["first_dropped"]["summary"], "", "a fact not shown yet keeps the summary pending")
        # refresh() (so the ready mark and the welcome) waits for the line the event's reading shows (#977 round 2).
        self.assertFalse(self.out["first_dropped"]["ended"], "the dropped reading ended before any line was shown")
        self.assertEqual(self.out["first_ended"]["line"], "filterDisabled")
        shown = self.out["first_shown"]
        self.assertEqual(shown["line"], "filterDisabled")
        self.assertEqual(shown["said"], "", "the first line shown is not a change (SPA-23)")
        self.assertEqual(shown["summary"], "protectionsAttention Content filter")
        self.assertTrue(shown["open"])

    def test_the_startup_waits_for_a_pending_event_reading(self):
        # #985: the enable event's reading showed "active"; the disable event's is pending when the page's reading
        # ends. refresh() (so the summary, the ready mark and the welcome's rows) waits for it.
        self.assertEqual(self.out["startup_enabled"]["line"], "filterActive 1.77.4")
        dropped = self.out["startup_page_dropped"]
        self.assertEqual(dropped["line"], "filterActive 1.77.4", "the page's own reading was dropped")
        self.assertFalse(dropped["ended"], "refresh() ended while the disable event's reading was pending")
        self.assertEqual(dropped["summary"], "", "no summary from the line the pending reading replaces")
        startup = self.out["startup"]
        self.assertEqual(startup["line"], "filterDisabled")
        self.assertNotEqual(startup["summary"], "protectionsOn")
        self.assertEqual(startup["summary"], "protectionsAttention Content filter")
        self.assertFalse(startup["welcome_lists_filter"], "the welcome lists no filter row from the line before")
        self.assertTrue(startup["open"])

    def test_the_startup_checks_again_after_the_other_facts(self):
        # #985: the disable event comes after the page's reading has shown "active", while another fact is read.
        waiting = self.out["startup_late_waiting"]
        self.assertEqual(waiting["line"], "filterActive 1.77.4")
        self.assertFalse(waiting["ended"], "refresh() ended with the disable event's reading pending")
        self.assertEqual(waiting["summary"], "")
        late = self.out["startup_late"]
        self.assertEqual(late["summary"], "protectionsAttention Content filter")
        self.assertFalse(late["welcome_lists_filter"])

    def test_the_startup_wait_for_an_event_reading_is_bounded(self):
        stuck = self.out["startup_stuck"]
        self.assertFalse(stuck["ended"], "the wait holds while the reading is pending")
        self.assertEqual(stuck["bounds"], [1000], "one bound for the whole wait")
        self.assertTrue(self.out["startup_stuck_bound"]["ended"], "a reading that never answers does not hold the startup")
        again = self.out["startup_stuck_again"]
        self.assertTrue(again["ended"], "a reading the startup gave up on is not waited for again")
        self.assertEqual(again["bounds"], 1, "no second bound for the same reading")

    def test_a_dropped_reading_waits_for_the_first_line_within_the_bound(self):
        # #1422: the page's reading is dropped before any line is shown, for an event's reading that does not answer.
        waiting = self.out["unread_waiting"]
        self.assertEqual(waiting["line"], "…", "no line shown yet")
        self.assertFalse(waiting["ended"], "the startup waits for the line while the bound has not fired")
        self.assertEqual(waiting["bounds"], [1000], "the wait for the first line is bounded")
        bound = self.out["unread_bound"]
        self.assertTrue(bound["ended"], "the startup goes on once the bound fires (the ready mark waits on it)")
        self.assertTrue(bound["ran"], "the summary and the welcome's rows are drawn after the bound")
        self.assertEqual(bound["bounds"], 1, "one bound for the whole startup")
        self.assertEqual(bound["line"], "…")
        # The summary step runs, and keeps the summary pending without the line: never "protectionsOn" (#945).
        self.assertEqual(bound["summary"], "", "a fact not shown yet keeps the summary pending")
        self.assertFalse(bound["welcome_lists_filter"], "the welcome lists no filter row without a line")
        late = self.out["unread_late"]
        self.assertEqual(late["line"], "filterDisabled", "the line comes when the reading ends")
        self.assertEqual(late["said"], "", "the first line shown is not a change (SPA-23)")
        self.assertEqual(late["summary"], "protectionsAttention Content filter")
        self.assertTrue(late["open"])

    def test_a_dropped_event_reading_starts_no_bound(self):
        # #1422: only the page's own reading waits for the first line; an event's dropped reading starts no bound that
        # would end the page's wait before it began.
        dropped = self.out["event_dropped"]
        self.assertEqual(dropped["line"], "…", "no line shown yet")
        self.assertFalse(dropped["ended"])
        self.assertEqual(dropped["bounds"], [], "an event's dropped reading starts no bound")
        own = self.out["own_dropped"]
        self.assertEqual(own["line"], "…")
        self.assertFalse(own["ended"], "the page waits for the enable event's reading")
        self.assertEqual(own["bounds"], [1000], "the bound starts with the page's own wait")
        second = self.out["second_event"]
        self.assertTrue(second["ended"])
        self.assertTrue(second["ran"])
        self.assertEqual(second["line"], "filterActive 1.77.4")
        self.assertTrue(second["welcome_lists_filter"], "the welcome is drawn from the line the startup waited for")

    def test_a_welcome_without_the_filter_row_does_not_say_its_change(self):
        no_row = self.out["no_row"]
        self.assertEqual(no_row["line"], "filterActive 1.77.4")
        self.assertEqual(no_row["said"], "Content filter: filterActive 1.77.4")
        self.assertEqual(no_row["said_firstrun"], "Content filter: filterActive 1.77.4")
        self.assertEqual(no_row["said_welcome"], "", "the welcome lists no filter row: it does not announce one")

    def test_details_the_person_closed_stay_closed_until_something_new_needs_attention(self):
        self.assertFalse(self.out["after_slow"]["open"], "GPC was already named: the details stay closed")
        self.assertTrue(self.out["new_warning"]["open"], "tracking protection is new: the details open")


class FilterLineTest(unittest.TestCase):
    def test_the_new_tab_says_loading_and_not_active_until_it_filters(self):
        newtab = (SHELL / "newtab" / "newtab.js").read_text(encoding="utf-8")
        line = re.search(r"function showFilter\(ublock, ready\) \{\n(.*?)\n\}\n", newtab, re.S).group(1)
        branches = [b.strip() for b in line.split("\n") if b.strip().startswith(("if", "else"))][:4]
        self.assertEqual(
            branches,
            [
                'if (!ublock) show("filter", t("filterMissing"), "warn");',
                'else if (!ublock.enabled) show("filter", t("filterDisabled"), "warn");',
                'else if (ready === false) show("filter", t("filterLoading", [ublock.version]), "warn");',
                'else show("filter", t("filterActive", [ublock.version]), "ok");',
            ],
        )
        self.assertIn("setTimeout(", line)  # read again until it filters: a tab left open does not keep "loading"
        self.assertIn("filtering()", newtab.split("async function readFilter(")[1].split("showFilter(")[0])
        self.assertIn("readFilter()", newtab.split("async function refresh()")[1].split("Promise.all(PROVIDERS")[0])

    def test_a_tab_open_before_the_install_reads_the_line_again(self):
        newtab = (SHELL / "newtab" / "newtab.js").read_text(encoding="utf-8")
        listen = newtab.split("// A tab opened before")[1].split("async function refresh()")[0]
        for event in ("onInstalled", "onEnabled", "onDisabled", "onUninstalled"):
            self.assertIn(f'"{event}"', listen)
        self.assertIn("info?.id === UBLOCK_ID", listen)
        self.assertIn("readFilter(true)", listen, "an add-on event drops the readings that started before it (#945)")

    def test_the_startup_and_the_welcome_wait_for_the_filter_line(self):
        # #985: after every fact is read (the DNS too) the startup waits again before the summary; the welcome lists
        # its rows right after waiting, with nothing awaited in between.
        newtab = (SHELL / "newtab" / "newtab.js").read_text(encoding="utf-8")
        facts = newtab.split("const facts = Promise.allSettled([refresh(), showDns()])")[1].split("\n});\n")[0]
        self.assertLess(facts.index("await filterSettled();"), facts.index("factsRead = true;"))
        welcome = newtab.split("async function firstRun()")[1].split('getElementById("firstrun-facts").replaceChildren(')[0]
        self.assertEqual(welcome.rsplit("await ", 1)[1].split("(")[0], "filterSettled")
        refresh = newtab.split("async function refresh()")[1].split("\n}\n")[0]
        self.assertTrue(refresh.rstrip().endswith("await filterSettled();"), "refresh() ends once the line is settled")

    def test_the_welcome_row_names_its_fact(self):
        newtab = (SHELL / "newtab" / "newtab.js").read_text(encoding="utf-8")
        facts = newtab.split('getElementById("firstrun-facts").replaceChildren(')[1].split("firstrunNothingSent")[0]
        self.assertIn('"data-fact": key', facts)

    def test_the_private_windows_line_is_under_the_welcome_and_tudo_pronto(self):
        # #1275: hidden in the page, under the welcome's facts and under "Tudo pronto"'s summary; notePrivate() decides
        # (FilterLineBehaviourTest), with the engine's word read with every reading of the line, not once per draw.
        html = (SHELL / "newtab" / "newtab.html").read_text(encoding="utf-8")
        for section, note in (("firstrun-welcome", "firstrun-filter-private"), ("firstrun-done", "firstrun-done-filter-private")):
            here = html.split(f'id="{section}"')[1].split("</section>")[0]
            self.assertIn(f'<p class="hint" id="{note}" data-i18n="firstrunFilterPrivate" hidden></p>', here, section)
        newtab = (SHELL / "newtab" / "newtab.js").read_text(encoding="utf-8")
        reading = newtab.split("async function readFilter(")[1].split("\n}\n")[0]
        read = "filterPrivate = filter.private;\n  filterPrivateRoom ||= filter.privateByPolicy;\n  notePrivate();"
        self.assertIn(read, reading)
        drawn = newtab.split("async function firstRun()")[1]
        facts = drawn.split('getElementById("firstrun-facts").replaceChildren(')[1].split("const band")[0]
        self.assertIn("notePrivate();", facts)
        summary = drawn.split("async function fillSummary()")[1].split('getElementById("firstrun-start")')[0]
        self.assertIn("notePrivate();", summary.split('getElementById("firstrun-summary").replaceChildren(')[1])

    def test_the_new_tab_says_it_under_its_facts_until_told(self):
        # #1369: outside the details (closed by default, they would hide it), before the polite status line that says
        # it when it comes with the filter's change, and with the welcome's words.
        html = (SHELL / "newtab" / "newtab.html").read_text(encoding="utf-8")
        here = html.split('id="here"')[1].split("</section>")[0]
        note = '<p class="hint" id="here-filter-private" data-i18n="firstrunFilterPrivate" hidden></p>'
        self.assertIn(note, here)
        self.assertLess(here.index(note), here.index('<details class="more here__details"'))
        newtab = (SHELL / "newtab" / "newtab.js").read_text(encoding="utf-8")
        self.assertIn('"filter-now": "here-filter-private"', newtab.split("const PRIVATE_NOTES = ")[1].split(";")[0])
        drawn = newtab.split("async function firstRun()")[1]
        start = drawn.split("if (!start?.active)")[0]
        for line in ("privateUntold = start?.privateUntold === true;", "firstRunHere = Boolean(start?.active);",
                     "notePrivate();"):  # fmt: skip
            self.assertIn(line, start)
        stage = drawn.split("const show = step => {")[1].split("\n  };")[0]
        self.assertIn("firstRunHere = Boolean(step);\n    notePrivate();", stage)
        self.assertIn('document.addEventListener("visibilitychange", () => seePrivate());', newtab)
        # "Usar os padrões" does not count as told: only a line on screen does.
        skip = drawn.split('getElementById("firstrun-skip")')[1].split("leave();")[0]
        self.assertNotIn("filter-private", skip)

    def test_the_private_windows_line_keeps_its_room_while_hidden(self):
        # #1275 (recheck): a hidden line with data-keep-room keeps its box and is not seen or read (visibility), as
        # the stage's progress line and "Voltar" keep theirs; the shared [hidden] rule is !important, so this is too.
        css = (SHELL / "shared" / "pages.css").read_text(encoding="utf-8")
        rule = re.search(r"^\.firstrun \.hint\[data-keep-room\]\[hidden\] \{([^}]*)\}", css, re.M)
        self.assertTrue(rule, "no rule keeps the line's room")
        self.assertIn("display: block !important;", rule.group(1))
        self.assertIn("visibility: hidden;", rule.group(1))
        html = (SHELL / "newtab" / "newtab.html").read_text(encoding="utf-8")
        for section, note in (("firstrun-welcome", "firstrun-filter-private"), ("firstrun-done", "firstrun-done-filter-private")):
            # Inside a .firstrun card, where the rule applies.
            self.assertIn('<section class="card firstrun"', html.split(f'id="{section}"')[0].rsplit("\n", 1)[-1], section)
            self.assertIn(f'<p class="hint" id="{note}"', html.split(f'id="{section}"')[1].split("</section>")[0])

    def test_the_private_window_check_sees_the_welcome_drawn_before_the_filter(self):
        # tests/integration/test_filter_private_window.py (#1275 recheck): the late path is the one a person meets on a
        # new profile. The first window's welcome is read before the waits for uBlock Origin, and test_01b asserts on
        # that same welcome without navigating it, ahead of test_02, which navigates the first window's tab.
        source = (ROOT / "tests" / "integration" / "test_filter_private_window.py").read_text(encoding="utf-8")
        self.assertIn("def setUpClass(", source)
        setup = source.split("def setUpClass(")[1].split("\n    @classmethod")[0]
        self.assertIn("cls.m.execute(FIRST)", setup)
        self.assertIn("harness.wait_until(lambda: cls.engine() is not None", setup)
        self.assertLess(setup.index("cls.m.execute(FIRST)"), setup.index("cls.engine()"), "read before the waits")
        self.assertIn("def test_01b_", source)
        late = source.split("def test_01b_")[1].split("\n    def ")[0]
        # unittest runs the tests by name: test_01b after test_01 and before test_02.
        names = sorted(re.findall(r"^    def (test_\w+)\(", source, re.M))
        self.assertLess(names.index(next(n for n in names if n.startswith("test_01b_"))),
                        names.index(next(n for n in names if n.startswith("test_02_"))))  # fmt: skip
        self.assertNotIn("navigate(", late, "the welcome drawn first, not a new one")
        self.assertIn("self.skipTest(", late, "a run where the late path did not occur says so, never passes")
        for check in ('now["tops"], first["tops"]', 'now["said"], said', 'first["room"]', '"privateByPolicy"'):
            self.assertIn(check, late)

    def test_both_languages_say_where_it_is_turned_off(self):
        words = {
            "en": ("private windows", "every window", "☰ menu → Add-ons and themes"),
            "pt_BR": ("janelas privativas", "todas as janelas", "menu ☰ → Extensões e temas"),
        }
        for language, said in words.items():
            messages = json.loads((SHELL / "_locales" / language / "messages.json").read_text(encoding="utf-8"))
            for part in said:
                self.assertIn(part, messages["firstrunFilterPrivate"]["message"], language)
            # The same path as the line that says it is off (filterDisabled).
            self.assertIn(said[2], messages["filterDisabled"]["message"], language)

    def test_the_polite_status_line_is_outside_the_details(self):
        html = (SHELL / "newtab" / "newtab.html").read_text(encoding="utf-8")
        here = html.split('id="here"')[1].split("</section>")[0]
        status = re.search(r'<p class="visually-hidden" id="filter-now" role="status"></p>', here)
        self.assertIsNotNone(status)
        self.assertLess(status.start(), here.index('<details class="more here__details"'), "closed details hide it")
        self.assertNotIn("aria-live", here.split('<dl class="facts" id="status">')[1].split("</dl>")[0])

    def test_the_first_run_summary_has_its_own_polite_status_line(self):
        # While the first run is staged, the card with the details is display: none (pages.css), so out of the
        # accessibility tree: "Tudo pronto" says the filter's change in its own status line (OpenCodeReview on #939).
        html = (SHELL / "newtab" / "newtab.html").read_text(encoding="utf-8")
        done = html.split('id="firstrun-done"')[1].split("</section>")[0]
        self.assertIn('<p class="visually-hidden" id="firstrun-filter-now" role="status"></p>', done)

    def test_the_welcome_has_its_own_polite_status_line(self):
        # The welcome's filter row follows the line (#945) while the details' card is display: none: its change is
        # said in the welcome's own status line, empty at load (OpenCodeReview on #977).
        html = (SHELL / "newtab" / "newtab.html").read_text(encoding="utf-8")
        welcome = html.split('id="firstrun-welcome"')[1].split("</section>")[0]
        self.assertIn('<p class="visually-hidden" id="firstrun-welcome-filter-now" role="status"></p>', welcome)

    def test_the_welcome_row_check_skips_without_the_network_and_restores_the_filter(self):
        # tests/integration/test_newtab_ui.py test_10 (OpenCodeReview on #977): without addons.mozilla.org the policy
        # cannot install uBlock Origin, a skip unless the run requires the network; its cleanup must enable it again.
        source = (ROOT / "tests" / "integration" / "test_newtab_ui.py").read_text(encoding="utf-8")
        test = source.split("def test_10_")[1].split("\n    def ")[0]
        self.assertIn('os.environ.get("NULAVIO_REQUIRE_NETWORK") == "1"', test)
        self.assertIn("self.skipTest(", test)
        self.assertLess(test.index("self.skipTest("), test.index("self.filter_until("))
        self.assertIn("self.addCleanup(self.ublock_back_on)", test)
        back = source.split("def ublock_back_on(")[1].split("\n    def ")[0]
        self.assertIn("is True", back)
        self.assertIn("self.assertIs(", back)
        # A probe that fails is a failure with its error, never "not installed" and a skip (round 2).
        self.assertIn("harness.wait_until(self.ublock_there,", test)
        there = source.split("def ublock_there(")[1].split("\n    def ")[0]
        self.assertIn('"error" in', there)
        self.assertIn("self.fail(", there)
        # The Shell's messages are read on the Shell page: run alone, the tab may not be on it yet (round 2).
        self.assertLess(test.index("self.open()"), test.index('self.message("statusFilter")'))

    def test_the_shell_api_gives_the_new_tab_the_module_s_reading(self):
        schema = json.loads((SHELL / "experiments" / "privacy" / "schema.json").read_text(encoding="utf-8"))[0]
        self.assertIn("filter", [f["name"] for f in schema["functions"]])
        parent = (SHELL / "experiments" / "privacy" / "parent.js").read_text(encoding="utf-8")
        self.assertIn("filter: call(() => NulavioPrivacy.filter()),", parent)
        privacy = (SHELL / "modules" / "NulavioPrivacy.sys.mjs").read_text(encoding="utf-8")
        self.assertIn("filterReady(action.getContextData(null))", privacy)

    def test_the_measurement_reads_the_line_as_the_page_shows_it(self):
        # tests/integration/test_first_start_filter.py (OpenCodeReview round 2 on #939): an unreadable button (null)
        # leaves "active" on the page, so the probes count it as said; a button that throws is a sample, not an abort;
        # both browser traces run on a monotonic clock anchored to the test's; a change said before the watch counts.
        source = (ROOT / "tests" / "integration" / "test_first_start_filter.py").read_text(encoding="utf-8")

        def script(name: str) -> str:
            return source.split(f'\n{name} = """')[1].split('"""')[0]

        self.assertIn('"shell_says_active": ready is not False', source)
        self.assertNotIn('p["shell_ready"]', source.split("def finish(")[1])
        self.assertIn('icon = error ? "unreadable"', script("TRACE_START"))
        for sampler in ("TRACE_START", "LINE_WATCH"):
            self.assertNotIn("Date.now()", script(sampler), sampler)
            self.assertIn("performance.now()", script(sampler), sampler)
        self.assertIn("said_at_watch", script("LINE_TRACE"))
        self.assertIn('r["status_tab_said_at_watch"] or', source)

    def test_both_languages_say_it_loads_its_lists(self):
        words = {"en": "is loading its lists", "pt_BR": "carregando as listas"}
        for language, said in words.items():
            messages = json.loads((SHELL / "_locales" / language / "messages.json").read_text(encoding="utf-8"))
            self.assertIn(said, messages["filterLoading"]["message"], language)
            self.assertIn("$VERSION$", messages["filterLoading"]["message"], language)
            self.assertNotIn("ativo", messages["filterLoading"]["message"].lower(), language)


MEASUREMENT = ROOT / "tests" / "integration" / "test_first_start_filter.py"


def measurement_script(name: str) -> str:
    return MEASUREMENT.read_text(encoding="utf-8").split(f'\n{name} = """')[1].split('"""')[0]


# The measurement's two browser traces (tests/integration/test_first_start_filter.py, #946) run under Node on stand-ins
# for the window, the page, the add-on's policy and the engine's browserAction API. Each script gets a stray second
# argument, the test's clock as it used to be passed: a trace that still added it would be shifted by it.
TRACES = r"""
const [toolbar, line] = [process.argv[1], process.argv[2]];
const out = {};
let clock = 5000;
const runToolbar = (global, states, step = 100) => {
  const ticks = [];
  const win = { performance: { now: () => clock }, setInterval: f => ticks.push(f) };
  globalThis.Services = { wm: { getMostRecentWindow: () => win } };
  globalThis.ChromeUtils = { importESModule: () => ({ ExtensionParent: { apiManager: { global } } }) };
  // A state {restart: data} is a new start of the add-on: a new extension object, whose button gives that data (null
  // too: no button yet).
  const restarted = s => s !== null && typeof s === "object" && Object.hasOwn(s, "restart");
  let n = 0, extension = {};
  const policy = { active: true, get extension() { return extension; } };
  globalThis.WebExtensionPolicy = { getByID: () => policy };
  global.state = () => {
    const s = states[Math.min(n, states.length - 1)];
    return restarted(s) ? s.restart : s;
  };
  const restarts = new Set(states.flatMap((s, i) => (restarted(s) ? [i] : [])));
  new Function(toolbar)("uBlock0@raymondhill.net", 41.5);
  for (n = 1; n < 4; n++) { clock += step; if (restarts.has(n)) extension = {}; ticks[0](); }
  return win.nulavioFilterTrace;
};
const button = data => ({ browserActionFor() { return { action: { getContextData: () => data() } }; } });
const buttonOf = (states, step) => {
  const g = button(() => { const s = g.state(); if (s === "throw") throw new Error("busy"); return s; });
  return runToolbar(g, states, step);
};
out.missing_api = runToolbar({}, [null]);
out.no_button = runToolbar({ browserActionFor: () => undefined }, [null]);
out.throws = runToolbar({ browserActionFor() { throw new Error("gone"); } }, [null]);
const loading = { icon: { 16: "moz-extension://u/img/icon_16-loading.png" }, badgeText: "" };
const own = { icon: { 16: "moz-extension://u/img/icon_16.png" }, badgeText: "" };
out.changes = buttonOf([loading, loading, own]);
out.changes_fine = buttonOf([loading, loading, own], 100.4);
out.unreadable_between = buttonOf([loading, "throw", own]);
out.recovered = buttonOf([own, "throw", own]);
out.opened_own = buttonOf([own]);
out.restart_after_unreadable = buttonOf([own, "throw", { restart: loading }, own]);
out.restart_unreadable_twice = buttonOf([own, "throw", { restart: "throw" }, own]);
out.restart_without_data = buttonOf([own, { restart: null }, own]);

// The line: set up with what the page shows, then each step moves the clock and runs the page's timers, or changes the
// line and calls the page's observer (which a page calls after the script that changed it).
const runLine = (shown, steps) => {
  const dd = { dataset: shown ? { level: shown[0] } : {}, textContent: shown ? shown[1] : "…" };
  const ticks = [];
  let observed = null;
  globalThis.performance = { now: () => clock };
  globalThis.window = {};
  globalThis.setInterval = f => ticks.push(f);
  globalThis.document = { querySelector: () => dd, getElementById: () => ({ textContent: "" }) };
  globalThis.MutationObserver = class { constructor(f) { observed = f; } observe() {} };
  new Function(line)(41.5);
  for (const [ms, change] of steps) {
    clock += ms;
    if (change) {
      [dd.dataset.level, dd.textContent] = change;
      observed();
    } else {
      ticks.forEach(f => f());
    }
  }
  return window.nulavioLineTrace;
};
out.line = runLine(["warn", "loading"], [[100], [100], [1050.4, ["ok", "active"]]]);
out.line_unread = runLine(null, [[50, ["ok", "active"]]]);
console.log(JSON.stringify(out));
"""


@requires_node
class MeasurementTraceTest(unittest.TestCase):
    """The toolbar trace says what the Shell reads, and both traces keep their own clock, with the reading before each
    change, for the test to place."""

    @classmethod
    def setUpClass(cls):
        done = subprocess.run(["node", "--input-type=module", "-e", TRACES, measurement_script("TRACE_START"),
                               measurement_script("LINE_WATCH")], capture_output=True, text=True, timeout=60,
                              check=True)  # fmt: skip
        cls.out = json.loads(done.stdout)

    def test_an_engine_without_the_browser_action_api_is_unreadable_not_no_button(self):
        # The Shell's ublockReady() returns null there, so the line keeps the add-on manager's "active".
        first = self.out["missing_api"][0]
        self.assertEqual((first["icon"], first["error"]), ("unreadable", "no browserActionFor"))
        self.assertEqual(len(self.out["missing_api"]), 1, "it goes on sampling without a new entry")

    def test_no_button_from_a_readable_api_is_none(self):
        # The Shell's false: "loading".
        self.assertEqual(self.out["no_button"][0]["icon"], "none")
        self.assertNotIn("error", self.out["no_button"][0])

    def test_a_button_that_throws_is_unreadable_with_its_error(self):
        self.assertEqual(self.out["throws"][0]["icon"], "unreadable")
        self.assertIn("gone", self.out["throws"][0]["error"])

    def test_the_toolbar_trace_keeps_its_own_clock_and_the_sample_before(self):
        trace = self.out["changes"]
        self.assertEqual([(e["icon"], e["t"], e["after"]) for e in trace], [("loading", 0, None), ("own", 0.2, 0.1)])
        self.assertNotIn("at", trace[0], "the test places the trace on its own clock")

    def test_the_toolbar_trace_keeps_its_times_unrounded(self):
        # OpenCodeReview on #1000: rounding in the browser could shrink the span; placed() rounds outward.
        own = self.out["changes_fine"][-1]
        self.assertAlmostEqual(own["t"], 0.2008, places=6)
        self.assertAlmostEqual(own["after"], 0.1004, places=6)

    def test_an_unreadable_sample_does_not_say_when_the_icon_changed(self):
        # OpenCodeReview on #1000: the own icon may have come before the sample that could not read the button.
        trace = self.out["unreadable_between"]
        self.assertEqual([(e["icon"], e["after"]) for e in trace], [("loading", None), ("unreadable", 0), ("own", 0)])

    def test_a_button_read_again_as_it_was_has_no_sample_before(self):
        # OpenCodeReview round 3 on #1000: the own icon, a sample that throws, the own icon again. The last readable
        # sample already showed it, so the entry after the unreadable one bounds no change: no earliest.
        trace = self.out["recovered"]
        self.assertEqual([(e["icon"], e["after"]) for e in trace], [("own", None), ("unreadable", 0), ("own", None)])
        self.assertIsNone(trace_clock.placed(trace, [2.0, 2.1])[-1]["at"][0])

    def test_a_new_start_comes_after_the_sample_before_even_one_that_could_not_read_the_button(self):
        # OpenCodeReview round 1 on #1008: the sample at 0.1 could not read the button but still saw start 1, so
        # start 2 began after it, not after the last readable sample (0). The line said "active" between the two.
        trace = self.out["restart_after_unreadable"]
        got = [(e["start"], e["icon"], e["after"]) for e in trace]
        self.assertEqual(got, [(1, "own", None), (1, "unreadable", 0), (2, "loading", 0.1), (2, "own", 0.2)])
        line = [{"level": "ok", "after": 1.0, "at": [2.03, 2.07]}]
        c = trace_clock.line_vs_toolbar(line, trace_clock.placed(trace, [2.0, 2.0]))
        self.assertEqual((c["start"], c["running"], c["same_start"], c["starts"]), (1, [1, 1], True, 2))

    def test_an_icon_after_a_new_start_comes_after_the_sample_before_that_start(self):
        # OpenCodeReview round 2 on #1008: start 1 read at 0, unreadable at 0.1, start 2 unreadable at 0.2, its own
        # icon at 0.3. The sample at 0.1 still saw start 1, so start 2's own icon came after it, not after 0.
        trace = self.out["restart_unreadable_twice"]
        got = [(e["start"], e["icon"], e["after"]) for e in trace]
        self.assertEqual(got, [(1, "own", None), (1, "unreadable", 0), (2, "unreadable", 0.1), (2, "own", 0.1)])
        self.assertGreater(trace_clock.placed(trace, [2.0, 2.0])[-1]["at"][0], 2.05, "not after start 1's reading at 0")

    def test_a_new_start_whose_button_gives_no_data_yet_is_a_new_start(self):
        # OpenCodeReview round 2 on #1008: the stand-in's {restart: null} is a new start without a button yet.
        got = [(e["start"], e["icon"], e["after"]) for e in self.out["restart_without_data"]]
        self.assertEqual(got, [(1, "own", None), (2, "none", 0), (2, "own", 0.1)])

    def test_an_icon_already_shown_when_the_trace_began_has_no_sample_before(self):
        self.assertEqual([(e["icon"], e["after"]) for e in self.out["opened_own"]], [("own", None)])

    def test_the_line_trace_keeps_its_own_clock_and_the_reading_before(self):
        # The page's observer runs after the script that changed the line: the poll's last reading is the earliest.
        line = self.out["line"]
        self.assertEqual([(e["level"], e["after"]) for e in line], [("warn", None), ("ok", 0.2)])
        self.assertEqual(line[0]["t"], 0)
        self.assertAlmostEqual(line[1]["t"], 1.2504, places=6, msg="unrounded: rounding could shrink the span")
        self.assertNotIn("at", line[0])

    def test_a_line_without_a_level_when_the_watch_began_did_not_open_active(self):
        line = trace_clock.placed(self.out["line_unread"], [3.41, 3.56])
        self.assertEqual([(e["level"], e["after"]) for e in line], [("ok", 0)])
        self.assertFalse(trace_clock.line_vs_toolbar(line, [])["line_opened_active"])
        opened = trace_clock.placed(self.out["line"][:1], [3.41, 3.56])
        self.assertFalse(trace_clock.line_vs_toolbar(opened, [])["line_opened_active"], "it said 'loading'")
        active = [dict(self.out["line"][0], level="ok")]
        self.assertTrue(trace_clock.line_vs_toolbar(trace_clock.placed(active, [3.41, 3.56]), [])["line_opened_active"])


class MeasurementRecordTest(unittest.TestCase):
    """The measurement's startup sample and its record file (tests/lib/first_start_record.py, #913)."""

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="nulavio-record-unit-")))

    def test_a_startup_sample_that_failed_is_an_error(self):
        # FIRST_ANSWER stores {error: ...} when its promise rejects; such a run ended `complete: true` before.
        self.assertEqual(first_start_record.startup_error({"error": "TypeError: x"}), "TypeError: x")
        self.assertEqual(first_start_record.startup_error(None), "no reading: None")
        self.assertIsNone(first_start_record.startup_error({"active": None, "installs": ["STATE_DOWNLOADING"]}))
        self.assertIsNone(first_start_record.startup_error({"active": True, "installs": []}))

    def test_active_at_the_first_answer_is_that_answer_s_time(self):
        # #913: not the first poll of the add-on, after the first page's reading (up to ~30 s later).
        at = first_start_record.active_at_first_answer
        self.assertEqual(at({"active": True, "installs": []}, 1.84), 1.84)
        for sample in ({"active": False, "installs": []}, {"active": None, "installs": []}, {"error": "x"}, None):
            self.assertIsNone(at(sample, 1.84), sample)

    def test_the_pages_asked_for_while_it_held_requests_are_the_ones_judged(self):
        # #898: shaped like the recorded runs. The link's page came before the hold; 1.77.4 let two of the new tabs out.
        def asked(at: float, leaked: bool = False) -> dict:
            return {"asked": at, "leaked": leaked, "leaked_at": at + 0.5 if leaked else None}

        def button(icon: str, latest: float, start: int = 1) -> dict:
            return {"icon": icon, "at": [round(latest - 0.1, 2), latest], "start": start}

        held = first_start_record.asked_while_held
        trace = [button("none", 1.6, 0), button("loading", 2.4), button("own", 7.1), button("loading", 9.0)]
        probes = [asked(2.3, True), asked(2.4, True), asked(5.0), asked(8.0)]
        record = {"ublock_trace": trace, "first_page": asked(0.0, True), "probes": probes}
        self.assertEqual(held(record), probes[1:], "from the first loading icon, not the one of a later reload")
        # A new start of the add-on hides nothing of the one before (CodeRabbit on #1594). What was asked for between
        # its background's end and the next one's loading icon was held by neither.
        again = [*trace[:3], button("none", 7.2, 2), button("loading", 8.1, 2)]
        late = [*probes, asked(8.2, True)]
        self.assertEqual(held({**record, "ublock_trace": again, "probes": late}), [*probes[1:3], late[4]])
        # Asked for in the first start and let go after it was gone: no hold of uBlock Origin let it out.
        crossing = {"asked": 6.9, "leaked": True, "leaked_at": 7.4}
        self.assertEqual(held({**record, "ublock_trace": again, "probes": [*probes[1:3], crossing]}), probes[1:3])
        # A button read again after it could not be has no earliest moment: the start's first entry says when it began.
        regained = {"icon": "own", "at": [None, 7.6], "start": 2}
        unsteady = [*trace[:3], button("own", 7.2, 2), button("unreadable", 7.4, 2), regained]
        self.assertEqual(held({**record, "ublock_trace": unsteady}), probes[1:3])
        self.assertEqual(held({**record, "ublock_trace": [trace[0], button("own", 3.0)]}), [], "no loading icon seen")
        for unread in (None, {"unreadable": "x"}, [], [button("none", 1.6, 0), button("unreadable", 2.0)]):
            with self.assertRaisesRegex(AssertionError, "could not measure", msg=str(unread)):
                held({**record, "ublock_trace": unread})

    def names(self) -> list[str]:
        return sorted(p.name for p in self.dir.iterdir())

    def test_the_record_is_saved_under_its_name_and_nothing_else(self):
        name = first_start_record.save(self.dir, "link", "20261209T101500", {"complete": True, "case": "link"})
        self.assertEqual(name, "first-start-filter-link-20261209T101500.json")
        self.assertEqual(self.names(), [name], "no temporary file is left")
        self.assertEqual(json.loads((self.dir / name).read_text(encoding="utf-8")), {"complete": True, "case": "link"})
        plain = self.dir / "plain"
        plain.write_text("x")
        self.assertEqual((self.dir / name).stat().st_mode & 0o777, plain.stat().st_mode & 0o777, "as a plain write")

    def test_two_runs_saving_in_the_same_second_keep_both_records(self):
        # #913: the name had only the second, and the second run's record replaced the first's.
        first = first_start_record.save(self.dir, "welcome", "20261209T101500", {"run": 1})
        second = first_start_record.save(self.dir, "welcome", "20261209T101500", {"run": 2})
        self.assertEqual((first, second), ("first-start-filter-welcome-20261209T101500.json",
                                           "first-start-filter-welcome-20261209T101500-2.json"))  # fmt: skip
        self.assertEqual([json.loads((self.dir / n).read_text(encoding="utf-8"))["run"] for n in (first, second)], [1, 2])

    def test_a_write_that_fails_leaves_no_file_and_can_be_tried_again(self):
        # #913: `save` marked the record saved before writing it, so the cleanup never tried again.
        with mock.patch.object(first_start_record.os, "replace", side_effect=OSError("disk full")), \
                self.assertRaises(OSError):  # fmt: skip
            first_start_record.save(self.dir, "link", "20261209T101500", {"complete": True})
        self.assertEqual(self.names(), [], "neither a half-written record nor the reserved name")
        name = first_start_record.save(self.dir, "link", "20261209T101500", {"complete": True})
        self.assertEqual(name, "first-start-filter-link-20261209T101500.json")
        self.assertEqual(self.names(), [name])

    def test_a_record_that_cannot_be_written_takes_no_name(self):
        with self.assertRaises(TypeError):
            first_start_record.save(self.dir, "link", "20261209T101500", {"odd": object()})
        self.assertEqual(self.names(), [])

    def test_the_measurement_uses_them(self):
        # The integration module, which the unit suite cannot import (it looks for an engine): its wiring (#913).
        source = MEASUREMENT.read_text(encoding="utf-8")

        def method(name: str) -> str:
            return source.split(f"\n    def {name}(")[1].split("\n    def ")[0]

        save = method("save")
        self.assertIn("self.saved = save(self.artifacts, case, ", save, "marked saved only by the write's return")
        self.assertNotIn("write_text", save)
        started = method("started")
        self.assertIn('self.record["ublock_active_at"] = active_at_first_answer(sample, answered)', started)
        self.assertIn("error = startup_error(sample)", started)
        self.assertIn("raise AssertionError(", started.split("error = startup_error(sample)")[1])
        self.assertIn('installed = self.record.get("ublock_active_at")', method("wait_for_the_filter"))
        finish = method("finish")
        self.assertIn("asked_held = asked_while_held(r)\n", finish)
        self.assertIn('held = [e for e in asked_held if e["leaked"]]\n', finish)
        self.assertIn("self.assertEqual(held, [], ", finish)
        # The page given on the command line: its wait covers the longest hold measured (a control image at 31.0 s).
        held = int(re.search(r"\nHELD = (\d+)\n", source).group(1))
        self.assertGreaterEqual(held, 31)
        link = method("test_01_a_link_from_another_app_that_starts_the_browser")
        self.assertIn("self.server.count(control(n)) >= 1, timeout=HELD + READING)", link)


class MeasurementClockTest(unittest.TestCase):
    """How the measurement places a browser trace on the test's clock and orders two times (tests/lib/trace_clock.py,
    #946)."""

    def test_an_entry_spans_from_the_reading_before_to_its_own(self):
        base = [1.9, 1.95]  # the test's clock before the command was sent and after its answer came
        trace = trace_clock.placed([{"t": 5.1, "after": 5.0, "icon": "own"}], base)
        # 1.9 + 5.0 and 1.95 + 5.1, each widened by the browser clock's precision and rounded outward.
        self.assertEqual(trace[0]["at"], [6.89, 7.06])
        self.assertEqual(trace[0]["icon"], "own")

    def test_an_entry_no_reading_came_before_has_no_earliest(self):
        # The state was already there when its trace began: it did not turn inside the setup span.
        self.assertEqual(trace_clock.placed([{"t": 0, "after": None}], [3.41, 3.56])[0]["at"], [None, 3.57])

    def test_rounding_never_puts_the_latest_before_the_reading(self):
        # OpenCodeReview on #1000: the script ran at 3.5598 inside [3.55, 3.56] and read at 3.4404 on its own clock,
        # so at 7.0002 on the test's; and the earliest is no later than its reading before, at 3.55 + 3.4.
        at = trace_clock.placed([{"t": 3.4404, "after": 3.4}], [3.55, 3.56])[0]["at"]
        self.assertLessEqual(at[0], 3.55 + 3.4)
        self.assertGreaterEqual(at[1], 3.5598 + 3.4404)
        self.assertGreaterEqual(trace_clock.placed([{"t": 3.44, "after": 3.4}], [3.55, 3.56])[0]["at"][1], 7.0002)

    def test_rounding_keeps_a_bound_next_to_a_hundredth(self):
        # OpenCodeReview round 2 on #1000: the float-noise guard rounded 6.999999996 up to 7.0 before the floor, and
        # 7.000000004 down to 7.0 before the ceiling, so a span could leave out the reading it bounds.
        for x in (6.999999996, 7.000000004, 6.999999999999999, 7.000000000000001, 0.29, 3.562, 7.0, 0.0, -0.004):
            self.assertLessEqual(trace_clock.floor2(x), x, x)
            self.assertGreaterEqual(trace_clock.ceil2(x), x, x)
            self.assertLess(x - trace_clock.floor2(x), 0.0100001, x)
            self.assertLess(trace_clock.ceil2(x) - x, 0.0100001, x)
        self.assertEqual([trace_clock.floor2(6.999999996), trace_clock.ceil2(7.000000004)], [6.99, 7.01])
        self.assertEqual([trace_clock.floor2(7.0), trace_clock.ceil2(7.0)], [7.0, 7.0])
        # The float-noise guard: without the inner round() these widen by a whole hundredth (1.11 and 0.28).
        self.assertEqual([trace_clock.ceil2(1.1), trace_clock.floor2(0.29)], [1.1, 0.29])
        at = trace_clock.placed([{"t": 0.002000004, "after": 0.002000004}], [6.999999996, 6.999999996])[0]["at"]
        self.assertLessEqual(at[0], 6.999999996 + 0.002000004 - trace_clock.SLACK)
        self.assertGreaterEqual(at[1], 6.999999996 + 0.002000004 + trace_clock.SLACK)

    def test_a_trace_that_could_not_be_read_stays_as_it_is(self):
        self.assertIsNone(trace_clock.placed(None, [0, 1]))
        self.assertEqual(trace_clock.placed({"unreadable": "x"}, [0, 1]), {"unreadable": "x"})

    def test_a_trace_whose_setup_answer_never_came_is_kept_unplaced(self):
        # The cleanup still reads the samples when TRACE_START's answer was lost (OpenCodeReview on #1000).
        raw = [{"t": 0.1, "after": 0, "icon": "loading"}]
        self.assertEqual(trace_clock.placed(raw, None), raw)

    def test_times_closer_than_their_spans_are_unordered(self):
        order = trace_clock.order
        # #939's record: the line said "active" at 7.00 on the page's clock and the own icon came at 7.08.
        self.assertEqual(order([6.85, 7.01], [6.9, 7.05]), "unordered")
        self.assertEqual(order([6.85, 7.01], [7.02, 7.1]), "before")
        self.assertEqual(order([7.2, 7.3], [6.9, 7.05]), "after")
        self.assertEqual(order(7.0, [6.9, 7.05]), "unordered", "a fixture request inside a span")
        self.assertEqual(order(7.06, [6.9, 7.05]), "after")
        self.assertEqual(order(1.0, 2.0), "before")

    def test_a_span_with_no_earliest_is_before_nothing_it_could_follow(self):
        order = trace_clock.order
        self.assertEqual(order([7.2, 7.3], [None, 7.05]), "after", "an icon already shown by 7.05")
        self.assertEqual(order([6.0, 6.5], [None, 7.05]), "unordered")
        self.assertEqual(order([None, 6.5], [7.0, 7.1]), "before")

    def test_the_line_against_the_toolbar_uses_the_start_running_then(self):
        line = [{"level": "warn", "after": None, "at": [None, 3.57]}, {"level": "ok", "after": 6.0, "at": [9.4, 10.2]}]
        toolbar = [
            {"start": 1, "icon": "own", "after": None, "at": [None, 2.0]},
            {"start": 2, "icon": "loading", "after": 3.0, "at": [4.9, 5.1]},
            {"start": 2, "icon": "own", "after": 7.0, "at": [8.9, 9.1]},
        ]
        got = trace_clock.line_vs_toolbar(line, toolbar)
        compared = {"own_icon_at": [8.9, 9.1], "line_active_is": "after", "start": 2, "running": [2, 2],
                    "same_start": True}  # fmt: skip
        self.assertEqual(got, {"line_active_at": [9.4, 10.2], "line_opened_active": False, **compared,
                               "last": {"line_active_at": [9.4, 10.2], **compared}, "starts": 2})  # fmt: skip

    def test_an_active_line_from_one_start_is_not_set_against_the_next_start_s_icon(self):
        # #1007 (OpenCodeReview round 3 on #1000): the line said "active" after the own icon of start 1, then uBlock
        # Origin started again before the trace was read. Set against start 2's icon it read "before".
        line = [{"level": "warn", "after": None, "at": [None, 1.0]}, {"level": "ok", "after": 2.5, "at": [2.4, 3.1]}]
        toolbar = [
            {"start": 0, "icon": "none", "after": None, "at": [None, 0.9]},
            {"start": 1, "icon": "loading", "after": 1.0, "at": [0.9, 1.2]},
            {"start": 1, "icon": "own", "after": 1.8, "at": [1.7, 2.0]},
            {"start": 2, "icon": "loading", "after": 5.0, "at": [4.9, 5.2]},
            {"start": 2, "icon": "own", "after": 6.0, "at": [5.9, 6.2]},
        ]
        got = trace_clock.line_vs_toolbar(line, toolbar)
        self.assertEqual((got["line_active_is"], got["own_icon_at"]), ("after", [1.7, 2.0]))
        self.assertEqual((got["start"], got["running"], got["same_start"], got["starts"]), (1, [1, 1], True, 2))
        self.assertEqual(got["last"]["start"], 1, "the line never turned again in start 2")

    def test_each_active_of_the_line_names_its_own_start(self):
        # The line said "active" in start 1, went back to "loading" when uBlock Origin started again, then "active".
        line = [
            {"level": "ok", "after": 2.5, "at": [2.4, 3.1]},
            {"level": "warn", "after": 5.0, "at": [4.9, 5.3]},
            {"level": "ok", "after": 6.3, "at": [6.2, 6.6]},
        ]
        toolbar = [
            {"start": 1, "icon": "own", "after": 1.8, "at": [1.7, 2.0]},
            {"start": 2, "icon": "loading", "after": 4.7, "at": [4.6, 4.8]},
            {"start": 2, "icon": "own", "after": 6.5, "at": [6.4, 6.7]},
        ]
        got = trace_clock.line_vs_toolbar(line, toolbar)
        self.assertEqual((got["start"], got["line_active_is"]), (1, "after"))
        last = got["last"]
        self.assertEqual((last["line_active_at"], last["start"], last["own_icon_at"]), ([6.2, 6.6], 2, [6.4, 6.7]))
        self.assertEqual((last["line_active_is"], last["same_start"]), ("unordered", True))

    def test_a_line_that_said_active_near_a_new_start_says_it_may_be_another(self):
        # Start 2 began closer to the line's "active" than their spans: it may have been running then.
        line = [{"level": "ok", "after": 4.8, "at": [4.7, 5.1]}]
        toolbar = [
            {"start": 1, "icon": "own", "after": 1.8, "at": [1.7, 2.0]},
            {"start": 2, "icon": "loading", "after": 4.9, "at": [4.8, 5.0]},
        ]
        got = trace_clock.line_vs_toolbar(line, toolbar)
        self.assertEqual((got["start"], got["running"], got["same_start"]), (1, [1, 2], None))
        self.assertEqual(got["line_active_is"], "after")

    def test_a_line_that_said_active_before_any_start_is_set_against_the_first(self):
        # What #898 is about: the line said "active" before uBlock Origin had started at all.
        line = [{"level": "ok", "after": 0.5, "at": [0.4, 0.8]}]
        toolbar = [
            {"start": 0, "icon": "none", "after": None, "at": [None, 0.3]},
            {"start": 1, "icon": "loading", "after": 1.0, "at": [0.9, 1.2]},
            {"start": 1, "icon": "own", "after": 1.8, "at": [1.7, 2.0]},
        ]
        got = trace_clock.line_vs_toolbar(line, toolbar)
        self.assertEqual((got["start"], got["running"], got["same_start"]), (1, [0, 0], False))
        self.assertEqual(got["line_active_is"], "before")

    def test_a_start_without_its_own_icon_or_an_unplaced_trace_compares_nothing(self):
        line = [{"level": "ok", "after": 2.5, "at": [2.4, 3.1]}]
        loading = [{"start": 1, "icon": "loading", "after": 1.0, "at": [0.9, 1.2]}]
        got = trace_clock.line_vs_toolbar(line, loading)
        self.assertEqual((got["start"], got["own_icon_at"], got["line_active_is"]), (1, None, None))
        unplaced = [{"start": 1, "icon": "own", "after": 1.0}]  # TRACE_START's answer never came
        self.assertEqual(trace_clock.line_vs_toolbar(line, unplaced)["start"], None)
        for toolbar in (None, {"unreadable": "x"}, []):
            got = trace_clock.line_vs_toolbar(line, toolbar)
            self.assertEqual((got["start"], got["line_active_is"], got["starts"]), (None, None, 0), toolbar)

    def test_the_stderr_line_says_a_line_that_never_said_active_or_could_not_be_read(self):
        # OpenCodeReview round 3 on #1008: a line with no "active" reading printed "with no start to set it against
        # (line None)", though the toolbar trace had a start, and the line's "said 'active'" before it.
        toolbar = [{"start": 1, "icon": "own", "after": 1.0, "at": [0.9, 1.2]}]
        loading = [{"level": "loading", "after": None, "at": [None, 2.0]}]
        never = trace_clock.line_vs_toolbar(loading, toolbar)
        for c in (never, never["last"]):
            self.assertEqual(trace_clock.said_active(c, loading), "never said 'active' (own icon of start 1 at [0.9, 1.2])")
        unread = trace_clock.line_vs_toolbar(None, toolbar)
        self.assertEqual(trace_clock.said_active(unread, None), "its line could not be read (own icon of start 1 at [0.9, 1.2])")
        raw = [{"level": "ok", "after": 2.5}]  # LINE_WATCH's answer never came: the line is not placed
        self.assertEqual(trace_clock.said_active(trace_clock.line_vs_toolbar(raw, toolbar), raw),
                         "said 'active' at a time its trace could not place (own icon of start 1 at [0.9, 1.2])")  # fmt: skip
        line = [{"level": "ok", "after": 2.5, "at": [2.4, 3.1]}]
        self.assertEqual(trace_clock.said_active(trace_clock.line_vs_toolbar(line, toolbar), line),
                         "said 'active' after the own icon of start 1 (line [2.4, 3.1], toolbar [0.9, 1.2];"
                         " running then [1, 1], same start)")  # fmt: skip
        self.assertEqual(trace_clock.said_active(trace_clock.line_vs_toolbar(line, None), line),
                         "said 'active' with no start to set it against (line [2.4, 3.1])")  # fmt: skip
        self.assertEqual(trace_clock.said_active(trace_clock.line_vs_toolbar(loading, None), loading), "never said 'active'")

    def test_the_stderr_line_says_a_start_that_never_showed_its_own_icon(self):
        # #913 (OpenCodeReview round 3 on #1008): the Shell said "active" on the add-on manager's word, the button
        # could not be read, and the start running then has no own icon: the line read "said 'active' None the own
        # icon of start 1 (line [...], toolbar None; ...)".
        line = [{"level": "ok", "after": 2.5, "at": [2.4, 3.1]}]
        for icon in ("unreadable", "loading"):
            toolbar = [{"start": 1, "icon": icon, "after": 1.0, "at": [0.9, 1.2]}]
            c = trace_clock.line_vs_toolbar(line, toolbar)
            self.assertEqual((c["own_icon_at"], c["line_active_is"]), (None, None), "the record is unchanged")
            for said in (trace_clock.said_active(c, line), trace_clock.said_active(c["last"], line)):
                self.assertEqual(said, "said 'active' with no own icon seen in start 1 (line [2.4, 3.1];"
                                       " running then [1, 1], same start)", icon)  # fmt: skip
                self.assertNotIn("None", said)

    def test_a_line_that_never_said_active_keeps_the_own_icon_of_the_last_start(self):
        # Round 3 on #1008 dropped what main kept for a line with no "active": the toolbar's own icon of the last
        # start, in the record (`own_icon_at`) and on the stderr line.
        loading = [{"level": "loading", "after": None, "at": [None, 2.0]}]
        toolbar = [
            {"start": 1, "icon": "own", "after": 1.0, "at": [0.9, 1.2]},
            {"start": 2, "icon": "loading", "after": 4.0, "at": [3.9, 4.2]},
            {"start": 2, "icon": "own", "after": 5.0, "at": [4.9, 5.2]},
        ]
        got = trace_clock.line_vs_toolbar(loading, toolbar)
        for c in (got, got["last"]):
            self.assertEqual((c["own_icon_at"], c["start"]), ([4.9, 5.2], 2), "the last start's own icon, as on main")
            self.assertEqual((c["line_active_is"], c["running"], c["same_start"]), (None, None, None))
            self.assertEqual(trace_clock.said_active(c, loading), "never said 'active' (own icon of start 2 at [4.9, 5.2])")
        no_own = trace_clock.line_vs_toolbar(loading, toolbar[:2])
        self.assertEqual((no_own["own_icon_at"], no_own["start"]), (None, 2))
        self.assertEqual(trace_clock.said_active(no_own, loading), "never said 'active' (start 2 showed no own icon)")

    def test_the_clock_helpers_load_without_the_harness(self):
        # Importing the integration module finds an engine (its skip asks for the Nulavio build) and sets the harness's
        # variables: the unit suite tests the arithmetic without either (OpenCodeReview on #1000).
        loaded = "sorted(m for m in ('harness', 'marionette', 'nulavio_launcher') if m in sys.modules)"
        probe = f"import sys, trace_clock; print({loaded})"
        done = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(LIB)!r}); {probe}"],
                              capture_output=True, text=True, timeout=60, check=True)  # fmt: skip
        self.assertEqual(done.stdout.strip(), "[]")
        source = MEASUREMENT.read_text(encoding="utf-8")
        self.assertIn("from trace_clock import", source)
        self.assertNotIn("\ndef placed(", source, "the integration module uses trace_clock's, not a copy")


if __name__ == "__main__":
    unittest.main()
