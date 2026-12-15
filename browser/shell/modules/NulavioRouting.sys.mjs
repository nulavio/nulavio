/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at http://mozilla.org/MPL/2.0/. */

/* Smart Profile Routing: links from other applications (M4a), addresses
   typed in the address bar (M4b) and, when the user turns it on, links clicked
   in pages (M5) (docs/adr/0003-nulavio-profiles-and-routing.md,
   docs/security/routing-m5-review.md).

   A link clicked in another application reaches Nulavio as a command line,
   either when it starts or through the engine's remote service. Nulavio's
   command-line handler (browser/branding/nulavio/NulavioCommandLine.sys.mjs)
   runs before the browser's own and calls handleCommandLine(), so a link is
   decided BEFORE any request is made for it:

   - stay: the browser opens it as usual;
   - open-in: it is removed from this command line and sent to the target
     profile (its running instance through the remote service, or a new
     instance through an argument list; never a shell);
   - ask: a local Nulavio page asks, without loading the site;
   - target missing or failing: a local Nulavio page says so, and opening
     here is an explicit choice. A link never silently opens in the wrong
     profile, and no cookie or session ever moves between profiles.

   When this instance has just started, the group's rules may be newer in the
   group store than in this profile's prefs, so web links are held until the
   engine's profile service has loaded them. */

import {
  ENABLED_PREF,
  FALLBACK_PATH_PREF,
  FALLBACK_PREF,
  IN_PAGE_PREF,
  MAX_RULES,
  ROUTED_FLAG,
  ROUTE_BY_FLAG,
  RULES_PREF,
  RoutingError,
  decide,
  namesProfile,
  normalizeHost,
  pageNavigationRefusal,
  parseCommandLine,
  parseRules,
  siteOf,
  validateRule,
} from "resource://builtin-addons/nulavio-shell/modules/NulavioRouter.sys.mjs";

const lazy = {};
ChromeUtils.defineESModuleGetters(lazy, {
  BrowserWindowTracker: "resource:///modules/BrowserWindowTracker.sys.mjs",
  NulavioAgentNetwork: "resource://builtin-addons/nulavio-shell/modules/NulavioAgentNetwork.sys.mjs",
  NulavioProfiles: "resource://builtin-addons/nulavio-shell/modules/NulavioProfiles.sys.mjs",
  holdForStart: "resource://builtin-addons/nulavio-shell/modules/NulavioVault.sys.mjs",
  PrivateBrowsingUtils: "resource://gre/modules/PrivateBrowsingUtils.sys.mjs",
  profileLockState: "resource://builtin-addons/nulavio-shell/modules/NulavioVaultState.sys.mjs",
  SelectableProfileService: "resource:///modules/profiles/SelectableProfileService.sys.mjs",
});

const SHELL_ID = "shell@nulavio.net";
const GROUPED_PREF = "browser.profiles.created";
const GESTURE_PREF = "dom.user_activation.transient.timeout";
// The bar that says why the link menu's "Open link in profile" opened nothing (#1067).
const REFUSED_BAR = "nulavio-open-in-refused";
const REFUSAL_WAIT_MS = 5000; // how long a link menu refusal waits for its tab's new window to adopt it (#1167)
// What NulavioProfiles.settledForLaunch refuses a launch for, failed with as it is (#1186): an interrupted protection
// it cannot settle now, or an entry at the staging path refused for what it is (a folder there with a file system
// mounted inside it too, "staging-mounted-inside", #1493), whose words say what to do. Anything else it might answer
// is "migrating", never "locked", which would offer the unlock page for a refused profile.
const SETTLE_REFUSALS = new Set(["migrating", "staging-refused", "staging-unproven", "profile-folder-refused", "staging-mounted-inside"]);
// The refusals a rule's held link keeps for its blocked page to say (#1389): an entry refused at the staging path, which
// waits for the person, and whose words say what to do. Not "migrating", which may clear by itself ("could not be
// opened" and "Try again" say enough), nor anything else; hold() drops any other code.
const HELD_REFUSALS = new Set(["staging-refused", "staging-unproven", "profile-folder-refused", "staging-mounted-inside"]);

function fail(code, message) {
  throw new RoutingError(code, message);
}

/**
 * An engine the AI Bridge started (its environment names the agent) starts no other profile's engine and sends no
 * link to one. A started engine would inherit that environment and count as an agent's for its whole run, and a link
 * would reach a profile the agent was not given. The person opens other profiles from one of their own windows.
 */
function refuseInAgentEngine() {
  if (lazy.NulavioAgentNetwork.driven()) {
    fail("agent-route");
  }
}

function sleep(ms) {
  return new Promise(resolve => {
    const timer = Cc["@mozilla.org/timer;1"].createInstance(Ci.nsITimer);
    timer.initWithCallback(resolve, ms, Ci.nsITimer.TYPE_ONE_SHOT);
  });
}

/** Waits for `promise` to settle, for up to `ms`: a timer only when it has not settled already. Never rejects. */
async function settledWithin(promise, ms) {
  const waiting = {};
  try {
    if ((await Promise.race([promise, waiting])) === waiting) {
      await Promise.race([promise, sleep(ms)]);
    }
  } catch {
    // settled
  }
}

function webUrl(url) {
  let uri;
  try {
    uri = Services.io.newURI(String(url));
  } catch {
    fail("invalid-url");
  }
  if (uri.scheme !== "http" && uri.scheme !== "https") {
    fail("invalid-url");
  }
  return uri.spec;
}

// How long a link another profile sent here waits for its tab to show it (D-UX19).
const ARRIVAL_MS = 60000;
// The pages that show a held-back link, and how many held links this instance keeps for them.
const HELD_PAGES = new Set(["routing/ask.html", "routing/blocked.html", "vault/unlock.html"]);
const HELD_MAX = 64;

/** A held record with no link for the unlock page: the directory the engine's menus checked, for a page opened with
    no link (#1105). On main that page held nothing, so these never push a held link out (#1130 review, round 3). */
function bindingOnly(record) {
  return record.page === "vault/unlock.html" && record.u === null;
}

function siteOrNull(url) {
  try {
    return siteOf(url);
  } catch {
    return null;
  }
}

/** A stored rule as it was before #1105: no destination path (a "stay" rule, or one made before). */
function withoutPath({ profilePath: _path, ...rule }) {
  return rule;
}

/** The rule that sends a site to this very profile (a decision to stay "already here"), or null. */
function hereBy(decision) {
  return decision.reason === "already-here" ? decision.ruleId : null;
}

class NulavioRoutingClass {
  #listeners = new Set();
  #observing = false;
  #pageWatch = false; // M5: preference observers installed
  #pageObserving = false; // M5: the request observer is installed
  #pageRoutes = new Map(); // M5: inner window id of a page -> when it last had a navigation routed
  // D-UX19: the tabs a routed command line opened (each with its links), and the tabs showing one.
  #opened = new WeakMap(); // a tab's <browser> -> {urls, at}
  #arrived = new WeakMap(); // a tab's <browser> -> the rule that sent its site here
  #held = new Map(); // id -> a link held back for a Nulavio page, with what that page shows and may do
  #refusals = Promise.resolve(); // the link menu's refusals, shown one at a time in the order they came (#1067, #1167)
  // #1377: routed links held until their window has started (#holdUntilStarted), opened one command line after the
  // other in the order they came; how many command lines wait there; the windows seen with their first load done.
  #startQueue = Promise.resolve();
  #startQueued = 0;
  #started = new WeakSet();
  #ruleChanges = Promise.resolve(); // the rule changes, one after the other (#changeRules)

  // -- rules (shared by every profile of the group) -------------------------

  enabled() {
    return Services.prefs.getBoolPref(ENABLED_PREF, true);
  }

  inPage() {
    return Services.prefs.getBoolPref(IN_PAGE_PREF, false);
  }

  rules() {
    return parseRules(Services.prefs.getStringPref(RULES_PREF, "[]"));
  }

  /** UX6: the profile links from other apps with no rule open in (0: the last profile used). */
  fallback() {
    return Math.max(0, Services.prefs.getIntPref(FALLBACK_PREF, 0));
  }

  /**
   * Whether this instance is the one the desktop sends links to: the group's default profile as
   * profiles.ini says now (the last profile whose window had focus). Read from the file, at the
   * moment a command line arrives: the engine's own copy is no help, because every instance makes
   * itself the default in memory when it starts. So a link sent on purpose to a profile (its
   * `--profile` path, the engine's "Move tab to" a profile, the start-up profile selector) is never
   * moved by the default destination. When this cannot be told, the answer is no.
   */
  #receivesAppLinks() {
    try {
      const storeID = Services.prefs.getStringPref("toolkit.profiles.storeID", "");
      if (!storeID) {
        return false;
      }
      const ini = Services.dirsvc.get("UAppData", Ci.nsIFile);
      ini.append("profiles.ini");
      if (!ini.exists()) {
        return false;
      }
      const parser = Cc["@mozilla.org/xpcom/ini-parser-factory;1"].getService(Ci.nsIINIParserFactory).createINIParser(ini);
      for (const section of parser.getSections()) {
        let id = null;
        try {
          id = parser.getString(section, "StoreID");
        } catch {}
        if (!section.startsWith("Profile") || id !== storeID) {
          continue;
        }
        const path = parser.getString(section, "Path");
        let dir;
        if (parser.getString(section, "IsRelative") === "1") {
          dir = ini.parent.clone();
          for (const part of path.split("/")) {
            dir.append(part);
          }
        } else {
          dir = Cc["@mozilla.org/file/local;1"].createInstance(Ci.nsIFile);
          dir.initWithPath(path);
        }
        return dir.equals(Services.dirsvc.get("ProfD", Ci.nsIFile));
      }
    } catch (e) {
      console.error("Nulavio routing: could not tell whether this profile receives links", e);
    }
    return false;
  }

  /** The default destination for this command line, or null (decided when it arrives). */
  #appFallback(receiver) {
    return receiver ? this.fallback() || null : null;
  }

  async #share(pref) {
    // The engine copies tracked prefs to the group store; every profile sees them.
    await lazy.NulavioProfiles.ensureStore();
    await lazy.SelectableProfileService.trackPref(pref);
  }

  async #writeRules(rules) {
    // A rule without a destination path (a "stay" rule, or one made before #1105) is stored as before: no field.
    const before = Services.prefs.prefHasUserValue(RULES_PREF) ? Services.prefs.getStringPref(RULES_PREF) : null;
    const written = JSON.stringify(rules.map(r => (r.profilePath ? r : withoutPath(r))));
    Services.prefs.setStringPref(RULES_PREF, written);
    try {
      await this.#share(RULES_PREF);
    } catch (e) {
      // #1170: rules the group did not get are not kept here either. The caller hears that nothing was saved (the ask
      // page's "Remember", Settings), so this profile goes on with the rules it had, as the other profiles do. Only
      // while the pref still holds what was written here: an edit the group brought in meanwhile is not overwritten
      // (this module's own changes wait for this one, #changeRules).
      if (Services.prefs.getStringPref(RULES_PREF, "") === written) {
        if (before === null) {
          Services.prefs.clearUserPref(RULES_PREF);
        } else {
          Services.prefs.setStringPref(RULES_PREF, before);
        }
      }
      throw e;
    }
  }

  /**
   * Runs `change` (it reads the rules and writes them) once the rule changes before it have ended. #1170: a write the
   * group did not take is undone here, back to the rules that change read; a change that read them meanwhile would
   * have built on rules that are then undone, and written them again.
   */
  #changeRules(change) {
    const run = this.#ruleChanges.then(change);
    this.#ruleChanges = run.catch(() => {});
    return run;
  }

  #requireProfiles() {
    const { available, reason } = lazy.NulavioProfiles.availability();
    if (!available) {
      fail(reason);
    }
  }

  async state() {
    const availability = lazy.NulavioProfiles.availability();
    const { profiles } = availability.available ? await lazy.NulavioProfiles.list() : { profiles: [] };
    const byId = new Map(profiles.map(p => [p.id, p]));
    const fallback = this.fallback();
    const found = fallback ? byId.get(fallback) : null;
    // The same id with another directory is a new profile that took a deleted one's id: not it.
    const destination = found && found.path === Services.prefs.getStringPref(FALLBACK_PATH_PREF, "") ? found : null;
    return {
      ...availability,
      enabled: this.enabled(),
      inPage: this.inPage(),
      fallback: {
        profileId: fallback,
        profileName: destination?.name ?? null,
        missing: Boolean(fallback) && !destination,
        protected: Boolean(destination?.encrypted),
      },
      rules: this.rules().map(rule => {
        // As for the default destination: the same id with another directory is a new profile, not the rule's (#1105).
        // A rule stored before its path was kept (profilePath null) names the profile with the id, as before.
        const found = byId.get(rule.profileId);
        const target = found && namesProfile(rule, found.id, found.path) ? found : null;
        let display = rule.value;
        try {
          display = normalizeHost(rule.value).display;
        } catch {}
        // targetPath: the directory of the profile named here, so a page that shows this name sends only there (#1105).
        return {
          ...rule,
          display,
          profileName: target?.name ?? null,
          profileColor: target?.color ?? null,
          targetPath: target?.path ?? null,
          missing: rule.action !== "stay" && !target,
        };
      }),
    };
  }

  async setEnabled(enabled) {
    this.#requireProfiles();
    Services.prefs.setBoolPref(ENABLED_PREF, Boolean(enabled));
    await this.#share(ENABLED_PREF);
  }

  /** M5 opt-in: rules also apply to links clicked in pages. */
  async setInPage(enabled) {
    this.#requireProfiles();
    Services.prefs.setBoolPref(IN_PAGE_PREF, Boolean(enabled));
    await this.#share(IN_PAGE_PREF);
  }

  /** UX6: where links from other apps with no rule open; 0 for the last profile used. */
  async setFallback(profileId) {
    this.#requireProfiles();
    if (!Number.isInteger(profileId) || profileId < 0) {
      fail("invalid-profile");
    }
    // Only a profile of the group (never a temporary one, which is outside it).
    const profile = profileId === 0 ? null : await lazy.SelectableProfileService.getProfile(profileId);
    if (profileId !== 0 && !profile) {
      fail("invalid-profile");
    }
    if (profileId === 0) {
      Services.prefs.clearUserPref(FALLBACK_PREF);
      Services.prefs.clearUserPref(FALLBACK_PATH_PREF);
    } else {
      Services.prefs.setIntPref(FALLBACK_PREF, profileId);
      Services.prefs.setStringPref(FALLBACK_PATH_PREF, profile.path);
    }
    await this.#share(FALLBACK_PREF);
    await this.#share(FALLBACK_PATH_PREF);
  }

  /** Add (or replace) the user's rule for a site. Returns its id. */
  async addRule(input) {
    this.#requireProfiles();
    const rule = validateRule(input);
    const profile = rule.profileId === null ? null : await lazy.SelectableProfileService.getProfile(rule.profileId);
    if (rule.profileId !== null && !profile) {
      fail("invalid-profile");
    }
    return this.#changeRules(async () => {
      const rules = this.rules().filter(r => !(r.match === rule.match && r.value === rule.value));
      if (rules.length >= MAX_RULES) {
        fail("too-many-rules");
      }
      const id = Services.uuid.generateUUID().toString().slice(1, -1);
      // The destination by id and directory (#1105): a new profile that later reuses a deleted one's id is not it.
      rules.push(profile ? { id, ...rule, profilePath: profile.path } : { id, ...rule });
      await this.#writeRules(rules);
      return id;
    });
  }

  async removeRule(id) {
    this.#requireProfiles();
    return this.#changeRules(async () => {
      const rules = this.rules();
      if (!rules.some(r => r.id === id)) {
        fail("not-found");
      }
      await this.#writeRules(rules.filter(r => r.id !== id));
    });
  }

  async setRuleAction(id, action) {
    this.#requireProfiles();
    return this.#changeRules(async () => {
      const rules = this.rules();
      const rule = rules.find(r => r.id === id);
      if (!rule) {
        fail("not-found");
      }
      const updated = validateRule({ site: rule.value, match: rule.match, action, profileId: rule.profileId });
      Object.assign(rule, updated);
      if (updated.action === "stay") {
        rule.profilePath = null; // no destination; a rule stored without a path keeps none (it is not guessed now)
      }
      await this.#writeRules(rules);
    });
  }

  /** What routing would do with this URL here (for the toolbar selector). */
  ruleFor(url) {
    const spec = webUrl(url);
    const target = normalizeHost(spec);
    const rules = this.rules();
    const rule =
      rules.find(r => r.match === "host" && r.value === target.host) ??
      (target.registrable ? rules.find(r => r.match === "domain" && r.value === target.registrable) : null) ??
      null;
    return { ...target, rule };
  }

  // -- links held back for a Nulavio page --------------------------------------

  /**
   * Keep a held-back link for one of the pages that show one (ask, blocked, unlock) and return the
   * id the page is opened with. The page reads the link, the rule, the profile and the reason back
   * with held(); no link, rule or profile it offers comes from its own address, which any
   * installed extension can open with parameters of its choosing. Kept in memory for this run of
   * the browser, the newest HELD_MAX links, and apart from them the newest HELD_MAX unlock pages
   * bound to a profile with no link (bindingOnly). `code`: why profile `p` was refused, one of HELD_REFUSALS, or none.
   */
  hold(page, { u, r = null, p = null, path = null, why = null, by = null, src = null, code = null }) {
    if (!HELD_PAGES.has(page)) {
      fail("bad-request");
    }
    let link = null; // not a web address (a navigation that failed before it was decided): the page says so
    try {
      link = webUrl(u);
    } catch {}
    const id = Services.uuid.generateUUID().toString().slice(1, -1);
    const text = value => (typeof value === "string" ? value : null);
    this.#held.set(
      id,
      // `path`: the directory of profile `p` when the link was held, so the page never takes a new profile that
      // reuses the id for it (#1105).
      Object.freeze({
        page,
        u: link,
        r: text(r),
        p: Number.isInteger(p) ? p : null,
        path: Number.isInteger(p) ? text(path) : null,
        why: text(why),
        by: text(by),
        src: text(src),
        code: HELD_REFUSALS.has(code) ? code : null,
      })
    );
    const kind = bindingOnly(this.#held.get(id));
    let count = 0;
    for (const record of this.#held.values()) {
      count += bindingOnly(record) === kind ? 1 : 0;
    }
    for (const [old, record] of this.#held) {
      if (count <= HELD_MAX) {
        break;
      }
      if (bindingOnly(record) === kind) {
        this.#held.delete(old);
        count -= 1;
      }
    }
    return id;
  }

  /** What hold() kept for this page; not-found for an unknown id or one held for another page. */
  held(id, page) {
    const record = this.#held.get(String(id));
    if (!record || record.page !== page) {
      fail("not-found");
    }
    return { ...record };
  }

  // -- explicit choices (from Nulavio pages) ----------------------------------

  /**
   * Open a web URL in a profile because the user chose it: the link menu's "Open link in profile", a choice on the
   * ask or blocked page, the held-back address after an unlock. Never routed again there, and marked explicit, so the
   * band there credits no rule, even when the profile is the one the site's rule names (#791).
   *
   * `path`: the directory of the profile the caller named (the page's button, the menu's item, the held link), or
   * null. With one, a profile that has the id at another directory (a new one that reused a deleted profile's id) is
   * refused as "invalid-profile" before anything is read of it: it is not sent the link, not taken for this profile,
   * and not answered "locked", which would open its unlock page (#1105, #1075).
   */
  async openIn(profileId, url, path = null) {
    const spec = webUrl(url);
    if (path !== null && typeof path !== "string") {
      fail("bad-request");
    }
    refuseInAgentEngine();
    const service = lazy.SelectableProfileService;
    await service.init();
    // This profile from the service's own record, as before: no second lookup that could fail (#1130 review). With a
    // path, a current profile that got the id since is not the caller's either.
    const current = service.currentProfile;
    if (profileId === current?.id) {
      if (path !== null && current.path !== path) {
        fail("invalid-profile");
      }
      return { action: "current" };
    }
    const profile = await service.getProfile(profileId);
    if (!profile || (path !== null && profile.path !== path)) {
      fail("invalid-profile");
    }
    const reach = await this.#reachable(profile);
    if (reach === "locked") {
      fail("locked");
    }
    return { action: await this.#launchRouted(profile, spec, "explicit", reach) };
  }

  /**
   * Why the link menu's "Open link in profile" opened nothing (#1067): openIn refused (`migrating`, `agent-route`,
   * `invalid-profile`, a failed launch as `unexpected`...) and the person's click would otherwise do nothing. A bar in
   * the window the menu's tab is in when the bar is shown (never another), as the Shell's other bars are shown
   * (NulavioAccountRules, NulavioWhatsNew); a later refusal replaces it. Its text is the message the pages show for that
   * code (lib/ui.js errorText: `err_<code>`, or `err_unexpected` for a code the Shell has no message for), from
   * `localize`, the extension's own messages. True when the bar is shown.
   *
   * `lookup` is the bridge's `tabManager.get(tabId, null)`: null for a tab closed meanwhile, undefined while the tab is
   * being moved to a new window, which wraps it only once it has adopted it (the engine's gBrowserInit.isAdoptingTab;
   * OCR review of #1133, round 2). Refusals are shown one at a time, in the order they came, whatever their lookups
   * take, so the bar left is the last one's (#1167): the engine's appendNotification waits before it inserts a window's
   * first bar (it defines the bar's element then), and a refusal meanwhile would not see that bar to replace it (OCR
   * review of #1133, round 1). Each looks its tab up when its turn comes, just before its bar is shown: a tab closed
   * while it waited gets nothing (the refusal is only logged, by the caller), a tab moved gets the bar in its window then
   * (#1167). A tab being moved is asked again every 100 ms until REFUSAL_WAIT_MS from when the refusal came, a time
   * read before each new lookup (a stalled main thread does not make it longer), and then given up as a closed one. The
   * first lookup is always made, so a refusal that waited behind another one's adoption still shows its bar. The
   * queue is every window's: the next refusal waits for a bar's append for up to REFUSAL_WAIT_MS, not for one that
   * fails or never ends (a window that goes away while the engine defines the bar's element).
   */
  async showRefusal(lookup, code, localize) {
    const deadline = ChromeUtils.now() + REFUSAL_WAIT_MS;
    const turn = this.#refusals.then(async () => {
      let tab = lookup();
      while (tab === undefined) {
        await sleep(100);
        if (ChromeUtils.now() >= deadline) {
          return null;
        }
        tab = lookup();
      }
      const win = tab?.window;
      const box = win && !win.closed ? win.gNotificationBox : null;
      if (!box) {
        return null;
      }
      const key = /^[a-z][a-z-]{0,63}$/.test(String(code)) ? `err_${code.replaceAll("-", "_")}` : null;
      const label = (key && localize(key)) || localize("err_unexpected");
      box.getNotificationWithValue(REFUSED_BAR)?.close();
      return { appended: box.appendNotification(REFUSED_BAR, { label: String(label), priority: box.PRIORITY_WARNING_MEDIUM }, []) };
    });
    this.#refusals = turn.then(shown => shown && settledWithin(shown.appended, REFUSAL_WAIT_MS)).catch(() => {});
    const shown = await turn;
    if (!shown) {
      return false;
    }
    await shown.appended;
    return true;
  }

  /**
   * How a link may reach this profile, read as the Shell's other launches read it (#1040): first an interrupted
   * protection beside it (NulavioProfiles.settledForLaunch, the engine's menus' reading; the chooser reads on its own since #1080: a folder
   * at `P.plaintext-migrating` is settled by the Vault helper's `status`, an open profile is only reached, anything
   * else there is refused without the helper, #1032), then its lock state. "start" or "reuse" (open already: only
   * through the remote service), or "locked": no engine on it, the caller refuses or offers the unlock page. Fails
   * with the reason settledForLaunch refused it for: "migrating" when the protection cannot be settled now, or a code
   * that says what is wrong at the staging path ("staging-refused", "staging-unproven", "profile-folder-refused"), read
   * there or by the Vault helper, whose words (err_*) say what to do, as switchTo()'s do (#1186). It fails with
   * "migrating" too when a profile taken for open reads as locked: an engine runs only on a plain or unlocked one, so
   * its lock names some other process, and no unlock page opens either, whose `status` would reach the undo #settled
   * kept the staged entry from (#1043 review, round 3). Fails
   * with "invalid-profile" when the profile was deleted while it was read (the helper's `status` can take a while),
   * or its id now names another profile: nothing is sent, started or offered for it (#1066 review, round 2). Also when
   * that `status` failed: a profile gone meanwhile is said to be gone, not "migrating", and a rule holds its link as
   * "missing" (#1062); a look-up that fails confirms nothing, and the refusal stays as it was.
   */
  async #reachable(profile) {
    const settled = await lazy.NulavioProfiles.settledForLaunch(profile);
    if (settled !== "start" && settled !== "reuse") {
      // Refused, never read as locked: no unlock page, whose `status` would reach the undo (#1040 review).
      const reason = SETTLE_REFUSALS.has(settled) ? settled : "migrating";
      const now = await lazy.SelectableProfileService.getProfile(profile.id).catch(() => profile);
      fail(now?.path === profile.path ? reason : "invalid-profile");
    }
    const locked = (await lazy.profileLockState(profile.path)) === "locked";
    // The last wait before the caller sends, starts or opens the unlock page: the profile is still the one resolved.
    await this.#stillThere(profile);
    if (locked) {
      if (settled === "reuse") {
        fail("migrating");
      }
      return "locked";
    }
    return settled;
  }

  /**
   * Fails with "invalid-profile" when the profile was deleted, or its id now names a profile at another directory, or
   * the group's list cannot be read: read after the last wait before anything is sent, started or offered for it.
   */
  async #stillThere(profile) {
    const now = await lazy.SelectableProfileService.getProfile(profile.id).catch(() => null);
    if (now?.path !== profile.path) {
      fail("invalid-profile");
    }
  }

  /**
   * `by`: null for a rule, "default" for the default destination (UX6), "explicit" for the person's choice. `reach`:
   * what #reachable answered for the profile just before. Fails with "locked" for a profile that reads as locked when
   * it is read again.
   *
   * Sent to the running instance, or a new one started (argument list, no shell), through NulavioProfiles.sendOrStart,
   * which the engine's menus use too: while a start of this profile is in flight, from here or from them, the link
   * waits for that engine to answer instead of starting a second one (#1093). Its lock state is read again just before
   * an engine is started: its engine may have exited as the link was sent, and its Vault locked it then; unlocked, it is
   * held by the Vault's tools until the engine started has it (NulavioVault's holdForStart, #1108). Locked, nothing
   * is started on its locked folder, where the engine would make a new, empty profile outside the group (#68), and this
   * fails with "locked": the link menu and the pages open the unlock page, as a rule does (#1106). The profile is
   * looked up again after that read, as #reachable does: deleted meanwhile (a plain one still reads "plain"), or its id
   * given to a new profile, this fails with "invalid-profile" and nothing is started on its path (#1106 review).
   */
  async #launchRouted(profile, url, by, reach) {
    refuseInAgentEngine();
    if (reach !== "start" && reach !== "reuse") {
      fail("migrating"); // not read through #reachable: nothing is started
    }
    const marker = by === "default" || by === "explicit" ? [`--${ROUTE_BY_FLAG}`, by] : [];
    const args = [`--${ROUTED_FLAG}`, ...marker, "-new-tab", url];
    const relocked = async () => {
      const lock = await lazy.profileLockState(profile.path);
      await this.#stillThere(profile);
      if (lock === "locked") {
        fail("locked");
      }
      if (lock === "unlocked") {
        // Held by the Vault's tools until the engine started next has it, so its auto-lock watcher does not unmount it
        // under that engine (#1108); its volume gone by now, it is locked. Any other refusal of the hold starts nothing.
        // A file system mounted inside the staged folder, which the hold meets as it settles the profile, is the
        // refusal at the staging path that `status` gives for it (#1493, #1532): failed with as such, so that a rule's
        // held link keeps its code for the blocked page's words, as HELD_REFUSALS does for `status`.
        try {
          await lazy.holdForStart(profile.path);
        } catch (e) {
          if (e?.code === "locked" || e?.code === "staging-mounted-inside") {
            fail(e.code);
          }
          throw e;
        }
      }
    };
    const done = await lazy.NulavioProfiles.sendOrStart(profile.path, args, reach === "start", relocked);
    if (done === "delivered" || done === "started") {
      return done;
    }
    // Nothing answered: an engine taken for open, with a protection's files staged beside it, did not (it exited, or
    // its remote service is not there), or a start in flight ended without its engine answering. Read again before
    // anything starts. Nothing starts beside a lock that still names a live process; once that process is gone, it is
    // settled as any profile (#1043 review).
    const again = await this.#reachable(profile);
    if (again === "locked") {
      fail("locked");
    }
    if (reach === "reuse" && again !== "start") {
      fail("migrating");
    }
    return this.#launchRouted(profile, url, by, again);
  }

  // -- command lines ----------------------------------------------------------

  /**
   * Called by Nulavio's command-line handler before the browser's own.
   * Synchronous: it only removes the arguments it takes over; the rest of the
   * work (and any I/O) happens afterwards.
   */
  handleCommandLine(cmdLine) {
    if (cmdLine.handleFlag(ROUTED_FLAG, false)) {
      let by = null;
      try {
        by = cmdLine.handleFlagWithParam(ROUTE_BY_FLAG, false);
      } catch {}
      if (this.#holdUntilStarted(cmdLine, by)) {
        return; // #1377: opened here once the window that gets it has started (its arrivals noted then)
      }
      if (by !== "explicit") {
        // UX6: a link the default destination sent says so in the target's band ("Aberto pelo destino padrão").
        this.#expectArrivals(cmdLine, by === "default" ? "default" : null);
      }
      return; // sent by routing or by an explicit choice (no notice: the person put it here): open here
    }
    if (!this.enabled() || !Services.prefs.getBoolPref(GROUPED_PREF, false)) {
      return; // routing off, or a single profile: nothing to route to
    }
    const args = Array.from({ length: cmdLine.length }, (_, i) => cmdLine.getArgument(i));
    const plan = parseCommandLine(args);
    if (!plan.supported) {
      return; // private windows, search, kiosk... are never moved
    }
    const candidates = [];
    for (const item of plan.items) {
      const url = this.#resolve(cmdLine, item.value);
      if (url) {
        candidates.push({ ...item, url });
      }
    }
    if (!candidates.length) {
      return;
    }

    const initial = cmdLine.state === Ci.nsICommandLine.STATE_INITIAL_LAUNCH;
    // UX6: decided now, before the engine's profile service makes this instance the default.
    const receiver = this.fallback() ? this.#receivesAppLinks() : false;
    const service = lazy.SelectableProfileService;
    let take = candidates;
    if (!initial && service.initialized && service.currentProfile) {
      // A running instance has the group's current rules: decide now.
      try {
        const rules = this.rules();
        const { id: current, path: currentProfilePath } = service.currentProfile;
        const fallbackProfileId = this.#appFallback(receiver); // M4a only: links from other apps
        take = candidates.filter(
          c => decide({ url: c.url, rules, currentProfileId: current, currentProfilePath, fallbackProfileId }).action !== "stay",
        );
      } catch (e) {
        console.error("Nulavio routing: decision failed; holding the links", e);
      }
    }
    if (!take.length) {
      return;
    }
    for (const c of [...take].sort((a, b) => b.start - a.start)) {
      cmdLine.removeArguments(c.start, c.end);
    }
    if (!initial && cmdLine.length === 0) {
      cmdLine.preventDefault = true; // no extra empty window in this instance
    }
    this.#dispatch(take.map(c => c.url), { initial, receiver }).catch(e => console.error("Nulavio routing: dispatch failed", e));
  }

  // -- the band's notice (D-UX19): "Aberto em {perfil} pela sua regra · Mudar" ----------------

  /**
   * A routed command line: note the tabs it opens (review F3: the notice belongs to those tabs, not
   * to any tab that shows a site of the same rule). The browser opens them right after this handler
   * returns: as new tabs of a window that is open, or as the first tab of the first window when the
   * link starts this instance. Which rule (if any) sent each link is decided when its tab shows it.
   */
  #expectArrivals(cmdLine, by = null) {
    try {
      const args = Array.from({ length: cmdLine.length }, (_, i) => cmdLine.getArgument(i));
      this.#expectLinks(parseCommandLine(args).items.map(item => this.#resolve(cmdLine, item.value)).filter(Boolean), by);
    } catch (e) {
      console.error("Nulavio routing: arrival notice", e);
    }
  }

  /** #expectArrivals for these links, about to be opened as new tabs of an open window or the first window. */
  #expectLinks(urls, by = null) {
    try {
      if (!urls.length) {
        return;
      }
      const arrival = { urls, at: Date.now(), by };
      const windows = [...Services.wm.getEnumerator("navigator:browser")].filter(w => !w.closed && w.gBrowser);
      if (!windows.length) {
        const first = subject => {
          Services.obs.removeObserver(first, "browser-delayed-startup-finished");
          this.#opened.set(subject.gBrowser.selectedBrowser, arrival);
        };
        Services.obs.addObserver(first, "browser-delayed-startup-finished");
        return;
      }
      let left = urls.length;
      const stop = () => {
        for (const win of windows) {
          win.gBrowser?.tabContainer.removeEventListener("TabOpen", onOpen);
        }
      };
      const onOpen = event => {
        this.#opened.set(event.target.linkedBrowser, arrival);
        if (--left === 0) {
          stop();
        }
      };
      for (const win of windows) {
        win.gBrowser.tabContainer.addEventListener("TabOpen", onOpen);
      }
      sleep(10000).then(stop); // the tabs open at once; a later tab is the person's own
    } catch (e) {
      console.error("Nulavio routing: arrival notice", e);
    }
  }

  // -- a routed link for a window that is still starting (#1377) ----------------------------------

  /**
   * A routed command line that the remote service delivers while the window the engine would open its links in has
   * not finished starting. The engine opens such a link at once, as a new selected tab of its top window
   * (BrowserContentHandler's handURIToExistingBrowser), and that window's delayed start-up then loads its first page
   * (the home page) into the selected tab, replacing it (browser-init.js, _handleURIToLoad): the link was lost, the
   * window left with an empty tab and the home page. Here its -new-tab pairs are taken off the command line and opened
   * in that window once its start-up and its first load are done, after the links of command lines held before it.
   * Only a command line of -new-tab pairs is held (what routing and the engine's menus send); one with anything else
   * (another option, an address with no -new-tab) is left to the engine as before. Its values may be other than web
   * addresses: the engine's "Move tab to profile" sends each moved tab's address, an about: or file: page among them.
   * Such a command line is held as well, and handed to the browser's own handler after the wait, with its values as
   * they came and its working directory, so that the engine resolves and checks them as it does (its shouldLoadURI);
   * only web addresses are opened here. A command line that starts this instance is never held: its links are the
   * first window's own. Synchronous, like handleCommandLine. True when the links were taken.
   */
  #holdUntilStarted(cmdLine, by) {
    try {
      if (cmdLine.state === Ci.nsICommandLine.STATE_INITIAL_LAUNCH) {
        return false;
      }
      const args = Array.from({ length: cmdLine.length }, (_, i) => cmdLine.getArgument(i));
      const plan = parseCommandLine(args);
      if (!plan.supported || !plan.items.length) {
        return false;
      }
      // urls: its web addresses, resolved; values: every -new-tab value as it came, for the browser's own handler.
      const held = { urls: [], values: [], web: true, dir: null };
      for (const item of plan.items) {
        if (!(item.start < item.end && /^--?new-tab$/i.test(args[item.start]))) {
          return false; // all or nothing: the engine opens the whole command line, in its order
        }
        const url = this.#resolve(cmdLine, item.value);
        if (url) {
          held.urls.push(url);
        } else {
          held.web = false; // a moved about: or file: tab: the engine's handler opens the whole line, in its order
        }
        held.values.push(item.value);
      }
      try {
        held.dir = cmdLine.workingDirectory; // a relative value resolves against it, as the engine would have
      } catch {} // none given (the engine's getter throws then)
      const target = this.#startingTarget();
      if (!target) {
        return false;
      }
      for (const item of [...plan.items].reverse()) {
        cmdLine.removeArguments(item.start, item.end);
      }
      if (cmdLine.length === 0) {
        cmdLine.preventDefault = true; // no extra window: the links open in the starting one
      }
      this.#startQueued++;
      this.#startQueue = this.#startQueue
        .then(() => this.#openWhenStarted(target, held, by))
        .catch(e => {
          // Before any of them opened (each open has its own fallback): the engine's way, so none is dropped.
          console.error("Nulavio routing: a link held for a starting window", e);
          this.#openAsTheEngine(held.values, held.dir);
        })
        .finally(() => this.#startQueued--);
      return true;
    } catch (e) {
      console.error("Nulavio routing: could not hold a link for a starting window", e);
      return false;
    }
  }

  /**
   * The window the engine would open a remote command line's links in, as handURIToExistingBrowser picks it, when
   * they must wait: { win } for a window whose delayed start-up or first load is not done, and for any window while
   * links held before wait (they open first); { pending } for a window still opening, not yet tracked (the engine
   * waits for its delayed start-up only, not for its first load); null when the engine may open them now.
   */
  #startingTarget() {
    const tracker = lazy.BrowserWindowTracker;
    const options = { private: lazy.PrivateBrowsingUtils.permanentPrivateBrowsing };
    const win = tracker.getTopWindow(options);
    if (win) {
      const init = win.gBrowserInit;
      // The first load waits for session restore's answer when it is not known yet (uriToLoadPromise is a promise
      // then), and may come after the delayed start-up: a window not seen here since is held until that answer.
      const starting =
        init && (!init.delayedStartupFinished || (!this.#started.has(win) && typeof init.uriToLoadPromise?.then === "function"));
      return starting || this.#startQueued > 0 ? { win } : null;
    }
    const pending = tracker.getPendingWindow(options);
    if (pending) {
      return { pending };
    }
    return this.#startQueued > 0 ? { win: null } : null;
  }

  /**
   * Opens held links in their window once it has started; in the engine's way if it closed or never came, and for a
   * command line with other than web addresses in it (the engine's handler opens those, and the line stays in order).
   */
  async #openWhenStarted({ win, pending }, { urls, values, web, dir }, by) {
    if (pending) {
      // Resolved after the window's delayed start-up. A window closed before it never resolves it: the links then go
      // the engine's way after a while, so the links held after them are not held for good.
      const timeout = sleep(ARRIVAL_MS).then(() => null);
      win = await Promise.race([pending, timeout]);
    }
    const ready = win ? await this.#untilStarted(win) : false;
    if (by !== "explicit") {
      this.#expectLinks(urls, by === "default" ? "default" : null); // their tabs open now, in this turn
    }
    if (!ready || !web) {
      this.#openAsTheEngine(values, dir);
      return;
    }
    // As the engine opens a -new-tab link from the remote service: an external load with the system principal.
    const principal = Services.scriptSecurityManager.getSystemPrincipal();
    for (const url of urls) {
      try {
        const where = Ci.nsIBrowserDOMWindow.OPEN_NEWTAB;
        win.browserDOMWindow.openURI(Services.io.newURI(url), null, where, Ci.nsIBrowserDOMWindow.OPEN_EXTERNAL, principal);
      } catch (e) {
        console.error("Nulavio routing: could not open a held link in its window", e);
        this.#openAsTheEngine([url], dir);
      }
    }
  }

  /**
   * Whether `win` has finished its delayed start-up and its first load (true), or was closed first (false). A window
   * closed before its delayed start-up never resolves delayedStartupPromise, so its unload ends the wait.
   */
  async #untilStarted(win) {
    if (win.closed) {
      return false;
    }
    let onUnload = null;
    const closed = new Promise(resolve => {
      onUnload = () => resolve(false);
      win.addEventListener("unload", onUnload, { once: true });
    });
    try {
      if (!(await Promise.race([win.delayedStartupPromise.then(() => true), closed]))) {
        return false;
      }
      // The delayed start-up attached the first load to this promise (or ran it, when it was known). Read only now, so
      // this waits after that load: a promise's callbacks run in the order they were attached.
      const toLoad = win.gBrowserInit.uriToLoadPromise;
      if (!(await Promise.race([Promise.resolve(toLoad).then(() => true), closed]))) {
        return false;
      }
      this.#started.add(win);
      return !win.closed;
    } finally {
      win.removeEventListener("unload", onUnload);
    }
  }

  /**
   * The engine's own way for -new-tab links that the remote service delivers (the browser's command-line handler: its
   * top window, the window being opened, or a new one). Handed to that handler alone, never to this module's again,
   * so they are not routed a second time. `dir`: the delivered command line's working directory, or null.
   */
  #openAsTheEngine(values, dir = null) {
    try {
      const args = values.flatMap(value => ["-new-tab", value]);
      const cmdLine = Cu.createCommandLine(args, dir, Ci.nsICommandLine.STATE_REMOTE_AUTO).QueryInterface(Ci.nsICommandLine);
      Cc["@mozilla.org/browser/clh;1"].getService(Ci.nsICommandLineHandler).handle(cmdLine);
    } catch (e) {
      console.error("Nulavio routing: could not open a held link", e);
    }
  }

  /** The rule that sends this URL to this very profile, or null. */
  #ruleHere(url) {
    const profile = lazy.SelectableProfileService.currentProfile;
    if (!profile) {
      return null;
    }
    // By id and directory: a rule made for a deleted profile whose id this one got sent nothing here (#1128).
    const rules = this.rules();
    return hereBy(decide({ url, rules, enabled: this.enabled(), currentProfileId: profile.id, currentProfilePath: profile.path }));
  }

  /**
   * The rule that sent the site of this tab here, while the tab still shows a site of that rule;
   * null otherwise. Only a tab that a routed command line opened (within a minute) can say so, and
   * only for a site whose rule also covers one of the links it was sent. Only this group's own
   * rules count: an explicit choice gets no notice.
   */
  arrivedBy(browser) {
    const url = browser?.currentURI?.spec;
    const web = url && /^https?:/.test(url);
    const held = this.#arrived.get(browser);
    // UX6: the default destination opened this tab; said while it shows that site ("default").
    if (typeof held === "object" && held?.by === "default") {
      if (web && siteOrNull(url) === held.site) {
        return "default";
      }
      this.#arrived.delete(browser);
    }
    const arrival = this.#opened.get(browser);
    if (arrival?.by === "default" && web && Date.now() - arrival.at <= ARRIVAL_MS) {
      const site = siteOrNull(url);
      if (site && arrival.urls.some(u => siteOrNull(u) === site)) {
        this.#opened.delete(browser);
        this.#arrived.set(browser, { by: "default", site });
        return "default";
      }
    }
    const ruleId = web ? this.#ruleHere(url) : null;
    if (held && held === ruleId) {
      return ruleId;
    }
    this.#arrived.delete(browser);
    if (!ruleId || !arrival || Date.now() - arrival.at > ARRIVAL_MS || !arrival.urls.some(u => this.#ruleHere(u) === ruleId)) {
      return null;
    }
    this.#opened.delete(browser);
    this.#arrived.set(browser, ruleId);
    return ruleId;
  }

  /**
   * A navigation the user started in this window (address bar). Synchronous:
   * true means routing took it over and nothing must load here.
   * POST loads, downloads and private windows are never routed.
   */
  routeNavigation({ url, postData = null, where = "current", isPrivate = false, source = "typed" }) {
    if (postData || !["current", "tab", "tabshifted", "window"].includes(where)) {
      return false;
    }
    if (!this.enabled() || !Services.prefs.getBoolPref(GROUPED_PREF, false)) {
      return false;
    }
    const service = lazy.SelectableProfileService;
    if (!service.initialized || !service.currentProfile) {
      return false; // no profile group loaded in this instance yet
    }
    let decision;
    try {
      const { id, path } = service.currentProfile;
      decision = decide({ url, rules: this.rules(), currentProfileId: id, currentProfilePath: path, isPrivate });
    } catch (e) {
      console.error("Nulavio routing: decision failed; holding the navigation", e);
      this.#openPage("routing/blocked.html", { u: url, why: "error", src: source }).catch(console.error);
      return true;
    }
    if (decision.action === "stay") {
      return false;
    }
    this.#handOff(url, decision, source).catch(e => {
      console.error("Nulavio routing: could not route a navigation", e);
      this.#openPage("routing/blocked.html", { u: url, why: "error", src: source }).catch(console.error);
    });
    return true;
  }

  // -- links clicked in pages (M5) ------------------------------------------------

  /**
   * Called when the Shell starts. The request observer is installed only while
   * the opt-in, routing and a profile group are all on, so nothing runs per
   * request otherwise. Idempotent (the Shell may restart within one session).
   */
  watchPages() {
    if (!this.#pageWatch) {
      this.#pageWatch = true;
      for (const pref of [IN_PAGE_PREF, ENABLED_PREF, GROUPED_PREF]) {
        Services.prefs.addObserver(pref, this.#pagePrefObserver);
      }
    }
    this.#syncPageObserver();
  }

  unwatchPages() {
    if (this.#pageWatch) {
      this.#pageWatch = false;
      for (const pref of [IN_PAGE_PREF, ENABLED_PREF, GROUPED_PREF]) {
        Services.prefs.removeObserver(pref, this.#pagePrefObserver);
      }
    }
    this.#syncPageObserver();
  }

  #pagePrefObserver = { observe: () => this.#syncPageObserver() };

  #requestObserver = {
    observe: subject => {
      try {
        this.#onOpeningRequest(subject);
      } catch (e) {
        console.error("Nulavio routing: in-page check failed; the page loads here", e);
      }
    },
  };

  #syncPageObserver() {
    // In an engine an agent drives, a page's navigation always loads in that engine, where the Bridge checks it: a
    // click there is the agent's, and it must not move a navigation to a profile the agent was not given.
    const wanted =
      this.#pageWatch &&
      this.inPage() &&
      this.enabled() &&
      Services.prefs.getBoolPref(GROUPED_PREF, false) &&
      !lazy.NulavioAgentNetwork.driven();
    if (wanted && !this.#pageObserving) {
      Services.obs.addObserver(this.#requestObserver, "http-on-opening-request");
    } else if (!wanted && this.#pageObserving) {
      Services.obs.removeObserver(this.#requestObserver, "http-on-opening-request");
      this.#pageRoutes.clear();
    }
    this.#pageObserving = wanted;
  }

  /**
   * The engine announces each new request here, in the parent process, before
   * it is sent; never for redirects. Only top-level document loads that a web
   * page started are considered; everything else returns at once.
   */
  #onOpeningRequest(subject) {
    if (lazy.NulavioAgentNetwork.driven()) {
      return; // #syncPageObserver does not watch in an engine an agent drives; nothing is routed from one either
    }
    const channel = subject.QueryInterface(Ci.nsIHttpChannel);
    const loadInfo = channel.loadInfo;
    if (loadInfo.externalContentPolicyType !== Ci.nsIContentPolicy.TYPE_DOCUMENT) {
      return;
    }
    const principal = loadInfo.triggeringPrincipal;
    if (!principal?.isContentPrincipal || !(principal.schemeIs("http") || principal.schemeIs("https"))) {
      return; // the browser, extensions, local files: not a page navigation (M4a/M4b or explicit)
    }
    const service = lazy.SelectableProfileService;
    if (!service.initialized || !service.currentProfile) {
      return;
    }
    const target = loadInfo.browsingContext;
    const source = WindowGlobalParent.getByInnerWindowId(loadInfo.triggeringWindowId);
    const url = channel.URI.spec;
    let sameSite = true;
    try {
      sameSite = siteOf(url) === siteOf(principal.originNoSuffix);
    } catch {}
    const refusal = pageNavigationRefusal({
      isPrivate: loadInfo.originAttributes.privateBrowsingId > 0,
      method: channel.requestMethod,
      isFormSubmission: loadInfo.isFormSubmission,
      isMetaRefresh: loadInfo.isMetaRefresh,
      userGesture: loadInfo.hasValidUserGestureActivation,
      topLevel: Boolean(target) && !target.parent,
      fromTopPage: Boolean(source) && !source.browsingContext.parent && source.documentPrincipal.equals(principal),
      hasOpener: Boolean(target?.opener),
      sameSite,
    });
    if (refusal) {
      return;
    }
    const { id: current, path: currentPath } = service.currentProfile;
    const decision = decide({ url, rules: this.rules(), currentProfileId: current, currentProfilePath: currentPath });
    if (decision.action === "stay") {
      return;
    }
    // One routed navigation per page and gesture: a page that navigates again
    // within the same gesture window loads here.
    const now = ChromeUtils.now();
    const windowMs = Services.prefs.getIntPref(GESTURE_PREF, 5000);
    for (const [id, at] of this.#pageRoutes) {
      if (now - at >= windowMs) {
        this.#pageRoutes.delete(id);
      }
    }
    if (this.#pageRoutes.has(source.innerWindowId)) {
      return;
    }
    this.#pageRoutes.set(source.innerWindowId, now);

    channel.cancel(Cr.NS_BINDING_ABORTED); // nothing is requested here
    const emptyTab = target !== source.browsingContext && this.#isEmptyTab(target);
    Services.tm.dispatchToMainThread(() => {
      if (emptyTab) {
        this.#closeEmptyTab(target);
      }
      this.#handOff(url, decision, "page").catch(e => {
        console.error("Nulavio routing: could not route a link", e);
        this.#openPage("routing/blocked.html", { u: url, why: "error", src: "page" }).catch(console.error);
      });
    });
  }

  /** A tab that has shown nothing yet: no document but the initial blank one, no history. */
  #isEmptyTab(browsingContext) {
    const page = browsingContext.currentWindowGlobal;
    return (!page || page.isInitialDocument) && !(browsingContext.sessionHistory?.count > 0);
  }

  /** A link that opened a new tab and was routed leaves an empty tab behind: close it. */
  #closeEmptyTab(browsingContext) {
    const browser = browsingContext.embedderElement;
    const windows = [...Services.wm.getEnumerator("navigator:browser")];
    const win = windows.find(w => w.gBrowser?.getTabForBrowser(browser));
    const tab = win?.gBrowser.getTabForBrowser(browser);
    if (!tab || !this.#isEmptyTab(browsingContext) || browser.currentURI?.spec !== "about:blank") {
      return;
    }
    if (win.gBrowser.tabs.length > 1) {
      win.gBrowser.removeTab(tab);
    } else if (windows.length > 1) {
      win.close();
    }
  }

  #resolve(cmdLine, value) {
    try {
      const resolved = cmdLine.resolveURI(value);
      if (resolved instanceof Ci.nsIFileURL) {
        return null; // local files are opened where they were asked for
      }
      const uri = Services.uriFixup.getFixupURIInfo(value, Services.uriFixup.FIXUP_FLAG_FIX_SCHEME_TYPOS).preferredURI;
      return uri && (uri.scheme === "http" || uri.scheme === "https") ? uri.spec : null;
    } catch {
      return null;
    }
  }

  async #dispatch(urls, { initial, receiver = false }) {
    const service = lazy.SelectableProfileService;
    let rules = [];
    let current = null;
    let currentProfilePath = null;
    let enabled = true;
    let failed = false;
    let fallbackProfileId = null;
    try {
      await service.init(); // loads the group's shared prefs, so the rules are current
      rules = this.rules();
      enabled = this.enabled();
      current = service.currentProfile?.id ?? null;
      currentProfilePath = service.currentProfile?.path ?? null;
      fallbackProfileId = this.#appFallback(receiver); // M4a only: these are links from other apps
    } catch (e) {
      console.error("Nulavio routing: profile service unavailable", e);
      failed = true;
    }
    // Each link is decided first, then reaches its destination along one chain per destination profile (#1066 review,
    // F6): a profile whose interrupted protection takes a while to settle holds only its own links, and the links for
    // another profile are sent or started as soon as their own chain allows. The links of one destination still go
    // one after the other, as before: two of them never ask the helper side by side, nor start its engine at once
    // (#1093). Each link ends in an outcome (sent elsewhere, or what opens here: the site that stays, or the unlock,
    // ask or blocked page that holds it), and one pass then opens these tabs in command-line order, as on main, each
    // after the outcomes of the links before it. So a tab here may wait for an earlier link's status, which main never
    // asked (bounded by the helper's timeout, and only after a link whose destination has an interrupted protection).
    // It may also wait for an earlier link to a profile with a start in flight (#1093 review): one an earlier link here
    // began, or one begun outside this command line ("Open link in profile", another command line, the menus' window).
    // Each such link waits until that engine answers or NulavioProfiles' 15 s deadline for the start, and one
    // destination's links go one after the other, so the waits add up. A send to another profile never waits for
    // either. (In a running instance the sites that stay are left to the engine, which opens them at once:
    // only at start-up are they in this pass; the pages that hold a link are in it in both.)
    const chains = new Map();
    const outcomes = [];
    for (const url of urls) {
      let decision = null;
      if (!failed) {
        try {
          decision = decide({ url, rules, enabled, currentProfileId: current, currentProfilePath, fallbackProfileId });
        } catch (e) {
          console.error("Nulavio routing: could not route a link", e);
        }
      }
      let outcome;
      if (decision?.action === "open-in") {
        const key = decision.profileId;
        outcome = (chains.get(key) ?? Promise.resolve()).then(() => this.#outcome(url, decision, "app"));
        chains.set(key, outcome); // the next link of this destination waits for this one's send, not for any tab here
      } else {
        outcome = this.#outcome(url, decision, "app");
      }
      outcomes.push({ url, decision, outcome });
    }
    for (const { url, decision, outcome } of outcomes) {
      await this.#openHere(url, decision, await outcome, "app");
    }
    if (initial) {
      this.#notify();
    }
  }

  /**
   * What a decided link (null: the profile service or the decision failed) leaves for this window, once it went where
   * it goes: null when it was sent to or started in another profile, { site: true } for a link that stays, or
   * { page, params } for the page that holds it here. Never rejects, so its destination's chain goes on.
   */
  async #outcome(url, decision, source) {
    try {
      if (!decision) {
        return { page: "routing/blocked.html", params: { u: url, why: "error", src: source } };
      }
      if (decision.action === "stay") {
        return { site: true };
      }
      return await this.#handOffOutcome(url, decision, source);
    } catch (e) {
      console.error("Nulavio routing: could not route a link", e);
      return { page: "routing/blocked.html", params: { u: url, why: "error", src: source } };
    }
  }

  /** Opens a link's outcome here; never throws, so the tabs after it still open. */
  async #openHere(url, decision, here, source) {
    if (!here) {
      return;
    }
    try {
      if (here.site) {
        await this.#openInNormalWindow(url); // held at start-up; it belongs here after all
      } else {
        await this.#openPage(here.page, here.params);
      }
    } catch (e) {
      console.error("Nulavio routing: could not route a link", e);
      if (decision && here.params?.why !== "error") {
        await this.#openPage("routing/blocked.html", { u: url, why: "error", src: source }).catch(console.error);
      }
    }
  }

  /** Send a navigation where a rule says: ask first, or the target profile; never here by default. */
  async #handOff(url, decision, source) {
    const here = await this.#handOffOutcome(url, decision, source);
    if (here) {
      await this.#openPage(here.page, here.params);
    }
  }

  /**
   * Where a rule sends a navigation: sent to or started in the target profile (null), or the page that holds it here
   * ({ page, params }: the ask page, the unlock page, or the blocked page and why).
   */
  async #handOffOutcome(url, decision, source) {
    if (lazy.NulavioAgentNetwork.driven()) {
      // No other profile is started or answered from an engine an agent drives (refuseInAgentEngine): say so here.
      return { page: "routing/blocked.html", params: { u: url, r: decision.ruleId, why: "agent", src: source } };
    }
    if (decision.action === "ask") {
      return { page: "routing/ask.html", params: { u: url, r: decision.ruleId, src: source } };
    }
    // UX6: the default destination says so on the pages it may lead to.
    const by = decision.reason === "fallback" ? "default" : null;
    let profile = await lazy.SelectableProfileService.getProfile(decision.profileId).catch(() => null);
    // The directory the destination had when it was chosen: the default destination's, or the rule's (#1105; a rule
    // stored before that has none, and goes to the profile with the id, as before).
    const expected = by === "default" ? Services.prefs.getStringPref(FALLBACK_PATH_PREF, "") : (decision.profilePath ?? null);
    if (profile && expected !== null && profile.path !== expected) {
      profile = null; // a new profile that reuses the deleted destination's id never gets its links
    }
    if (!profile) {
      return { page: "routing/blocked.html", params: { u: url, r: decision.ruleId, why: "missing", src: source, by } };
    }
    // An interrupted protection beside it is settled first, or the link is held here: never an engine on its folder
    // while one is staged (#1040). Refused, the blocked page says the profile could not be opened.
    let failed = null;
    try {
      const reach = await this.#reachable(profile);
      if (reach !== "locked") {
        await this.#launchRouted(profile, url, by, reach);
        return null;
      }
    } catch (e) {
      failed = e;
    }
    if (failed instanceof RoutingError && failed.code === "invalid-profile") {
      // Deleted while it was settled or read (#1066 review, round 2): held as for a destination that is gone.
      return { page: "routing/blocked.html", params: { u: url, r: decision.ruleId, why: "missing", src: source, by } };
    }
    if (!failed || (failed instanceof RoutingError && failed.code === "locked")) {
      // Never start an engine on a locked profile: offer to unlock it here, without loading the site.
      return { page: "vault/unlock.html", params: { p: profile.id, path: profile.path, u: url, src: source } };
    }
    console.error("Nulavio routing: could not open the target profile", failed);
    const params = { u: url, r: decision.ruleId, why: "launch", src: source, by, p: profile.id, path: profile.path };
    if (failed instanceof RoutingError && HELD_REFUSALS.has(failed.code)) {
      params.code = failed.code; // the blocked page says it, not only "could not be opened" (#1389)
    }
    return { page: "routing/blocked.html", params };
  }

  /** Any browser window, private or not, once there is one (at start-up the first may not be open yet). */
  async #browserWindow() {
    let win = Services.wm.getMostRecentBrowserWindow();
    for (let i = 0; !win && i < 300; i++) {
      await sleep(100);
      win = Services.wm.getMostRecentBrowserWindow();
    }
    if (!win) {
      throw new Error("no browser window");
    }
    await win.delayedStartupPromise;
    return win;
  }

  /**
   * A new tab in a normal window of this profile, a new normal window when only private ones are open (#670). As the
   * engine opens a link from another app: in a private window the link would have none of the profile's sessions and
   * would be forgotten with it. With permanent private browsing every window is private, and any of them is used.
   */
  async #openInNormalWindow(url) {
    this.#openFrom(await this.#browserWindow(), url);
  }

  #openFrom(win, url) {
    const forceNonPrivate = !lazy.PrivateBrowsingUtils.permanentPrivateBrowsing;
    win.openTrustedLinkIn(url, "tab", { forceNonPrivate });
  }

  /** A local Nulavio page (never the site itself). */
  async #openPage(page, params) {
    const win = await this.#browserWindow(); // before hold(): no wait between keeping the link and showing its page
    let policy = WebExtensionPolicy.getByID(SHELL_ID);
    for (let i = 0; !policy && i < 300; i++) {
      await sleep(100);
      policy = WebExtensionPolicy.getByID(SHELL_ID);
    }
    if (!policy) {
      throw new Error("the Nulavio Shell is not running");
    }
    // Only the id: the page reads the rest from this module (the unlock page also names its profile).
    const id = this.hold(page, params);
    const query = new URLSearchParams(page === "vault/unlock.html" ? { p: String(params.p), h: id } : { h: id });
    this.#openFrom(win, `${policy.getURL(page)}?${query}`);
  }

  // -- change notifications ---------------------------------------------------

  #observe() {
    if (this.#observing) {
      return;
    }
    this.#observing = true;
    Services.prefs.addObserver(RULES_PREF, this);
    Services.prefs.addObserver(ENABLED_PREF, this);
    Services.prefs.addObserver(FALLBACK_PREF, this);
    Services.prefs.addObserver(FALLBACK_PATH_PREF, this);
    Services.obs.addObserver(this, "sps-profiles-updated");
  }

  observe() {
    this.#notify();
  }

  #notify() {
    for (const listener of this.#listeners) {
      try {
        listener();
      } catch (e) {
        console.error(e);
      }
    }
  }

  subscribe(listener) {
    this.#observe();
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  }

  QueryInterface = ChromeUtils.generateQI(["nsIObserver", "nsISupportsWeakReference"]);
}

export const NulavioRouting = new NulavioRoutingClass();
