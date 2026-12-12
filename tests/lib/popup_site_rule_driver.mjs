// Runs the toolbar profile selector's "Always open <site> in this profile" (browser/shell/profiles/popup.js: renderSite
// and act) under Node, against the real NulavioRouting module (ruleFor, addRule) through a stand-in for its WebExtension
// bridge, and prints, as JSON, for each case: what the popup showed (the site line, the buttons), what it said after
// the click, the rules stored then, and where the real decide() (NulavioRouter) sends a link to the site from this
// profile and from another one. Used by tests/unit/test_popup_site_rule.py; no integration test clicks this button
// in the engine yet.
//
// #1141: with an exact-host rule for the site, the click added a domain rule, which the host rule still overrode.
//
//     node tests/lib/popup_site_rule_driver.mjs <popup.js> <NulavioRouting module> <NulavioRouter module>

import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import vm from "node:vm";

// -- stand-ins for the engine, as tests/lib/routing_open_in_driver.mjs plays them ---------------------------------

class URI {
  constructor(spec) {
    const url = new URL(spec);
    this.scheme = url.protocol.slice(0, -1);
    this.spec = url.href;
    this.asciiHost = url.hostname;
    this.displayHost = url.hostname;
  }
}
globalThis.Ci = { nsIURI: URI, nsITimer: { TYPE_ONE_SHOT: 0 } };

const prefs = new Map();
let uuids = 0;
globalThis.Services = {
  io: { newURI: spec => new URI(spec) },
  eTLD: { getBaseDomainFromHost: host => host.split(".").slice(-2).join(".") },
  prefs: {
    getBoolPref: (name, fallback) => prefs.get(name) ?? fallback,
    getIntPref: (name, fallback) => prefs.get(name) ?? fallback,
    getStringPref: (name, fallback) => prefs.get(name) ?? fallback,
    setStringPref: (name, value) => prefs.set(name, value),
    prefHasUserValue: name => prefs.has(name),
    clearUserPref: name => prefs.delete(name),
  },
  uuid: { generateUUID: () => ({ toString: () => `{00000000-0000-0000-0000-${String(++uuids).padStart(12, "0")}}` }) },
};

// The group: this profile (1), another (2) and a third (3), each by id and directory.
const GROUP = [
  { id: 1, name: "Here", path: "/profiles/current", isCurrent: true },
  { id: 2, name: "Other", path: "/profiles/other", isCurrent: false },
  { id: 3, name: "Third", path: "/profiles/third", isCurrent: false },
];

const stand = {
  NulavioProfiles: { availability: () => ({ available: true, reason: null }), ensureStore: async () => {} },
  SelectableProfileService: {
    getProfile: async id => GROUP.find(p => p.id === id) ?? null,
    trackPref: async () => {},
  },
};
globalThis.ChromeUtils = {
  generateQI: () => () => {},
  defineESModuleGetters(lazy, modules) {
    for (const name of Object.keys(modules)) {
      Object.defineProperty(lazy, name, {
        get: () => {
          if (!(name in stand)) {
            throw new Error(`no stand-in for ${name}`);
          }
          return stand[name];
        },
      });
    }
  },
};

// The module imports NulavioRouter by its resource:// address, which only the engine resolves: point that one import
// at the file and load the module from memory.
const [popupPath, routingPath, routerPath] = process.argv.slice(2);
const routerImport = 'from "resource://builtin-addons/nulavio-shell/modules/NulavioRouter.sys.mjs"';
const routingSource = readFileSync(routingPath, "utf-8");
if (routingSource.split(routerImport).length !== 2) {
  throw new Error("NulavioRouting no longer imports NulavioRouter once by its resource:// address");
}
const routerUrl = pathToFileURL(routerPath).href;
const { decide, RULES_PREF } = await import(routerUrl);
let NulavioRouting;
try {
  const loaded = routingSource.replace(routerImport, `from ${JSON.stringify(routerUrl)}`);
  ({ NulavioRouting } = await import(`data:text/javascript;base64,${Buffer.from(loaded).toString("base64")}`));
} catch (e) {
  // A stack here would print the whole module as its address.
  process.stderr.write(`NulavioRouting did not load: ${e?.name}: ${e?.message}\n`);
  process.exit(1);
}

// -- the popup's own code: act() and renderSite(), cut from popup.js ------------------------------------------------

const popup = readFileSync(popupPath, "utf-8");
const cut = (from, to) => {
  const start = popup.indexOf(from);
  const end = popup.indexOf(to, start);
  if (start < 0 || end < 0) {
    throw new Error(`popup.js no longer has ${from}`);
  }
  return popup.slice(start, end);
};
const sections = `${cut("async function act(", "/** A row's name")}\n${cut("async function renderSite(", "// -- the create sheet")}`;

// What crosses the bridge is a copy, and the schema (experiments/routing/schema.json) takes only its own properties.
const RULE_KEYS = new Set(["site", "match", "action", "profileId"]);
const copy = value => (value === undefined ? undefined : structuredClone(value));
const bridge = {
  async ruleFor(url) {
    return copy(NulavioRouting.ruleFor(url));
  },
  async addRule(rule) {
    const extra = Object.keys(rule).filter(key => !RULE_KEYS.has(key));
    if (extra.length) {
      throw new Error(`Unexpected property "${extra[0]}"`);
    }
    return NulavioRouting.addRule(copy(rule));
  },
  async removeRule(id) {
    return NulavioRouting.removeRule(id);
  },
};

function element(tag, attrs = {}) {
  const listeners = {};
  return {
    tag,
    attrs,
    textContent: attrs.text ?? "",
    hidden: false,
    children: [],
    classes: new Set(),
    classList: {
      toggle(name, on) {
        on ? this.owner.classes.add(name) : this.owner.classes.delete(name);
      },
    },
    addEventListener(type, fn) {
      listeners[type] = fn;
    },
    replaceChildren(...children) {
      this.children = children;
    },
    click() {
      return listeners.click?.();
    },
  };
}
const withOwner = el => {
  el.classList.owner = el;
  return el;
};

async function run({ url, rules }) {
  prefs.clear();
  prefs.set(RULES_PREF, JSON.stringify(rules));
  const page = {
    "site-rule": withOwner(element("p")),
    "site-actions": withOwner(element("div")),
    "site-section": withOwner(element("section")),
  };
  const said = [];
  const context = vm.createContext({
    browser: { nulavioRouting: bridge, tabs: { query: async () => [{ url }] } },
    document: { getElementById: id => page[id] },
    window: { close() {} },
    h: (tag, attrs, ...children) => Object.assign(withOwner(element(tag, attrs)), { children }),
    t: (key, args) => (args ? `${key}(${args.join("|")})` : key),
    announce: (text, kind = "ok") => said.push([kind, text]),
    errorText: e => `error:${e?.code ?? e?.message ?? e}`,
    console,
  });
  vm.runInContext(sections, context);
  const state = { available: true, profiles: structuredClone(GROUP) };
  await vm.runInContext("renderSite", context)(state);
  const buttons = page["site-actions"].children;
  const shown = {
    line: page["site-rule"].textContent,
    error: page["site-rule"].classes.has("form-error"),
    buttons: buttons.map(b => b.textContent),
    hidden: page["site-section"].hidden,
  };
  const always = buttons.find(b => b.textContent.startsWith("routingAlwaysHere"));
  if (always) {
    await always.click();
  }
  const stored = NulavioRouting.rules().map(({ id: _id, ...rule }) => rule);
  // As routing asks it: by this profile's id and directory (#1128).
  const where = currentProfileId => {
    const currentProfilePath = GROUP.find(p => p.id === currentProfileId).path;
    const rules = NulavioRouting.rules();
    const { action, profileId, reason, profilePath = null } = decide({ url, rules, currentProfileId, currentProfilePath });
    return { action, profileId, reason, profilePath };
  };
  return { shown, clicked: Boolean(always), said, rules: stored, here: where(1), fromOther: where(2) };
}

const URL_ = "https://www.bank.example/login";
const out = {
  // An exact-host rule sends the site to another profile (#1141).
  host_elsewhere: await run({
    url: URL_,
    rules: [{ id: "r", match: "host", value: "www.bank.example", action: "open-in", profileId: 2, profilePath: "/profiles/other" }],
  }),
  // The host rule's destination was deleted and this profile got its id (#1141 comment, since #1130): it reads as missing.
  host_missing: await run({
    url: URL_,
    rules: [{ id: "r", match: "host", value: "www.bank.example", action: "open-in", profileId: 1, profilePath: "/profiles/deleted" }],
  }),
  // An exact-host rule keeps the site where it is opened.
  host_stay: await run({ url: URL_, rules: [{ id: "r", match: "host", value: "www.bank.example", action: "stay" }] }),
  // A domain rule sends the site to another profile.
  domain_elsewhere: await run({
    url: URL_,
    rules: [{ id: "r", match: "domain", value: "bank.example", action: "open-in", profileId: 2, profilePath: "/profiles/other" }],
  }),
  // No rule for the site, with a rule for another host of the same domain beside it.
  none: await run({
    url: URL_,
    rules: [{ id: "r", match: "host", value: "mail.bank.example", action: "open-in", profileId: 3, profilePath: "/profiles/third" }],
  }),
  // The site's host rule already names this profile: nothing to offer but removing it.
  host_here: await run({
    url: URL_,
    rules: [{ id: "r", match: "host", value: "www.bank.example", action: "open-in", profileId: 1, profilePath: "/profiles/current" }],
  }),
};
console.log(JSON.stringify(out));
