/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at http://mozilla.org/MPL/2.0/. */

/* Site exceptions in one place (docs/brand/ux-flows.md, flow C).

   The per-site panel is the engine's own trust panel (address bar): it shows
   the connection, what tracking protection blocked on the page (the engine's
   content-blocking log), a per-site switch and "clear cookies and site data".
   What the engine scatters over several dialogs is listed here: every site
   where a protection is off or relaxed, read from the engine's permission
   store, each removable. uBlock Origin keeps its own list of trusted sites;
   Nulavio opens uBlock Origin's own page for it and never edits its data. Of
   that data it reads one thing, which of its lists are switched on, to say
   in Settings whether a list that hides cookie notices is among them (the
   maintainer's decision of 2026-11-12: reading, never writing). */

/* Permission types listed, in the order shown. Each relaxes a protection for one site. */
export const TYPES = Object.freeze([
  "trackingprotection", // tracking protection off (normal windows)
  "trackingprotection-pb", // tracking protection off (private windows, this session)
  "https-only-load-insecure", // HTTPS-Only off
  "nulavio-timezone", // pages read the system's time zone, not UTC (NulavioFingerprinting.TIME_ZONE)
  "nulavio-allow-copy", // the site's pages cannot cancel copy, paste or the page menu (NulavioAllowCopy, #160)
  "cookie", // cookies always allowed, blocked or kept for the session
  "install", // may offer to install add-ons
  "popup", // pop-ups allowed
]);

const UBLOCK = "uBlock0@raymondhill.net";
/* The names of uBlock Origin's lists, written at build time from the registry of the pinned version
   (scripts/build/make_distribution.py --filter-lists): `cookies`, the ones that hide cookie notices (its
   registry's group "cookies"), and `others`, every other list it names. */
const FILTER_LISTS_URL = "resource://builtin-addons/nulavio-shell/shared/filter-lists.json";
/* uBlock Origin's own entry for the person's filters ("My filters"): in its selection by default, and no list.
   What the person wrote there is not read, so the answer below is about the lists and Settings words it so. */
const USER_FILTERS = "user-filters";

/**
 * Whether a list that hides cookie notices is switched on in uBlock Origin: true when one of the cookie-notice
 * lists is on; false when none is and every list that is on is one the registry names; null when a list that
 * is on has a name this build does not know (imported by the person, renamed, or newer than this build): such
 * a list may hide them, so nothing is said. Never an answer about what a page shows: the person's own filters
 * and the sites they trust are not looked at.
 */
export function cookieNotices(selected, { cookies, others }) {
  const on = selected.filter(key => key !== USER_FILTERS);
  if (on.some(key => cookies.includes(key))) {
    return true;
  }
  return on.every(key => others.includes(key)) ? false : null;
}

/** Set once a profile has received Nulavio's privacy defaults that only work as user values. */
export const PREF_SEEDED = "nulavio.privacy.seeded";

/**
 * Whether uBlock Origin filters the requests it sees, from the global state of its toolbar button (`globals`, the
 * engine's ExtensionActions data for every tab): true once it does, false while it does not yet (#898, R91).
 *
 * Its background sets the button's icon to its loading one (`img/icon_*-loading.png`) as soon as it starts, and
 * back to its own icon only when its request listener takes over (js/vapi-toolbar.js and, right after
 * webRequest.start() once its lists are in memory, js/start.js of the pinned 1.78.2). Before its background has set
 * any icon, the button shows the manifest's: nothing filters yet either. Meanwhile the pinned version holds a tab's
 * requests and then filters them; up to 1.77.4 it let those of a new profile's first start go out unfiltered (R91).
 * Either way it does not filter yet, so "active" waits for this.
 */
export function filterReady(globals) {
  if (!globals || !Object.hasOwn(globals, "icon")) {
    return false;
  }
  const { icon } = globals;
  const urls = Object.values(icon && typeof icon === "object" ? icon : {}).flatMap(entry =>
    typeof entry === "string" ? [entry] : Object.values(entry && typeof entry === "object" ? entry : {}));
  return !urls.some(url => /-loading\.png$/.test(String(url)));
}

const lazy = {};
ChromeUtils.defineESModuleGetters(lazy, {
  ExtensionParent: "resource://gre/modules/ExtensionParent.sys.mjs",
  ExtensionStorageIDB: "resource://gre/modules/ExtensionStorageIDB.sys.mjs",
  NetUtil: "resource://gre/modules/NetUtil.sys.mjs",
  NulavioGuard: "resource://builtin-addons/nulavio-shell/modules/NulavioGuard.sys.mjs",
  NulavioAI: "resource://builtin-addons/nulavio-shell/modules/NulavioAI.sys.mjs",
  NulavioLayout: "resource://builtin-addons/nulavio-shell/modules/NulavioLayout.sys.mjs",
});

/* The engine's own default permissions (permissions.manager.defaultsUrl): shown as built into the browser. */
function readDefaults() {
  const url = Services.prefs.getStringPref("permissions.manager.defaultsUrl", "");
  if (!url.startsWith("resource://")) {
    return Promise.resolve(new Set());
  }
  return new Promise(resolve => {
    lazy.NetUtil.asyncFetch({ uri: url, loadUsingSystemPrincipal: true }, (stream, status) => {
      if (!Components.isSuccessCode(status)) {
        resolve(new Set());
        return;
      }
      const text = lazy.NetUtil.readInputStreamToString(stream, stream.available(), { charset: "UTF-8" });
      const keys = new Set();
      for (const line of text.split("\n")) {
        const [kind, type, , origin] = line.trim().split(/\s+/);
        if (kind === "origin" && type && origin) {
          keys.add(`${type} ${origin}`);
        }
      }
      resolve(keys);
    });
  });
}

/** filterReady() for the running uBlock Origin; null when the engine's browserAction API cannot be read. */
function ublockReady(policy) {
  try {
    const browserActionFor = lazy.ExtensionParent.apiManager.global.browserActionFor;
    if (typeof browserActionFor !== "function") {
      return null;
    }
    // No button yet: its manifest entries are still being read, so its background has not started.
    const action = browserActionFor(policy.extension)?.action;
    return action ? filterReady(action.getContextData(null)) : false;
  } catch (e) {
    console.error("Nulavio Privacy: uBlock Origin's toolbar button could not be read", e);
    return null;
  }
}

/**
 * Whether the running uBlock Origin runs in private windows too (#1275): "policy" when the engine granted it from the
 * build's policy (`private_browsing` in its ExtensionSettings entry, scripts/build/make_distribution.py), which the
 * Add-ons page then offers no switch for, so it can only be turned off everywhere (read in the Firefox 161.0 source:
 * XPIDatabase.sys.mjs, permissions()); "person" when it was allowed there by hand; false when it does not.
 */
function ublockPrivate(policy) {
  try {
    if (!policy.privateBrowsingAllowed) {
      return false;
    }
    const settings = Services.policies?.getExtensionSettings(UBLOCK) ?? {};
    return "private_browsing" in settings ? "policy" : "person";
  } catch (e) {
    console.error("Nulavio Privacy: uBlock Origin's private-window permission could not be read", e);
    return null;
  }
}

/**
 * Whether the build's policy sets `private_browsing` for uBlock Origin (#1275), read from its ExtensionSettings entry,
 * which is there before the policy has installed it (the policy store, not the add-on: EnterprisePoliciesParent's
 * getExtensionSettings, read in the Firefox 159.0 source). The first run keeps the room of the line that says it from
 * its first frame, so that the line comes in place. null when the policies cannot be read.
 */
function ublockPrivateByPolicy() {
  try {
    return Services.policies?.getExtensionSettings(UBLOCK)?.private_browsing === true;
  } catch {
    return null;
  }
}

export class PrivacyError extends Error {
  constructor(code, message = code) {
    super(message);
    this.name = "PrivacyError";
    this.code = code;
  }
}

function capabilityName(capability) {
  switch (capability) {
    case Ci.nsIPermissionManager.ALLOW_ACTION:
      return "allow";
    case Ci.nsIPermissionManager.DENY_ACTION:
      return "deny";
    case Ci.nsICookiePermission.ACCESS_SESSION:
      return "session";
    case Ci.nsIPermissionManager.PROMPT_ACTION:
      return "prompt";
    default:
      return String(capability);
  }
}

function describe(permission, defaults) {
  const principal = permission.principal;
  return {
    builtIn: defaults.has(`${permission.type} ${principal.originNoSuffix}`),
    type: permission.type,
    origin: principal.origin,
    site: principal.host || principal.origin,
    capability: capabilityName(permission.capability),
    // Session-only exceptions disappear when the browser closes.
    session: permission.expireType === Ci.nsIPermissionManager.EXPIRE_SESSION,
    expires: permission.expireType === Ci.nsIPermissionManager.EXPIRE_TIME ? permission.expireTime : null,
    private: Boolean(principal.privateBrowsingId),
  };
}

/* DNS over HTTPS (S15). Nulavio has no resolver of its own: the user picks a third party, or the
   system's resolver. Cloudflare is the engine's default (Mozilla's resolver program); Quad9 and Mullvad
   publish these endpoints themselves (docs/security/hardening.md, DNS). */
export const DNS_PROVIDERS = Object.freeze([
  Object.freeze({ id: "cloudflare", uri: "https://mozilla.cloudflare-dns.com/dns-query" }),
  Object.freeze({ id: "quad9", uri: "https://dns.quad9.net/dns-query" }),
  Object.freeze({ id: "mullvad", uri: "https://dns.mullvad.net/dns-query" }),
]);
export const PREF_DNS_CHOSEN = "nulavio.dns.chosen";
/* The new tab's first run (audit 2026-11 FR-01): the steps answered or skipped, comma-separated. "filter-private" is
   not a question: it is recorded once the line that uBlock Origin runs in private windows too has been on screen
   (#1369), and until then the normal new tab says it as well (firstRun().privateUntold). */
export const PREF_FIRSTRUN = "nulavio.firstrun.done";
export const FIRSTRUN_STEPS = Object.freeze(["welcome", "layout", "dns", "passwords", "default-browser", "updates", "profile", "finished", "filter-private"]);
// NulavioLayout.PREF_SHELL_START: set once, for a genuinely new profile (the layout adoption's rule).
const PREF_NEW_PROFILE = "nulavio.startpage.shellFirstTab";
const MODE = { system: Ci.nsIDNSService.MODE_TRROFF, fallback: Ci.nsIDNSService.MODE_TRRFIRST, strict: Ci.nsIDNSService.MODE_TRRONLY };
// The two settings a DNS choice writes; a policy that locks one of them leaves nothing to choose here.
const DNS_PREFS = ["network.trr.mode", "network.trr.uri"];
// Names the engine looks up with the computer's resolver even with encrypted DNS only (TRRService's excluded
// domains): the person's or a policy's list, then the engine's own. "localhost" and "local" (every name ending in
// .local), the engine's own default, are what the "encrypted only" option's note already names.
const DNS_EXCLUSION_PREFS = Object.freeze(["network.trr.excluded-domains", "network.trr.builtin-excluded-domains"]);
const DNS_EXCLUSIONS_NAMED = new Set(["localhost", "local"]);

// The engine's tokens (TRRService::ReadPrefs, nsCCharSeparatedTokenizerTemplate<NS_IsAsciiWhitespace,
// SeparatorOptional>): a comma or any run of space, tab, CR or LF ends a name. Only those four are whitespace to it.
const DNS_EXCLUSION_TOKEN = /[^ \t\r\n,]+/g;
// The engine keeps each name as written and looks names up in their lowercase ASCII form (the UTS #46 ToASCII of
// nsDNSService::PreprocessHostname): a name with a capital or a non-ASCII letter is never matched, so it is not listed.
const DNS_EXCLUSION_MATCHABLE = /^[\x21-\x40\x5b-\x7e]+$/;

/** The excluded names beyond the ones the option's note names, as the engine reads the lists and can match them. */
function dnsExclusions() {
  const names = DNS_EXCLUSION_PREFS.flatMap(pref => Services.prefs.getStringPref(pref, "").match(DNS_EXCLUSION_TOKEN) ?? [])
    .filter(name => DNS_EXCLUSION_MATCHABLE.test(name) && !DNS_EXCLUSIONS_NAMED.has(name));
  return [...new Set(names)];
}

/** An https:// resolver address without credentials; returns it normalised or throws. */
export function checkResolverUri(raw) {
  let url;
  try {
    url = new URL(String(raw ?? "").trim());
  } catch {
    throw new PrivacyError("invalid-url");
  }
  if (url.protocol !== "https:" || !url.hostname || url.username || url.password || url.hash) {
    throw new PrivacyError("resolver-needs-https");
  }
  return url.href;
}

class Privacy {
  #listeners = new Set();
  #observing = false;

  // -- DNS --------------------------------------------------------------------

  /** How this profile looks up site names now (read from the engine's own prefs). */
  dns() {
    const mode = Services.prefs.getIntPref("network.trr.mode", 0);
    const choice = mode === MODE.system ? "system" : mode === MODE.fallback ? "fallback" : mode === MODE.strict ? "strict" : "default";
    const uri = Services.prefs.getStringPref("network.trr.uri", "") || Services.prefs.getStringPref("network.trr.default_provider_uri", "");
    const provider = DNS_PROVIDERS.find(p => p.uri === uri)?.id ?? (uri ? "custom" : null);
    // What the resolver does right now (the engine's regional roll-out can turn DoH on under "default").
    const effective = Services.dns.currentTrrMode;
    const encryptedNow = effective === MODE.fallback || effective === MODE.strict;
    // ...and which resolver that is: the engine's word for the one it is using, which under "default" can be
    // another than the address in the settings.
    let resolverUri = "";
    try {
      resolverUri = encryptedNow ? Services.dns.currentTrrURI : "";
    } catch (e) {
      console.error("Nulavio privacy: the resolver in use", e);
    }
    const resolver = resolverUri ? (DNS_PROVIDERS.find(p => p.uri === resolverUri)?.id ?? "custom") : null;
    const locked = DNS_PREFS.some(name => Services.prefs.prefIsLocked(name));
    // Names the computer's resolver still answers under encrypted DNS. Not listed, because the engine keeps no list
    // of them a page can read: names in the computer's hosts file, and the resolver's own name (R40).
    const excluded = dnsExclusions();
    return { choice, provider, uri, encryptedNow, resolver, resolverUri, locked, excluded, chosen: Services.prefs.getBoolPref(PREF_DNS_CHOSEN, false), providers: DNS_PROVIDERS };
  }

  /**
   * Apply the user's choice. "system": the computer's resolver (no encrypted DNS). "fallback":
   * encrypted DNS, the system's resolver if it fails. "strict": encrypted DNS only; sites do not
   * load while the resolver cannot be reached. In both encrypted choices the engine still asks the system's
   * resolver for excluded names (`dns().excluded`, localhost and .local), names in the hosts file and the
   * resolver's own name.
   */
  setDns({ choice, provider, uri } = {}) {
    if (!Object.hasOwn(MODE, choice)) {
      throw new PrivacyError("invalid-choice");
    }
    // A policy that locks the resolver decides. The engine takes a write to a locked setting without an error
    // and without effect: "saved" would then be said of a choice that changed nothing.
    if (DNS_PREFS.some(name => Services.prefs.prefIsLocked(name))) {
      throw new PrivacyError("pref-locked");
    }
    if (choice !== "system") {
      const known = DNS_PROVIDERS.find(p => p.id === provider);
      const address = known ? known.uri : provider === "custom" ? checkResolverUri(uri) : null;
      if (!address) {
        throw new PrivacyError("invalid-provider");
      }
      Services.prefs.setStringPref("network.trr.uri", address);
      if (!known) {
        Services.prefs.setStringPref("network.trr.custom_uri", address);
      }
    }
    // The system resolver is mode 5, "off by choice": the engine's regional roll-out never turns DoH on then.
    Services.prefs.setIntPref("network.trr.mode", MODE[choice]);
    Services.prefs.setBoolPref(PREF_DNS_CHOSEN, true);
    return this.dns();
  }

  /**
   * The first-run sequence: only in a genuinely new profile, never in an AI Workspace or a temporary
   * profile (the page itself skips private windows); `done` lists the steps answered or skipped.
   * `privateUntold`: in such a profile, the line that uBlock Origin runs in private windows too has not been on screen
   * yet, so the normal new tab says it after the first run, whichever way the person left it (#1369).
   */
  firstRun() {
    const done = Services.prefs.getStringPref(PREF_FIRSTRUN, "").split(",").filter(step => FIRSTRUN_STEPS.includes(step));
    // An agent's window by NulavioAI's test of the mark, never the pref alone: a killed bridge leaves it behind (#827).
    const nonInteractive = Boolean(lazy.NulavioAI.workspaceAgentNow())
      || Services.prefs.getBoolPref("nulavio.profile.temporary", false);
    const ownNew = Services.prefs.getBoolPref(PREF_NEW_PROFILE, false) && !nonInteractive;
    const active = ownNew && !done.includes("finished");
    return { active, done, privateUntold: ownNew && !done.includes("filter-private") };
  }

  /** Record first-run steps as answered (or skipped): a step answered is never asked again. */
  firstRunDone(steps) {
    const list = [steps].flat();
    if (!list.length || !list.every(step => FIRSTRUN_STEPS.includes(step))) {
      throw new PrivacyError("invalid-step");
    }
    const done = new Set(this.firstRun().done);
    list.forEach(step => done.add(step));
    Services.prefs.setStringPref(PREF_FIRSTRUN, FIRSTRUN_STEPS.filter(step => done.has(step)).join(","));
    return this.firstRun();
  }

  /** "Decide later" on the new tab: nothing changes, the question is not asked again. */
  dismissDnsChoice() {
    Services.prefs.setBoolPref(PREF_DNS_CHOSEN, true);
  }

  /**
   * Strict tracking protection for this profile, once. The engine applies a
   * tracking-protection category only when it is the user's own value: as a
   * default (the build's distribution.ini) it is recomputed to "standard" at
   * start-up. So, like the launcher's seed prefs, Nulavio sets it once as a
   * user value; the user's later choice in Settings sticks. A profile whose
   * category was changed from the automatic "standard" is left as it is.
   * Returns what was done.
   */
  seedDefaults() {
    // Evaluate initial layout adoption before PREF_SEEDED is recorded on first boot.
    try {
      lazy.NulavioLayout.adoptInitialLayout();
    } catch (e) {
      console.error("Nulavio layout startup", e);
    }
    if (Services.prefs.getIntPref(PREF_SEEDED, 0) >= 1) {
      return "already";
    }
    Services.prefs.setIntPref(PREF_SEEDED, 1);
    const name = "browser.contentblocking.category";
    // No user value yet (the engine may not have recomputed it), or the automatic "standard".
    if (Services.prefs.prefHasUserValue(name) && Services.prefs.getStringPref(name) !== "standard") {
      return "kept";
    }
    // Guard must not report Nulavio's own change as one made outside the browser.
    lazy.NulavioGuard.ownPrefChanges(["browser.contentblocking.category", "privacy.trackingprotection.", "network.cookie.cookieBehavior"]);
    Services.prefs.setStringPref("browser.contentblocking.category", "strict");
    return "strict";
  }

  /** Every site where a protection is off or relaxed, from the engine's permission store. */
  async exceptions() {
    this.defaults ??= await readDefaults();
    const out = Services.perms.all
      .filter(p => TYPES.includes(p.type) && !p.principal.isSystemPrincipal)
      .map(p => describe(p, this.defaults));
    out.sort((a, b) => TYPES.indexOf(a.type) - TYPES.indexOf(b.type) || a.site.localeCompare(b.site));
    return out;
  }

  /** Remove one exception: the protection applies to that site again. */
  remove(type, origin) {
    if (!TYPES.includes(type)) {
      throw new PrivacyError("invalid-type");
    }
    const found = Services.perms.all.filter(p => p.type === type && p.principal.origin === origin);
    if (!found.length) {
      throw new PrivacyError("not-found");
    }
    for (const permission of found) {
      Services.perms.removeFromPrincipal(permission.principal, type);
    }
  }

  /**
   * uBlock Origin's own state, as the add-on manager reports it, and `ready`: whether it filters yet (filterReady),
   * or null when its toolbar button cannot be read (the engine's browserAction API is not there), and `private`:
   * whether it runs in private windows too, and by whose choice (ublockPrivate), and `privateByPolicy`: whether the
   * build's policy grants it that, also before it is installed (ublockPrivateByPolicy), and `version`, known before
   * the add-on manager can describe an extension that is still starting (#1601).
   */
  filter() {
    const policy = WebExtensionPolicy.getByID(UBLOCK);
    const active = Boolean(policy?.active);
    return {
      installed: Boolean(policy),
      active,
      ready: active ? ublockReady(policy) : false,
      private: active ? ublockPrivate(policy) : false,
      privateByPolicy: ublockPrivateByPolicy(),
      version: policy?.extension?.version ?? null,
    };
  }

  /**
   * Whether uBlock Origin has a list that hides cookie notices switched on: `{ cookieNotices }` (true, false,
   * or null when its selection has a list this build cannot tell of, see cookieNotices()), or null when that
   * cannot be read (it is off, still starting, or keeps its settings somewhere else). Its selection is read
   * from its own settings and nothing is ever written there: its page is where a list is switched on or off.
   */
  async filterLists() {
    const policy = WebExtensionPolicy.getByID(UBLOCK);
    if (!policy?.active || !policy.extension) {
      return null;
    }
    let store = null;
    try {
      store = await lazy.ExtensionStorageIDB.open(lazy.ExtensionStorageIDB.getStoragePrincipal(policy.extension));
      const { selectedFilterLists } = await store.get("selectedFilterLists");
      if (!Array.isArray(selectedFilterLists)) {
        return null; // it has not chosen its lists yet (its first start is not over)
      }
      return { cookieNotices: cookieNotices(selectedFilterLists.map(String), await this.#filterListNames()) };
    } catch (e) {
      console.error("Nulavio Privacy: uBlock Origin's lists could not be read", e);
      return null;
    } finally {
      store?.close?.();
    }
  }

  #listNames = null;

  /** The names of uBlock Origin's lists (a file of the Shell itself, read once: nothing leaves the browser). */
  #filterListNames() {
    this.#listNames ??= new Promise((resolve, reject) => {
      lazy.NetUtil.asyncFetch({ uri: FILTER_LISTS_URL, loadUsingSystemPrincipal: true }, (stream, status) => {
        try {
          if (!Components.isSuccessCode(status)) {
            throw new Error("filter-lists.json is missing");
          }
          const { cookies, others } = JSON.parse(lazy.NetUtil.readInputStreamToString(stream, stream.available(), { charset: "UTF-8" }));
          if (!Array.isArray(cookies) || !cookies.length || !Array.isArray(others)) {
            throw new Error("filter-lists.json names no lists");
          }
          resolve({ cookies, others });
        } catch (e) {
          reject(e);
        }
      });
    });
    return this.#listNames;
  }

  /** Open uBlock Origin's own list of trusted sites (its dashboard), in a tab. */
  openFilterList() {
    const policy = WebExtensionPolicy.getByID(UBLOCK);
    if (!policy?.active) {
      throw new PrivacyError("filter-missing");
    }
    const win = Services.wm.getMostRecentBrowserWindow();
    if (!win) {
      throw new PrivacyError("no-window");
    }
    win.openTrustedLinkIn(policy.getURL("dashboard.html#whitelist.html"), "tab");
  }

  /** Open uBlock Origin's own "Filter lists" (what it blocks: ads, trackers, cookie notices), in a tab. */
  openFilterLists(win) {
    const policy = WebExtensionPolicy.getByID(UBLOCK);
    if (!policy?.active) {
      throw new PrivacyError("filter-missing");
    }
    // The window that asked, as everywhere else (#142): the one used last may be another profile's.
    if (!win || win.closed || win.document?.documentElement?.getAttribute("windowtype") !== "navigator:browser") {
      throw new PrivacyError("no-window");
    }
    win.openTrustedLinkIn(policy.getURL("dashboard.html#3p-filters.html"), "tab");
  }

  // -- change notifications -------------------------------------------------

  observe(subject) {
    const permission = subject?.QueryInterface?.(Ci.nsIPermission);
    if (permission && !TYPES.includes(permission.type)) {
      return;
    }
    for (const listener of this.#listeners) {
      try {
        listener();
      } catch (e) {
        console.error(e);
      }
    }
  }

  subscribe(listener) {
    if (!this.#observing) {
      this.#observing = true;
      Services.obs.addObserver(this, "perm-changed", true);
    }
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  }

  QueryInterface = ChromeUtils.generateQI(["nsIObserver", "nsISupportsWeakReference"]);
}

export const NulavioPrivacy = new Privacy();
