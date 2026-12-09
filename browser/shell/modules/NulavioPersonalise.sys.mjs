/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at http://mozilla.org/MPL/2.0/. */

/* Nulavio's appearance options (UX6): window density, the accent, "Mais contraste", and the new
   tab's optional ambience with "Reduzir transparência" (D-UX10: solid everywhere else).
   shared/options.json declares each option once, with the one pref it writes and the pref value
   of each choice; this module writes nothing else, and tests/unit/test_personalisation.py proves
   that no declared pref is a protection. The colours themselves come from the token variants
   (docs/brand/tokens.json): the window and about: pages follow the pref through -moz-pref(), and
   Shell pages through the attributes lib/appearance.js sets from state().

   Never written here: the system's LookAndFeel prefs (ui.useAccessibilityTheme,
   ui.prefersReducedTransparency, browser.display.document_color_use). Those change what every
   website can see; "Mais contraste" only restyles Nulavio's own surfaces. */

const lazy = {};
ChromeUtils.defineESModuleGetters(lazy, {
  NetUtil: "resource://gre/modules/NetUtil.sys.mjs",
  clearTimeout: "resource://gre/modules/Timer.sys.mjs",
  setTimeout: "resource://gre/modules/Timer.sys.mjs",
});

const OPTIONS_URL = "resource://builtin-addons/nulavio-shell/shared/options.json";
/** The options this module writes (the others in the list have their own writers). */
export const APPEARANCE = Object.freeze(["density", "accent", "moreContrast", "newtabAmbience", "reduceTransparency", "hidePageTitle", "loadLine", "panelOpposite"]);
// What else this module writes for the settings page: one pref each, nothing about how things look (#221).
const OTHER = Object.freeze(["meetingLinks"]);
const SYSTEM_QUERIES = Object.freeze({
  // The browser window's own scheme: what the toolbar is drawn in (the background page's matchMedia, in a windowless
  // document, does not follow a desktop's scheme change: #368).
  dark: "(prefers-color-scheme: dark)",
  moreContrast: "(prefers-contrast: more)",
  forcedColors: "(forced-colors: active)",
  reducedTransparency: "(prefers-reduced-transparency: reduce)",
});

export class PersonaliseError extends Error {
  constructor(code) {
    super(code);
    this.name = "PersonaliseError";
    this.code = code;
  }
}

async function readOptions() {
  const text = await new Promise((resolve, reject) => {
    lazy.NetUtil.asyncFetch({ uri: OPTIONS_URL, loadUsingSystemPrincipal: true }, (stream, status) => {
      if (!Components.isSuccessCode(status)) {
        reject(new PersonaliseError("options-missing"));
        return;
      }
      resolve(lazy.NetUtil.readInputStreamToString(stream, stream.available(), { charset: "UTF-8" }));
    });
  });
  const list = JSON.parse(text).options.filter(o => APPEARANCE.includes(o.id) || OTHER.includes(o.id));
  return new Map(list.map(o => [o.id, Object.freeze(o)]));
}

// One read of the list for every caller, kept once it answered (a failed read is tried again by the next caller). Its
// waiters run in the order they asked: subscribe() asks before a state() asked after it, so its pref observers are in
// place before that state() reads a pref (#1378).
let options = null;

function load() {
  options ??= readOptions().catch(e => {
    options = null;
    throw e;
  });
  return options;
}

async function option(id) {
  const found = (await load()).get(id);
  if (!found || found.writer !== "NulavioPersonalise" || found.prefs.length !== 1) {
    throw new PersonaliseError("unknown-option");
  }
  return found;
}

// The engine reads browser.uidensity by whether it has a user value (gUIDensity): with none, short
// windows compact on top of the default value, so Automático is a default of Normal (0) and any other
// default (an administrator's lock writes the default branch) is that density.
const BY_USER_VALUE = new Set(["browser.uidensity"]);

function read(entry) {
  const [pref] = entry.prefs;
  if (!Services.prefs.prefHasUserValue(pref)) {
    if (BY_USER_VALUE.has(pref)) {
      const base = Services.prefs.getIntPref(pref, 0);
      const index = base === 0 ? entry.prefValues.indexOf(null) : entry.prefValues.indexOf(base);
      return index === -1 ? entry.default : entry.values[index];
    }
    // A locked value (an administrator's lockPref or policy) is the one in effect for prefs read by
    // value (Nulavio's, through -moz-pref); otherwise no user value is the default choice.
    if (!Services.prefs.prefIsLocked(pref)) {
      return entry.values[entry.prefValues.indexOf(null)];
    }
  }
  if (Services.prefs.getPrefType(pref) === Services.prefs.PREF_INVALID) {
    return entry.default;
  }
  let current;
  switch (Services.prefs.getPrefType(pref)) {
    case Services.prefs.PREF_INT:
      current = Services.prefs.getIntPref(pref);
      break;
    case Services.prefs.PREF_BOOL:
      current = Services.prefs.getBoolPref(pref);
      break;
    default:
      current = Services.prefs.getStringPref(pref);
  }
  const index = entry.prefValues.indexOf(current);
  // A value Nulavio does not offer (set elsewhere, e.g. about:config) reads as the default.
  return index === -1 ? entry.default : entry.values[index];
}

function systemWindow() {
  for (const win of Services.wm.getEnumerator("navigator:browser")) {
    if (!win.closed) {
      return win;
    }
  }
  return Services.appShell.hiddenDOMWindow;
}

export const NulavioPersonalise = {
  /** Every appearance option's current choice, which ones an administrator locked, and what the
      system already asks for (global LookAndFeel: the same in every window). */
  async state() {
    const list = await load();
    const out = { locked: {}, system: {} };
    for (const [id, entry] of list) {
      out[id] = read(entry);
      out.locked[id] = Services.prefs.prefIsLocked(entry.prefs[0]);
    }
    const win = systemWindow();
    for (const [name, query] of Object.entries(SYSTEM_QUERIES)) {
      out.system[name] = Boolean(win?.matchMedia(query).matches);
    }
    return out;
  },

  /** Set one option to one of its declared values; the default clears the pref. */
  async set(id, value) {
    const entry = await option(id);
    const index = entry.values.indexOf(value);
    if (index === -1) {
      throw new PersonaliseError("invalid-value");
    }
    const [pref] = entry.prefs;
    if (Services.prefs.prefIsLocked(pref)) {
      throw new PersonaliseError("personalise-locked");
    }
    const prefValue = entry.prefValues[index];
    if (prefValue === null) {
      Services.prefs.clearUserPref(pref);
    } else if (entry.prefType === "int") {
      Services.prefs.setIntPref(pref, prefValue);
    } else if (entry.prefType === "bool") {
      Services.prefs.setBoolPref(pref, prefValue);
    } else {
      Services.prefs.setStringPref(pref, prefValue);
    }
    return this.state();
  },

  /** Calls `listener` when an option's pref or the system's appearance changes, and only then: subscribing calls
      nothing by itself (#1378), so the Shell's persistent onChanged, subscribed again each time its event page is
      suspended, does not wake the page each time. A subscriber reads state() for what is in effect now, after
      subscribing (or in the same turn): a change from then on is announced. Returns unsubscribe. */
  subscribe(listener) {
    const changed = () => listener();
    let prefs = null;
    let gone = false;
    // look-and-feel-changed can come before the browser windows have their new scheme, and state() reads a window's: read
    // again once they have had time to restyle, so a desktop's scheme change is seen in both directions (#368).
    const timers = new Set();
    const appearance = () => {
      changed();
      for (const ms of [300, 1500]) {
        const timer = lazy.setTimeout(() => {
          timers.delete(timer);
          if (!gone) {
            changed();
          }
        }, ms);
        timers.add(timer);
      }
    };
    Services.obs.addObserver(appearance, "look-and-feel-changed");
    load().then(list => {
      if (gone) {
        return;
      }
      prefs = [...list.values()].map(entry => entry.prefs[0]);
      for (const pref of prefs) {
        Services.prefs.addObserver(pref, changed);
      }
    }, console.error);
    return () => {
      gone = true;
      for (const pref of prefs ?? []) {
        Services.prefs.removeObserver(pref, changed);
      }
      Services.obs.removeObserver(appearance, "look-and-feel-changed");
      for (const timer of timers) {
        lazy.clearTimeout(timer);
      }
    };
  },
};
