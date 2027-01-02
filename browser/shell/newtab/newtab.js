/* New tab: honest, live protection status read from the browser's own
   settings (no counters, no network). */

import { localize, t } from "../lib/i18n.js";
import { keyElements, nulavioKeys } from "../lib/keys.js";
import { engineHost, engineInSentence } from "../lib/names.js";
import { providerName, providerStatus } from "../lib/providers.js";
import { wireSettingsLinks } from "../lib/settings.js";
import { chip, confirmDialog, errorText, h, settleRadioChanges, stateBadge } from "../lib/ui.js";

const UBLOCK_ID = "uBlock0@raymondhill.net";
// Official extensions of the supported credential providers (browser/config/providers.json;
// tests/unit/test_shell.py keeps the two lists equal).
const PROVIDERS = [
  ["78272b6fa58f4a1abaac99321d503a20@proton.me", "Proton Pass"],
  ["keepassxc-browser@keepassxc.org", "KeePassXC-Browser"],
  ["{446900e4-71c2-419f-a6a7-df9c091e268b}", "Bitwarden"],
  ["{d634138d-c276-4fc8-924b-40a0ea21d284}", "1Password"],
];

function show(key, text, level = "ok") {
  const el = document.querySelector(`[data-status="${key}"]`);
  el.textContent = text;
  el.dataset.level = level; // "ok" | "warn" | "unknown": styled with icon + words, never colour alone
  // A copy of the line elsewhere on the page (the first run's "Tudo pronto") says the same (#898).
  for (const copy of document.querySelectorAll(`[data-copy="${key}"]`)) {
    copy.textContent = text;
  }
  // A row that names the fact (the first run's welcome) follows it, words and mark together (#945).
  for (const row of document.querySelectorAll(`[data-fact="${key}"]`)) {
    row.textContent = `${el.previousElementSibling.textContent}: ${text}`;
    row.dataset.level = level;
  }
}

async function setting(api) {
  try {
    return (await api.get({})).value;
  } catch {
    return undefined;
  }
}

function mode(value) {
  if (value === "always") return [t("stateAlways"), "ok"];
  if (value === "private_browsing") return [t("statePrivateOnly"), "warn"];
  if (value === "never") return [t("stateOff"), "warn"];
  return [t("stateUnknown"), "unknown"];
}

async function extension(id) {
  try {
    return await browser.management.get(id);
  } catch {
    return null; // not installed
  }
}

/* uBlock Origin as the Shell reads it (NulavioPrivacy.filter): `ready`, whether it filters yet (#898), false while it
   loads its lists and null when the Shell cannot tell (then the add-on manager's word stands, as before); and
   `private`, whether it runs in private windows too and by whose choice (#1275), null when that cannot be read; and
   `privateByPolicy`, whether the build's policy grants it that, readable before it is installed; and `running`, what
   the engine itself knows of it while it runs (readFilter(), #1601). */
async function filtering() {
  try {
    const filter = await browser.nulavioPrivacy?.filter();
    return { ready: filter?.ready ?? null, private: filter?.private ?? null, privateByPolicy: filter?.privateByPolicy === true,
      running: filter?.active && filter.version ? { enabled: true, version: filter.version } : null };
  } catch {
    return { ready: null, private: null, privateByPolicy: false, running: null };
  }
}

/* The content filter's line. On a new profile's first start uBlock Origin is active seconds before it filters:
   until its lists are in memory it only holds requests back (and up to 1.77.4 let them through unfiltered, R91), so
   it is "loading its lists", not "active", and the line is read again each second until it filters. */
let filterAgain = 0;
function showFilter(ublock, ready) {
  if (!ublock) show("filter", t("filterMissing"), "warn");
  else if (!ublock.enabled) show("filter", t("filterDisabled"), "warn");
  else if (ready === false) show("filter", t("filterLoading", [ublock.version]), "warn");
  else show("filter", t("filterActive", [ublock.version]), "ok");
  const loading = Boolean(ublock?.enabled) && ready === false;
  if (loading && !filterAgain) {
    filterAgain = setTimeout(() => {
      filterAgain = 0;
      readFilter();
    }, 1000);
  }
}

/* The first run's line that uBlock Origin runs in private windows too, which the person can only turn off in every
   window at once (#1275). Shown only while the content filter's line says it is active and the engine says the build's
   policy grants it (`private`: "policy"), as read with that line: on a new profile the policy installs uBlock Origin
   seconds after the welcome is drawn, so the engine's word is the one of the line's latest reading, not of the first
   frame. Under the welcome's facts once they are drawn, also when uBlock Origin arrived after them and they do not
   list it; under "Tudo pronto"'s summary once it is drawn. One that comes while its card is shown is said in that
   card's status line (readFilter()). firstRun() and fillSummary() call it once they have drawn.
   Where the build's policy grants it (`privateByPolicy`, read before uBlock Origin is installed), the line keeps its
   room while it is hidden (data-keep-room, pages.css), from the card's first frame: it comes in place, and nothing
   around it moves in a card the person may be reading (ADR 0010, item 5). Once read, that room stays: the policy
   does not change while the browser runs, and a reading that fails does not take it back.
   The normal new tab says it too (#1369), under its one line of facts, while the line has not yet been on screen in
   this profile (`privateUntold`, NulavioPrivacy.firstRun()): a person who leaves the welcome before uBlock Origin is
   active ("Usar os padrões", "Configurar em 1 minuto" and "Começar a navegar" before it) meets it there, as every
   way out of the first run ends on the normal new tab. Closing the tab records nothing, so the next new tab is the
   first run's stage again, and the normal new tab says it once the person leaves that. Not while this tab is the
   first run's stage (`firstRunHere`), and not in a tab that has already shown it in the welcome or "Tudo pronto". It
   keeps no room: the new tab's line and details change with the filter's line anyway. Once a line is on screen in a
   tab that is shown, that is recorded (seePrivate()), and the new tabs opened after it no longer say it; the one that
   said it keeps it. */
let filterPrivate = null;
let filterPrivateRoom = false;
let privateUntold = false;
let firstRunHere = false;
let privateSeenOn = null;
const PRIVATE_NOTES = { "firstrun-welcome-filter-now": "firstrun-filter-private", "firstrun-filter-now": "firstrun-done-filter-private",
  "filter-now": "here-filter-private" };
function notePrivate() {
  const on = filterPrivate === "policy" && document.querySelector('[data-status="filter"]').dataset.level === "ok";
  const drawn = { "firstrun-filter-private": "#firstrun-facts li", "firstrun-done-filter-private": '[data-copy="filter"]' };
  for (const [id, drawnBy] of Object.entries(drawn)) {
    const note = document.getElementById(id);
    note.hidden = !(on && document.querySelectorAll(drawnBy).length > 0);
    if (filterPrivateRoom) {
      note.dataset.keepRoom = "";
    }
  }
  const here = privateUntold && !firstRunHere && (privateSeenOn === null || privateSeenOn === "here-filter-private");
  document.getElementById("here-filter-private").hidden = !(on && here);
  seePrivate();
}

/* The line counts as told once one of its copies is shown in a card on screen, in a tab the person is looking at
   (#1369): recorded once per tab, never taken back. A tab in the background records it when it is shown (the
   visibilitychange listener below). */
function seePrivate() {
  if (!privateUntold || privateSeenOn !== null || document.visibilityState !== "visible") {
    return;
  }
  const shown = Object.values(PRIVATE_NOTES).find(id => {
    const note = document.getElementById(id);
    return !note.hidden && !note.closest("[hidden]");
  });
  if (shown) {
    privateSeenOn = shown;
    browser.nulavioPrivacy?.firstRunDone(["filter-private"]).catch(() => {});
  }
}

/* One reading of the line, the only way it is read: a reading that ends after a newer one was shown is dropped, so
   a slow page read cannot put "loading" back over "active". A change after the first reading (the poll, an
   install, the first run reading again) is said once in the polite status line beside the details, and the summary
   follows it once every fact has been read (a summary before would say unread facts are on); the first reading is
   not said (SPA-23). The first run's welcome and "Tudo pronto" have their own status lines: the details' card is
   hidden meanwhile; the welcome says it only when it lists the filter's row. A reading for an add-on event (`newer`)
   drops every reading that started before it, also one that ends first: that one may have seen uBlock Origin before
   it was disabled or removed (#945). A dropped reading ends once a line is shown, so the page's own reading
   (refresh(), then the summary, the ready mark and the welcome) waits for the line (#977), for at most FILTER_WAIT
   as filterSettled() does: an event's reading that never answers does not hold them (#1422). The newest
   event's reading is `eventReading` until its answer comes: the line it is about to show replaces the one shown now,
   so the page's startup waits for it (filterSettled(), #985). */
let factsRead = false;
let filterReads = 0;
let filterShown = 0;
let lineShown;
const firstLine = new Promise(resolve => (lineShown = resolve));
let eventReading = null;
async function readFilter(newer = false) {
  const read = ++filterReads;
  let answered = null;
  if (newer) {
    filterShown = read;
    eventReading = { read, answer: new Promise(resolve => (answered = resolve)) };
  }
  const [described, filter] = await Promise.all([extension(UBLOCK_ID), filtering()]);
  // management.get() fails while an extension reads its manifest, and that is when the install's event comes: on a new
  // profile the line said "not installed" and no later event corrected it (#1601). While the engine says it runs, it is
  // starting: "loading", so the line is read again until the add-on manager describes it.
  const ublock = described ?? filter.running;
  const ready = described ? filter.ready : false;
  // What follows is synchronous: whoever waits for this answer runs once its line is shown (or it is dropped).
  answered?.();
  if (eventReading?.read === read) {
    eventReading = null;
  }
  if (read < filterShown) {
    // The page's own reading, dropped before any line was shown: wait for the one the newest event's reading shows,
    // for as long as filterSettled() waits for it (FILTER_WAIT), then go on without it; that reading still shows it
    // when it ends (#1422). Nobody waits for an event's dropped reading, so it starts no bound: one it started would
    // count from its own drop and end the page's wait early. Once a line is shown there is nothing to wait for.
    const unread = !newer && !document.querySelector('[data-status="filter"]').dataset.level;
    return unread ? Promise.race([firstLine, filterSettled()]) : firstLine;
  }
  filterShown = read;
  const line = document.querySelector('[data-status="filter"]');
  const before = line.dataset.level ? line.textContent : null;
  const note = id => document.getElementById(PRIVATE_NOTES[id]);
  const hiddenBefore = Object.keys(PRIVATE_NOTES).filter(id => note(id).hidden);
  showFilter(ublock, ready);
  filterPrivate = filter.private;
  filterPrivateRoom ||= filter.privateByPolicy;
  notePrivate();
  lineShown();
  // A private-window line that comes with this reading is said in its card's status line, after the line's change
  // when that card lists the filter (#1275). One that goes is no longer said there: a status line left saying it
  // would still be read as true, with uBlock Origin off or no longer granted private windows (#945).
  const came = hiddenBefore.filter(id => !note(id).hidden);
  const went = Object.keys(PRIVATE_NOTES).filter(id => !hiddenBefore.includes(id) && note(id).hidden);
  if (line.textContent === before) {
    for (const id of came) {
      document.getElementById(id).textContent = note(id).textContent;
    }
    for (const id of went) {
      document.getElementById(id).textContent = "";
    }
    return;
  }
  if (before !== null) {
    const said = `${line.previousElementSibling.textContent}: ${line.textContent}`;
    const welcomeRow = document.querySelectorAll('[data-fact="filter"]').length > 0;
    for (const id of ["filter-now", "firstrun-welcome-filter-now", "firstrun-filter-now"]) {
      const words = [...(id !== "firstrun-welcome-filter-now" || welcomeRow ? [said] : []),
        ...(came.includes(id) ? [note(id).textContent] : [])];
      if (words.length || went.includes(id)) {
        document.getElementById(id).textContent = words.join(". ");
      }
    }
  }
  // Also the first line shown, when the page's first reading was dropped for an event's (#945).
  if (factsRead) {
    summarise();
  }
}

/* The page's startup takes the line as an add-on event's reading leaves it: the summary, the ready mark and the
   welcome's choice of rows wait for the newest such reading that is pending, and for one that comes meanwhile, so none
   of them is drawn from a line that reading is about to replace (#985: uBlock Origin enabled, then disabled from
   another window, while the new tab reads its facts). The wait is bounded: a wait ends after FILTER_WAIT ms, and a
   reading it gave up on is not waited for again (the startup waits in several places), so one whose answer never comes
   holds the startup once; the line then changes when it ends, as any later change does. */
const FILTER_WAIT = 1000;
async function filterSettled() {
  if (!eventReading || eventReading.overdue) {
    return;
  }
  let late = false;
  let timer;
  const bound = new Promise(resolve => (timer = setTimeout(() => {
    late = true;
    resolve();
  }, FILTER_WAIT)));
  while (eventReading && !eventReading.overdue) {
    const waiting = eventReading;
    await Promise.race([waiting.answer, bound]);
    waiting.overdue = late;
  }
  clearTimeout(timer);
}

// A tab opened before the policy installed uBlock Origin (or while it is off) reads the line again when that changes.
for (const event of ["onInstalled", "onEnabled", "onDisabled", "onUninstalled"]) {
  browser.management[event]?.addListener(info => {
    if (info?.id === UBLOCK_ID) {
      readFilter(true);
    }
  });
}

// A tab opened in the background tells the private-window line once it is looked at (#1369).
document.addEventListener("visibilitychange", () => seePrivate());

async function refresh() {
  // Every new tab reads these; they are independent, so they go out together
  // (one round trip of latency instead of eight). Display order is unchanged.
  const [tracking, https, gpc, , providers, engineSaving] = await Promise.all([
    setting(browser.privacy.websites.trackingProtectionMode),
    setting(browser.privacy.network.httpsOnlyMode),
    setting(browser.privacy.network.globalPrivacyControl),
    readFilter(), // shows the content filter's line itself
    Promise.all(PROVIDERS.map(([id]) => extension(id))),
    setting(browser.privacy.services.passwordSavingEnabled),
  ]);
  show("tracking", ...mode(tracking));
  show("https", ...mode(https));

  show("gpc", gpc === undefined ? t("stateUnknown") : gpc ? t("gpcSent") : t("gpcNotSent"),
       gpc === undefined ? "unknown" : gpc ? "ok" : "warn");

  const active = PROVIDERS.filter((_, i) => providers[i]?.enabled).map(([, name]) => name);
  if (active.length) show("passwords", active.map(name => t("passwordsProvider", [name])).join(", "), "ok");
  else if (engineSaving) show("passwords", t("passwordsEngine"), "ok");
  else show("passwords", t("passwordsNone"), "warn");
  // An add-on event's reading that came while these were read (or that dropped the page's own reading) is about to
  // replace the line: whoever summarises after refresh() waits for it (#985).
  await filterSettled();
}

/* One line of facts (UX4): what needs attention, by name, or that the protections are on. No
   "tudo certo": a fact that could not be read says so. Details open by themselves when
   something needs attention. */
let warned = [];
function summarise() {
  const facts = [...document.querySelectorAll("#status [data-status]")].filter(dd => !dd.closest("[hidden]"));
  // A fact not shown yet (the filter's line while an add-on event's reading is pending, #945) keeps the summary
  // pending: a summary without it would say it is on. The reading that shows it summarises again.
  if (facts.some(dd => !dd.dataset.level)) {
    return;
  }
  const named = level => facts.filter(dd => dd.dataset.level === level).map(dd => dd.previousElementSibling.textContent);
  const [warn, unknown] = [named("warn"), named("unknown")];
  const summary = document.getElementById("here-summary");
  // Only a fact that comes to need attention opens them: one already named does not reopen details the person
  // closed (the filter that finishes loading while another fact still warns, #898).
  const newWarning = warn.some(name => !warned.includes(name));
  warned = warn;
  if (warn.length) {
    summary.dataset.level = "warn";
    summary.textContent = t("protectionsAttention", [warn.join(", ")]);
    if (newWarning) {
      document.getElementById("here-details").open = true;
    }
  } else if (unknown.length) {
    summary.dataset.level = "unknown";
    summary.textContent = t("protectionsUnknown", [unknown.join(", ")]);
  } else {
    summary.dataset.level = "ok";
    summary.textContent = t("protectionsOn");
  }
}

// "Você está em …" (Track B): this profile, its state in words and the rules that open sites here.
async function showHere() {
  const here = await browser.nulavioProfiles?.here?.();
  if (!here) {
    return;
  }
  const states = browser.extension.inIncognitoContext
    ? ["private"]
    : here.temporary
      ? ["temporary"]
      : here.protection === "unlocked"
        ? ["protected"]
        : [];
  const who = document.getElementById("here-who");
  const plain = !states.length && here.protection === "plain";
  who.replaceChildren(
    chip(here, "md"),
    h("span", { class: "here__label", text: t("whereLabel") }),
    h("strong", { class: "here__name", text: here.temporary ? t("profilesTemporary") : here.name }),
    ...states.map(stateBadge),
    // One term everywhere for a profile without a password (audit 2026-11 T3): a quiet badge.
    ...(plain ? [h("span", { class: "badge badge--quiet here__plain", text: t("profileUnprotected") })] : [])
  );
  who.hidden = false;
  if (here.routeCount) {
    const routes = document.getElementById("here-routes");
    routes.textContent = t("routesHere", [String(here.routeCount)]);
    routes.hidden = false;
    document.getElementById("here-sites").replaceChildren(...here.routes.map(site => h("li", { class: "mono", text: site })));
    document.getElementById("here-route-list").hidden = false;
  }
}

// UX3G N5: the label and the search use the same engine. The engine is read
// only after the profile's first-run search migration has settled, and a
// search made before then waits for it instead of guessing.
// #934: the engine as the page shows it: with Nulavio Search its id, name, provider and the host its searches go to,
// as `state()` gives them; without it, its name only.
let shownEngine = null;
// The engine in a sentence, as the placeholder names it.
let shownWords = "";
// #934: whether #search-error says that a search was refused because the engine changed, and so where searches go now.
let saidEngineChanged = false;

// Where searches go now, after a search was refused because the engine changed.
function engineChangedText() {
  return shownEngine ? t("searchEngineChanged", [shownWords]) : t("err_search_engine_changed");
}

// The engine the search goes to, and the keys of the curated providers: an engine that is not one of them is named
// with the host its searches go to (#828).
async function defaultEngine() {
  const managed = browser.nulavioSearch;
  if (managed) {
    // state() waits for the first-run migration, so the default is final.
    const { engines, providers } = await managed.state();
    const key = browser.extension.inIncognitoContext ? "isDefaultPrivate" : "isDefault";
    const engine = engines.find(each => each[key]) ?? engines.find(each => each.isDefault) ?? null;
    return { engine, curated: new Set((providers ?? []).map(provider => provider.key)) };
  }
  // Without Nulavio Search the engine's own list has no host: the name alone.
  const engines = await browser.search.get();
  const engine = engines.find(each => each.isDefault);
  return { engine: engine ? { name: engine.name } : null, curated: new Set() };
}

async function showEngine() {
  const { engine, curated } = await defaultEngine();
  shownEngine = engine ?? null;
  const input = document.getElementById("search-input");
  // The engine names itself: isolated, so direction controls in its name do not reorder the words (#796), and with its
  // host when it is not a curated provider, so two engines whose names read the same are told apart (#828).
  shownWords = shownEngine
    ? engineInSentence(shownEngine, { curated, withHost: (name, host) => t("engineNamedHost", [name, host]) })
    : "";
  input.placeholder = shownEngine ? t("searchWith", [shownWords]) : t("searchPlaceholder");
  // #934: that host also on a line of its own under the field, tied to it: the placeholder can be cut where the form is
  // narrow, and it goes away once something is typed. Not described by the line while it is hidden (a hidden element
  // named by aria-describedby is still read).
  const to = document.getElementById("search-to");
  const host = shownEngine ? engineHost(shownEngine, curated) : "";
  to.textContent = host ? t("chooseEngineHost", [host]) : "";
  to.hidden = !host;
  if (host) {
    input.setAttribute("aria-describedby", "search-to");
  } else {
    input.removeAttribute("aria-describedby");
  }
  // #934: once a refused search said where searches go now, the engine changing again (in another window) rewrites
  // that sentence with the line, so it never names an engine that searches no longer go to. The same words are not
  // written again, so the alert is not read out again for nothing.
  if (saidEngineChanged) {
    const error = document.getElementById("search-error");
    const said = engineChangedText();
    if (error.textContent !== said) {
      error.textContent = said;
    }
  }
}
const engineShown = showEngine().catch(() => {});

document.getElementById("search").addEventListener("submit", async event => {
  event.preventDefault();
  const text = document.getElementById("search-input").value.trim();
  if (!text) {
    return;
  }
  await engineShown;
  const error = document.getElementById("search-error");
  error.textContent = "";
  saidEngineChanged = false;
  const shown = shownEngine;
  if (browser.nulavioSearch && shown?.id) {
    // #934: by the engine's id and the host shown, in the one privileged call that sends the search: it is sent only
    // while the default engine is still that one, at that host. A search by name would go to whatever engine holds the
    // name by then (replaced in another window, or its address changed).
    try {
      await browser.nulavioSearch.search({ id: String(shown.id), host: String(shown.host ?? ""), text });
    } catch (e) {
      // Nothing was sent. The label and the line are read again, and the words say where a search goes now; the text
      // stays in the field, sent only when the person searches again. When that read fails, the page still shows the
      // engine just refused, so the words say only that the engine changed, without naming one.
      const read = await showEngine().then(() => true, () => false);
      saidEngineChanged = /search-engine-changed/.test(String(e?.message));
      if (!saidEngineChanged) {
        error.textContent = errorText(e);
      } else {
        error.textContent = read ? engineChangedText() : t("err_search_engine_changed");
      }
    }
  } else if (shown) {
    // Without Nulavio Search: the engine by the name the engine stores, never by the text shown.
    browser.search.search({ query: text, engine: shown.name, disposition: "CURRENT_TAB" });
  } else {
    browser.search.query({ text, disposition: "CURRENT_TAB" });
  }
});

// First-run layout choice (D-UX2): shown only on genuinely new profiles,
// synced live with Settings and native sidebar changes.
async function showLayoutChoice() {
  const api = browser.nulavioLayout;
  if (!api) {
    return;
  }
  const card = document.getElementById("layout-choice");
  const group = document.getElementById("layout-choice-options");
  const radios = [...group.querySelectorAll('input[name="newtab-layout"]')];
  const current = document.getElementById("layout-choice-current");
  const body = document.getElementById("layout-choice-body");
  const error = document.getElementById("layout-choice-error");
  const done = document.getElementById("layout-choice-done");
  const retry = document.getElementById("layout-choice-retry");
  const immersiveRow = document.getElementById("layout-choice-immersive-row");
  const immersive = document.getElementById("layout-choice-immersive");
  let revision = 0;
  let busy = false;
  let closed = false;
  let listening = false;
  // Keep the card mounted in this tab while the user previews presets by
  // keyboard or pointer so ArrowDown/ArrowUp never collapses the active control.
  let editingInThisTab = false;
  let dismissedInThisTab = false;
  let keyboard = null;

  // The arrangements Imersivo works with: the side tab list (with the tabs on top it is not built, #118).
  const IMMERSIVE_WITH = ["lateral", "focus"];
  const doneLabel = preset => (
    preset === "lateral" || preset === "top" || preset === "focus"
      ? t(`layoutChoiceKeep_${preset}`)
      : t("layoutChoiceDone")
  );
  const showUnavailable = err => {
    card.hidden = false;
    current.textContent = t("layoutUnavailable");
    error.textContent = errorText(err);
    for (const radio of radios) radio.disabled = true;
    // Out of sight and out of reach: nothing in the card can be changed while the layout cannot be read.
    immersiveRow.hidden = true;
    immersive.disabled = true;
    done.hidden = true;
    retry.hidden = false;
  };
  const render = state => {
    if (dismissedInThisTab || (!state.choicePending && !editingInThisTab)) {
      card.hidden = true;
      // The choice is settled (dismissed here, or no longer pending while the
      // sidebar is available and unlocked): this tab no longer follows layout
      // changes (every open new tab answered each one with a privileged state()
      // call). A choice hidden only because the sidebar is off or a pref is
      // locked can come back, so that tab keeps listening.
      const settled = dismissedInThisTab || (state.available && !state.locked);
      if (settled && !busy && !keyboard?.pending()) {
        unlisten();
      }
      return;
    }
    card.hidden = false;
    card.dataset.preset = state.preset;
    // QA B-2: "start with Lateral, you can keep it" only while the window is in Lateral.
    body.textContent = t(state.preset === "lateral" ? "layoutChoiceBody" : "layoutChoiceBodyOpen");
    current.textContent = !state.available ? t("layoutUnavailable") : state.locked ? t("layoutLocked")
      : t(`layoutCurrent_${state.preset}`);
    done.textContent = doneLabel(state.preset);
    // QA B-7: never disabled while a preset applies, so Tab from the radios still lands on it
    // (in visual order) instead of skipping to the next link; clicks wait on `busy`.
    done.disabled = !state.available || state.locked;
    done.setAttribute("aria-disabled", String(busy));
    done.hidden = false;
    retry.hidden = true;
    for (const radio of radios) {
      radio.checked = radio.value === state.preset;
      radio.disabled = busy || !state.available || state.locked;
    }
    // #240: Imersivo, with the arrangements where it works (the side tab list: Lateral and Foco; with the tabs on
    // top it is not built, #118). It follows the arrangement chosen, and shows what is set in this profile.
    const hide = !state.available || !IMMERSIVE_WITH.includes(state.preset);
    // Never hidden with the focus inside: the focus goes on to the main action, the next stop in the card.
    if (hide && !immersiveRow.hidden && immersiveRow.contains(document.activeElement)) {
      done.focus();
    }
    immersiveRow.hidden = hide;
    immersive.checked = Boolean(state.immersive?.on);
    // As the arrangements above it and as Settings' own switch: not while the layout is locked or cannot be read.
    immersive.disabled = busy || !state.available || state.locked || Boolean(state.immersive?.locked);
  };
  const refreshLayout = async () => {
    if (closed || busy || keyboard?.pending()) return;
    const request = ++revision;
    try {
      const state = await api.state();
      if (closed || busy || keyboard?.pending() || request !== revision) return;
      render(state);
    } catch (e) {
      if (closed || busy || request !== revision) return;
      if (!card.hidden || editingInThisTab) {
        showUnavailable(e);
      }
    }
  };
  const unlisten = () => {
    if (!listening) return;
    try {
      api.onChanged.removeListener(refreshLayout);
    } catch {
      // Context already tearing down.
    }
    listening = false;
  };
  const listen = async () => {
    if (listening) return true;
    try {
      api.onChanged.addListener(refreshLayout);
      listening = true;
      return true;
    } catch (e) {
      let shouldSurface = !card.hidden || editingInThisTab;
      if (!shouldSurface && !dismissedInThisTab) {
        try {
          const state = await api.state();
          shouldSurface = Boolean(state?.choicePending);
        } catch {
          shouldSurface = true;
        }
      }
      if (!closed && shouldSurface) {
        showUnavailable(e);
      } else if (!closed) {
        card.hidden = true;
      }
      return false;
    }
  };

  window.addEventListener("pagehide", () => {
    closed = true;
    revision++;
    if (listening) {
      try {
        api.onChanged.removeListener(refreshLayout);
      } catch {
        // Context already tearing down.
      }
      listening = false;
    }
  });
  window.addEventListener("pageshow", async event => {
    if (!event.persisted) return;
    closed = false;
    group.setAttribute("aria-busy", String(busy));
    if (await listen()) await refreshLayout();
  });
  group.addEventListener("change", event => {
    if (radios.includes(event.target)) {
      editingInThisTab = true;
      revision++;
      // UX3E QA N-1: the action names the selected layout at once, not after it applies.
      done.textContent = doneLabel(event.target.value);
      // The Imersivo row follows the choice at once too, as render() will leave it: Tab right after an arrow key
      // then never lands on a switch that is about to go (the focus would go with it, #403).
      immersiveRow.hidden = !IMMERSIVE_WITH.includes(event.target.value);
    }
  });
  keyboard = settleRadioChanges(group, async event => {
    const chosen = radios.find(radio => radio.checked);
    if (busy || !radios.includes(event.target) || !chosen) return;
    editingInThisTab = true;
    busy = true;
    revision++;
    group.setAttribute("aria-busy", "true");
    error.textContent = "";
    const focused = document.activeElement;
    for (const radio of radios) radio.disabled = true;
    done.setAttribute("aria-disabled", "true");
    current.textContent = t("layoutApplying");
    try {
      await api.apply(chosen.value);
    } catch (e) {
      if (!closed) error.textContent = errorText(e);
    } finally {
      busy = false;
      if (!closed) {
        group.setAttribute("aria-busy", "false");
        await refreshLayout();
        if (radios.includes(focused) && document.activeElement === document.body && !focused.disabled) {
          focused.focus();
        }
      }
    }
  });
  immersive.addEventListener("change", async () => {
    // The same switch as Settings' (NulavioLayout.setImmersive): one pref for this profile.
    editingInThisTab = true;
    error.textContent = "";
    try {
      await api.setImmersive(immersive.checked);
    } catch (e) {
      if (!closed) error.textContent = errorText(e);
    }
    if (!closed) await refreshLayout();
  });
  done.addEventListener("click", async () => {
    // A keyboard choice still waiting applies first, so "Manter …" keeps what is selected.
    if (keyboard?.pending()) await keyboard.flush();
    if (busy) return;
    busy = true;
    revision++;
    error.textContent = "";
    done.setAttribute("aria-disabled", "true");
    for (const radio of radios) radio.disabled = true;
    const hadFocusInside = card.contains(document.activeElement);
    try {
      await api.dismissChoice();
      dismissedInThisTab = true;
      editingInThisTab = false;
      card.hidden = true;
      if (hadFocusInside) {
        document.getElementById("search-input")?.focus();
      }
    } catch (e) {
      if (!closed) {
        error.textContent = errorText(e);
        busy = false;
        await refreshLayout();
        return;
      }
    }
    busy = false;
  });
  retry.addEventListener("click", async () => {
    error.textContent = "";
    if (await listen()) await refreshLayout();
  });
  // The first run's "Voltar": the card comes back in this tab with the arrangement in use, to change or to keep.
  reopenLayoutChoice = async () => {
    dismissedInThisTab = false;
    editingInThisTab = true;
    if (await listen()) await refreshLayout();
  };
  // …and when the first run ends with the card shown again but not answered again, it is put away as answered.
  settleLayoutChoice = () => {
    if (editingInThisTab && !busy) {
      editingInThisTab = false;
      dismissedInThisTab = true;
      card.hidden = true;
    }
  };

  if (await listen()) {
    await refreshLayout();
  }
}

// The first run's "Voltar" shows these two cards again after they were answered (set where each card is built).
let reopenLayoutChoice = null;
let settleLayoutChoice = null;
let dnsShownAgain = false;

// DNS (Nulavio build): how site names are looked up, and the one-time choice.
const DNS_SERVICES = { cloudflare: "dnsCloudflare", quad9: "dnsQuad9", mullvad: "dnsMullvad" };

async function showDns() {
  const privacy = browser.nulavioPrivacy;
  if (!privacy) {
    return;
  }
  const state = await privacy.dns();
  const row = document.getElementById("dns-status");
  row.hidden = false;
  if (state.choice === "system" || state.choice === "default") {
    show("dns", t(state.choice === "system" ? "dnsStatusSystem" : "dnsStatusDefault"), "ok");
  } else {
    show("dns", t(state.choice === "strict" ? "dnsStatusStrict" : "dnsStatusFallback"), "ok");
  }
  const card = document.getElementById("dns-choice");
  // Asked once; "Voltar" in the first run shows it again, with the resolver in use as the option checked.
  const asked = !state.chosen || dnsShownAgain;
  card.hidden = !asked;
  // The options follow what the resolver does now: the one in use is the one checked.
  card.dataset.encrypted = String(state.encryptedNow);
  if (!asked) {
    return;
  }
  const services = state.providers.map(provider => provider.id);
  const serviceName = id => t(DNS_SERVICES[id]);
  // The resolver answering now: one of the known services by name, any other by its address's host.
  const resolverNow = () => {
    if (DNS_SERVICES[state.resolver]) {
      return serviceName(state.resolver);
    }
    try {
      return new URL(state.resolverUri).host;
    } catch {
      return t("dnsCustom");
    }
  };
  const service = h("select", { class: "select", id: "dns-service" },
    ...services.map(id => h("option", { value: id, text: serviceName(id) })));
  const option = (value, title, note, { current = false, extra = null } = {}) => h("div", { class: "option", dataset: { value } },
    h("label", { class: "option__pick" },
      h("input", { type: "radio", name: "dns-option", value, ...(current ? { checked: "" } : {}) }),
      h("span", { class: "option__text" },
        h("span", { class: "option__title" }, h("span", { text: title }), current ? h("span", { class: "badge badge--quiet", text: t("dnsOptionNow") }) : null),
        h("span", { class: "hint", text: note }))),
    extra);
  const network = current => option("system", t(current ? "dnsOptionNetwork" : "dnsOptionNetworkPlain"), t("dnsOptionNetworkNote"), { current });
  const other = option("fallback", t(state.encryptedNow ? "dnsOptionOther" : "dnsOptionService"), t("dnsOptionServiceNote"), {
    extra: h("label", { class: "field option__extra" }, h("span", { class: "field__label", text: t("dnsOptionServiceLabel") }), service),
  });
  // What is in use now, in its own words (#142): the browser's default only while it is the default, and
  // "your network answers if it does not" only where that is so (not in strict mode).
  const keep = option(
    "keep",
    t(state.choice === "default" ? "dnsOptionKeep" : "dnsOptionKeepChosen"),
    t(state.choice === "strict" ? "dnsOptionKeepNoteStrict" : "dnsOptionKeepNote", [resolverNow()]),
    { current: true }
  );
  const options = document.getElementById("dns-options");
  options.replaceChildren(
    options.querySelector("legend"),
    ...(state.encryptedNow
      ? [keep, other, network(false)]
      : [network(true), other])
  );
  const error = document.getElementById("dns-choice-error");
  const done = async action => {
    error.textContent = "";
    try {
      await action();
    } catch (e) {
      error.textContent = errorText(e);
      return;
    }
    dnsShownAgain = false;
    card.hidden = true;
    await showDns();
  };
  // Nothing changes before the main action. Keeping the engine's encrypted default changes nothing either:
  // it only records that the person decided. The computer's resolver is set as "off by choice".
  document.getElementById("dns-apply").onclick = () => done(() => {
    const chosen = options.querySelector('input[name="dns-option"]:checked')?.value;
    if (chosen === "system") {
      return privacy.setDns({ choice: "system" });
    }
    return chosen === "fallback" ? privacy.setDns({ choice: "fallback", provider: service.value }) : privacy.dismissDnsChoice();
  });
  document.getElementById("dns-later").onclick = () => done(() => privacy.dismissDnsChoice());
}

// -- First run (audit 2026-11 FR-01) -------------------------------------------------------------
// In a genuinely new profile, one card at a time, alone on the page (the stage, ADR 0010): welcome,
// the layout and DNS cards, passwords, the default browser, a protected profile, then "all set".
// Each answer applies at once and is never asked again; a tab closed midway resumes at the first
// step not yet answered. Private windows, temporary profiles and AI Workspaces never see it
// (NulavioPrivacy.firstRun).
const QUESTIONS = ["layout", "dns", "passwords", "default-browser", "updates", "profile"];
const STEP_CARDS = {
  welcome: "firstrun-welcome",
  layout: "layout-choice",
  dns: "dns-choice",
  passwords: "firstrun-passwords",
  "default-browser": "firstrun-default",
  updates: "firstrun-updates",
  profile: "firstrun-profile",
  finished: "firstrun-done",
};
const FIRST_CONTROL = {
  welcome: "firstrun-start",
  layout: "layout-choice-done",
  dns: "dns-choice-heading",
  passwords: "firstrun-passwords-heading",
  "default-browser": "firstrun-default-make",
  updates: "firstrun-updates-heading",
  profile: "firstrun-profile-heading",
  finished: "firstrun-finish",
};
// What each manager is, in one line (its real state comes under it, as in Settings).
const PROVIDER_LINES = {
  builtin: "firstrunProviderBuiltin",
  "proton-pass": "firstrunProviderProton",
  keepassxc: "firstrunProviderKeepass",
  bitwarden: "firstrunProviderBitwarden",
  "1password": "firstrunProvider1Password",
};

async function firstRun() {
  const privacy = browser.nulavioPrivacy;
  if (!privacy?.firstRun || browser.extension.inIncognitoContext) {
    return;
  }
  const start = await privacy.firstRun().catch(() => null);
  // Whether the private-window line is still to be said (#1369): by the stage's cards while this tab is the first run,
  // and by the normal new tab once it is not.
  privateUntold = start?.privateUntold === true;
  firstRunHere = Boolean(start?.active);
  notePrivate();
  if (!start?.active) {
    return;
  }
  const layoutApi = browser.nulavioLayout;
  const connect = browser.nulavioConnect;
  const passwords = browser.nulavioPasswords;
  const done = new Set(start.done);
  const [layout, dns, defaultBrowser, here, vault, profileList, updates] = await Promise.all([
    layoutApi?.state().catch(() => null),
    privacy.dns().catch(() => null),
    connect?.defaultBrowserState?.().catch(() => null),
    browser.nulavioProfiles?.here?.().catch(() => null),
    browser.nulavioVault?.capabilities().catch(() => null),
    browser.nulavioProfiles?.list?.().catch(() => null),
    connect?.updatesState?.().catch(() => null),
  ]);
  const profileCount = profileList?.profiles?.length ?? 1;
  // The steps that apply here: asked now, or answered earlier in this same sequence (so "Etapa N de M"
  // keeps its numbers in a tab opened later).
  const applies = {
    layout: done.has("layout") || Boolean(layout?.choicePending),
    dns: done.has("dns") || dns?.chosen === false,
    passwords: true,
    "default-browser": done.has("default-browser") || defaultBrowser?.state === "available",
    // #241: an install from the packages, with the updates still off (never asked in a temporary profile).
    updates: done.has("updates") || Boolean(updates?.available && !updates.on && !here?.temporary),
    // Only where a protected profile can really be made, and only while this one has no password.
    profile: done.has("profile") || Boolean(vault?.storage && vault?.sodium && here?.protection === "plain" && !here.temporary),
  };
  const questions = QUESTIONS.filter(step => applies[step]);
  const order = ["welcome", ...questions, "finished"];
  const progress = document.getElementById("firstrun-progress");
  const backButton = document.getElementById("firstrun-back");
  const searchButton = document.querySelector("#search .button");
  let current = null;
  // After "Voltar", going on walks the steps in order again, up to the first one not answered yet.
  let walking = false;

  const pending = async step => {
    if (done.has(step)) {
      return false;
    }
    if (step === "layout") {
      return Boolean((await layoutApi.state().catch(() => null))?.choicePending);
    }
    if (step === "dns") {
      return (await privacy.dns().catch(() => null))?.chosen === false;
    }
    return true;
  };
  const record = async step => {
    done.add(step);
    await privacy.firstRunDone([step]).catch(() => {});
  };
  const show = step => {
    current = step;
    // The first run is a stage (ADR 0010): one centred card and nothing else; the new tab comes back when it ends.
    document.documentElement.toggleAttribute("data-stage", Boolean(step));
    for (const [name, id] of Object.entries(STEP_CARDS)) {
      const card = document.getElementById(id);
      card.toggleAttribute("data-gated", name !== step);
      if (card.classList.contains("firstrun")) {
        card.hidden = name !== step;
      }
    }
    const n = questions.indexOf(step);
    progress.hidden = n < 0;
    progress.textContent = n < 0 ? "" : t("firstrunProgress", [String(n + 1), String(questions.length)]);
    backButton.hidden = order.indexOf(step) <= 0; // nothing before the welcome
    // In the sequence the DNS card's main action goes on; alone on the new tab it saves.
    document.getElementById("dns-apply").textContent = t(step ? "firstrunContinue" : "dnsSave");
    // While a first-run card is the page's question, the search is not its main action.
    searchButton.classList.toggle("button--primary", !step);
    searchButton.classList.toggle("button--secondary", Boolean(step));
    // The private-window line: told once a card that shows it is on screen; the normal new tab's copy once it ends.
    firstRunHere = Boolean(step);
    notePrivate();
  };
  const leave = () => {
    // A card shown again by "Voltar" and left as it was is not a question any more.
    walking = false;
    settleLayoutChoice?.();
    if (dnsShownAgain) {
      dnsShownAgain = false;
      document.getElementById("dns-choice").hidden = true;
    }
    show(null);
    for (const id of Object.values(STEP_CARDS)) {
      document.getElementById(id).removeAttribute("data-gated");
    }
  };
  // Go to the first step not answered yet. Focus follows only when the person was in a first-run card
  // (on load the keyboard stays where the browser put it).
  const focusStep = () => {
    const control = document.getElementById(FIRST_CONTROL[current]);
    if (control?.matches("h2")) {
      control.tabIndex = -1; // a heading takes focus only from here, as a reading position
    }
    control?.focus();
  };
  // A step already answered, shown again with what was answered. Each answer applied at once and stays applied:
  // this is where it can be changed, with the same controls and the same rules as the first time.
  const showAgain = async step => {
    if (step === "finished") {
      await fillSummary();
    } else if (step === "layout") {
      await reopenLayoutChoice?.();
    } else if (step === "dns") {
      dnsShownAgain = true;
      await showDns();
    }
    show(step);
  };
  const advance = async (answered, { focus = false } = {}) => {
    const wasInside = focus || Object.values(STEP_CARDS).some(id => document.getElementById(id).contains(document.activeElement));
    const from = order.indexOf(current); // the step being left, when there is one
    if (answered) {
      await record(answered);
    }
    let next = "finished";
    for (const step of order) {
      if (step === "finished" || (await pending(step))) {
        next = step;
        break;
      }
      if ((step === "layout" || step === "dns") && !done.has(step)) {
        await record(step); // answered in its card (or in Settings): never asked again
      }
    }
    if (walking && from >= 0 && from + 1 < order.indexOf(next)) {
      await showAgain(order[from + 1]);
    } else {
      walking = false;
      if (next === "finished") {
        await fillSummary();
      }
      show(next);
    }
    if (wasInside) {
      focusStep();
    }
  };
  backButton.addEventListener("click", async () => {
    const at = order.indexOf(current);
    if (at <= 0) {
      return;
    }
    walking = true;
    await showAgain(order[at - 1]);
    focusStep();
  });

  // The band's own words for a profile's protection: protected only when it is known to be.
  const protectionWords = profile =>
    profile.protection === "unlocked" ? "bandProtectedShort" : profile.protection === "plain" ? "bandUnprotected" : "bandProtectionUnknown";
  const fact = key => document.querySelector(`#status [data-status="${key}"]`);
  const factLine = key => `${fact(key).previousElementSibling.textContent}: ${fact(key).textContent}`;
  // The filter's row is listed by the line as it is once no add-on event's reading is pending: an event that came
  // while the first run's own state was read may be about to replace it (#985).
  await filterSettled();
  document.getElementById("firstrun-facts").replaceChildren(
    // Tracking protection and HTTPS-Only are settings, read at once: listed as they are, also when one is off.
    // The content filter is installed in the first seconds of a new profile: listed here only once it is there,
    // and reported where it is checked again ("Tudo pronto" and the new tab) while it is not. A listed row follows
    // its fact (show()): a filter disabled or removed while the welcome is shown is not left "active" (#945).
    ...["tracking", "https", "filter"].filter(key => key !== "filter" || fact(key).dataset.level === "ok")
      .map(key => h("li", { "data-level": fact(key).dataset.level, "data-fact": key, text: factLine(key) })),
    h("li", { "data-level": "ok", text: t("firstrunNothingSent") })
  );
  // Under the facts: uBlock Origin runs in private windows too (#1275, notePrivate()). Not a fact of the list: it has
  // no mark of its own.
  notePrivate();
  // The band as it is in this window, drawn small: this profile, and its state in the band's own words.
  const band = (profile, state) => [chip(profile, "sm"), h("strong", { class: "miniwin__name", text: profile.name }), h("span", { class: "miniwin__state", text: state })];
  if (here) {
    const state = t(protectionWords(here));
    document.getElementById("firstrun-band").replaceChildren(...band(here, state));
    document.getElementById("firstrun-band-now").replaceChildren(...band(here, state));
    document.getElementById("firstrun-band-then").replaceChildren(
      ...band({ name: t("firstrunProfileExample"), color: here.color, avatar: "briefcase" }, t("bandProtectedShort")));
    document.getElementById("firstrun-profile-lead").textContent = t("firstrunProfileLead", [here.name]);
    // Not the first profile of this browser: the welcome is about this profile, whose choices are its own.
    if (profileCount > 1) {
      document.getElementById("firstrun-welcome-heading").textContent = t("firstrunWelcomeTitleProfile", [here.name]);
      document.querySelector("#firstrun-welcome .firstrun__lead").textContent = t("firstrunWelcomeLeadProfile");
    }
  } else {
    // Where the profile is not known to the page (a window started for one profile directory), nothing is drawn for it.
    document.querySelector("#firstrun-welcome .miniwin").hidden = true;
    document.querySelector("#firstrun-welcome .firstrun__caption").hidden = true;
  }

  // Passwords: one row per manager. "Usar" applies at once (an extension not yet installed asks first, with
  // the same words as Settings); "Continuar" goes on with whatever is in use.
  const providersList = document.getElementById("firstrun-providers");
  const passwordsError = document.getElementById("firstrun-passwords-error");
  const passwordsNow = document.getElementById("firstrun-passwords-now");
  async function showProviders() {
    await refresh().then(summarise).catch(() => {});
    passwordsNow.textContent = t("firstrunPasswordsNow", [fact("passwords").textContent]);
    const state = await passwords?.state().catch(() => null);
    providersList.setAttribute("aria-busy", "false"); // also when the read failed: nothing is loading any more
    if (!state) {
      return;
    }
    providersList.replaceChildren(...state.providers.map(item => {
      // Every manager that is active says so: choosing one does not turn another off, so two can be in use.
      const inUse = state.current === item.key || Boolean(item.extension?.enabled);
      const use = inUse ? null : h("button", { class: "button button--secondary", type: "button", text: t("passwordsUse"), "aria-label": t("firstrunProviderUse", [providerName(item)]) });
      use?.addEventListener("click", async () => {
        passwordsError.textContent = "";
        if (item.extension && !item.extension.installed) {
          const ok = await confirmDialog({
            title: t("passwordsConfirmTitle", [providerName(item)]),
            body: t("passwordsConfirmBody", [providerName(item), item.extension.pinned]),
            confirm: t("passwordsConfirmButton"),
          });
          if (!ok) {
            return;
          }
          passwordsNow.textContent = t("passwordsInstalling", [providerName(item)]);
        }
        providersList.setAttribute("aria-busy", "true");
        try {
          await passwords.choose(item.key);
        } catch (e) {
          passwordsError.textContent = errorText(e);
        }
        await showProviders();
        providersList.querySelector(`[data-provider="${item.key}"] .button`)?.focus();
      });
      return h("li", { class: "option option--row", dataset: { provider: item.key, inUse: String(inUse) } },
        h("div", { class: "option__text" },
          h("p", { class: "option__title" }, h("span", { text: providerName(item) }), inUse ? h("span", { class: "badge", text: t("passwordsInUse") }) : null),
          h("p", { class: "hint", text: t(PROVIDER_LINES[item.key] ?? "passwordsProvider", [providerName(item)]) }),
          // Its real state, once there is one to tell; what installing means is said by the confirmation.
          item.extension?.installed ? h("p", { class: "hint option__state", text: providerStatus(item) }) : null),
        use);
    }));
  }
  await showProviders();

  async function fillSummary() {
    await refresh().then(summarise).catch(() => {}); // read again: the filter may have arrived since the first frame
    const [layoutNow, dnsNow, defaultNow, updatesNow] = await Promise.all([
      layoutApi?.state().catch(() => null),
      privacy.dns().catch(() => null),
      applies["default-browser"] ? connect.defaultBrowserState().catch(() => null) : null,
      applies.updates ? connect.updatesState().catch(() => null) : null,
    ]);
    const presetKey = { lateral: "layoutLateral", top: "layoutTop", focus: "layoutFocus" }[layoutNow?.preset];
    // #240: Imersivo, when it is on, after the arrangement it goes with.
    const tabsValue = presetKey ? (layoutNow.immersive?.on ? `${t(presetKey)} · ${t("keyImmersive")}` : t(presetKey)) : null;
    const dnsKey = dnsNow ? { system: "dnsStatusSystem", default: "dnsStatusDefault", strict: "dnsStatusStrict" }[dnsNow.choice] ?? "dnsStatusFallback" : null;
    const hereNow = await browser.nulavioProfiles?.here?.().catch(() => null);
    const rows = [
      hereNow ? [t("firstrunSummaryProfile"), `${hereNow.name} · ${t(protectionWords(hereNow))}`] : null,
      tabsValue ? [t("firstrunSummaryTabs"), tabsValue] : null,
      dnsKey ? [t("dnsHeading"), t(dnsKey)] : null,
      [t("statusPasswords"), fact("passwords").textContent],
      [t("statusFilter"), fact("filter").textContent, "filter"], // kept current by show(): it may still be loading
      defaultNow ? [t("firstrunSummaryDefault"), t(defaultNow.state === "enabled" ? "firstrunDefaultIsNulavio" : "firstrunDefaultIsOther")] : null,
      updatesNow?.available ? [t("firstrunUpdatesTitle"), t(updatesNow.on ? "updatesOn" : "updatesOff")] : null,
    ].filter(Boolean);
    document.getElementById("firstrun-summary").replaceChildren(
      ...rows.map(([name, value, copy]) => h("div", {}, h("dt", { text: name }), h("dd", { text: value, "data-copy": copy })))
    );
    notePrivate(); // under the summary: said here also when uBlock Origin arrived after the welcome (#1275)
  }

  document.getElementById("firstrun-start").addEventListener("click", () => advance("welcome"));
  document.getElementById("firstrun-skip").addEventListener("click", async () => {
    // "Pular": everything stays as it is now; no first-run question comes back.
    if (layoutApi && (await pending("layout"))) {
      await layoutApi.dismissChoice().catch(() => {});
    }
    if (await pending("dns")) {
      await privacy.dismissDnsChoice().catch(() => {});
    }
    await privacy.firstRunDone(["welcome", ...QUESTIONS, "finished"]).catch(() => {});
    leave();
    document.getElementById("layout-choice").hidden = true;
    document.getElementById("dns-choice").hidden = true;
    document.getElementById("search-input").focus();
  });
  document.getElementById("firstrun-passwords-next").addEventListener("click", () => advance("passwords"));
  const make = document.getElementById("firstrun-default-make");
  make.addEventListener("click", async () => {
    const error = document.getElementById("firstrun-default-error");
    error.textContent = "";
    make.setAttribute("aria-busy", "true");
    try {
      await connect.setDefaultBrowser();
      await advance("default-browser");
    } catch (e) {
      error.textContent = errorText(e);
    } finally {
      make.removeAttribute("aria-busy");
    }
  });
  document.getElementById("firstrun-default-later").addEventListener("click", () => advance("default-browser"));
  // #241: polkit asks for the administrator's password; a dismissed prompt changes nothing and the card stays.
  // Where nothing can ask (no pkexec, no polkit agent), the card shows the command instead.
  const updatesOn = document.getElementById("firstrun-updates-on");
  const updatesByHand = state => {
    document.getElementById("firstrun-updates-code").textContent = state?.command ?? "";
    document.getElementById("firstrun-updates-command").hidden = !state?.command;
  };
  if (updates?.available && !updates.canAsk) {
    updatesByHand(updates);
    updatesOn.hidden = true;
  }
  updatesOn.addEventListener("click", async () => {
    const error = document.getElementById("firstrun-updates-error");
    error.textContent = "";
    updatesOn.setAttribute("aria-busy", "true");
    updatesOn.disabled = true;
    try {
      await connect.setAutomaticUpdates(true);
      updatesOn.hidden = true; // asked and done: shown again ("Voltar"), the card says so instead of asking again
      document.getElementById("firstrun-updates-said").hidden = false;
      document.getElementById("firstrun-updates-later").textContent = t("firstrunContinue"); // "Agora não" no longer fits
      if (current === "updates") {
        await advance("updates"); // a prompt answered late, after the person went on, moves nothing
      }
    } catch (e) {
      if (current === "updates") {
        error.textContent = errorText(e);
      }
      if (e?.message === "no-polkit") {
        updatesByHand(updates);
        updatesOn.hidden = true;
      }
    } finally {
      updatesOn.removeAttribute("aria-busy");
      updatesOn.disabled = false;
    }
  });
  document.getElementById("firstrun-updates-later").addEventListener("click", () => advance("updates"));
  // A protected profile is made in the Vault's own steps (password, recovery code), in its own tab:
  // this one goes on to "Tudo pronto" and is here when the person comes back.
  document.getElementById("firstrun-profile-create").addEventListener("click", async () => {
    await advance("profile");
    await browser.tabs.create({ url: browser.runtime.getURL("vault/create.html") });
  });
  document.getElementById("firstrun-profile-later").addEventListener("click", () => advance("profile"));
  document.getElementById("firstrun-finish").addEventListener("click", async () => {
    await record("finished");
    leave();
    document.getElementById("search-input").focus();
  });
  // The layout and DNS cards hide themselves once answered: then the next step comes.
  const answered = new MutationObserver(() => {
    if ((current === "layout" && document.getElementById("layout-choice").hidden)
      || (current === "dns" && document.getElementById("dns-choice").hidden)) {
      // Answered in its card: the next step takes the keyboard, even though the layout card sends it
      // to the search as it closes (QA R6-1).
      advance(null, { focus: true });
    }
  });
  for (const id of ["layout-choice", "dns-choice"]) {
    answered.observe(document.getElementById(id), { attributes: true, attributeFilter: ["hidden"] });
  }
  await advance(null);
}

// Search settings and Nulavio settings exist only where the Shell is built in (privileged API).
document.getElementById("search-settings").hidden = !browser.nulavioSearch;
document.getElementById("open-settings").hidden = !browser.nulavioSearch;
// One settings page (ADR 0008): these links open about:preferences at the pane they name.
wireSettingsLinks();

// UX6: Nulavio's keys in "Atalhos e ajuda", as the engine has them now.
async function showNulavioKeys() {
  const keys = await nulavioKeys();
  for (const row of document.querySelectorAll("#nulavio-keys li[data-command]")) {
    const shortcut = keys[row.dataset.command];
    row.hidden = !shortcut;
    row.querySelector(".keys__keys").replaceChildren(...keyElements(shortcut));
  }
}

localize();
showNulavioKeys().catch(e => console.error(e));
// UX3G N1: paint once, in the final shape. The page stays invisible (pages.css)
// until the first-run cards, the engine label and the "Você está em" line are
// known, so nothing moves after the first frame; a slow API never holds it longer than 400 ms.
const facts = Promise.allSettled([refresh(), showDns()]).then(async () => {
  await filterSettled(); // checked again once every fact is read: an event may have come while the DNS was read (#985)
  factsRead = true;
  summarise();
});
const layoutShown = showLayoutChoice();
const firstRunShown = Promise.allSettled([facts, layoutShown]).then(() => firstRun()).catch(e => console.error(e));
const shaped = Promise.allSettled([engineShown, facts, showHere(), layoutShown, firstRunShown]);
Promise.race([shaped, new Promise(resolve => setTimeout(resolve, 400))]).then(() => {
  document.documentElement.dataset.painted = "true";
  performance.mark("nv-painted"); // UX7: the new tab's time to its final shape (scripts/research/frame_scene.py)
});
browser.nulavioSearch?.onChanged.addListener(() => showEngine().catch(() => {}));
shaped.then(() => {
  document.documentElement.dataset.ready = "true";
});
