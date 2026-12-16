/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at http://mozilla.org/MPL/2.0/. */

/* Passwords (docs/brand/ux-flows.md, flows B, D and H).

   Flow B: choose who saves and fills passwords in this profile. The state is
   real: whether each official extension is installed and on, whether a
   desktop app registered its native-messaging host, how many logins the
   engine keeps (a count, never their contents). Choosing an extension
   installs the version Nulavio pins (addons.mozilla.org address; SHA-256,
   version and add-on ID checked by the engine before it installs; Mozilla
   signature required) after the user's one confirmation, and turns the
   engine's own save and fill prompts off, so only one manager offers to
   fill. Nulavio never reads a vault.

   Flow D: before a password is typed on a site that looks like one where the
   user keeps a login in the engine's manager (confusable characters, one or
   two letters apart, or the brand plus a login word), a Nulavio page asks
   first. The comparison is local. */

const lazy = {};
ChromeUtils.defineESModuleGetters(lazy, {
  AddonManager: "resource://gre/modules/AddonManager.sys.mjs",
  NetUtil: "resource://gre/modules/NetUtil.sys.mjs",
});

const DATA_URL = "resource://builtin-addons/nulavio-shell/shared/providers.json";
const ORDER = ["builtin", "proton-pass", "keepassxc", "bitwarden", "1password"];
export const PREF_DISMISSED = "nulavio.passwords.lookalikeDismissed";
const READS = 3; // reads of the saved logins for one check, when they change while being read
// The engine's own permission name (LoginManager.sys.mjs); test_vault_ui checks it still decides.
const PERMISSION_SAVE_LOGINS = "login-saving";
const LOGIN_WORDS = ["login", "signin", "secure", "account", "verify", "update", "support", "auth", "conta", "seguro", "acesso", "entrar", "senha"];

export class PasswordsError extends Error {
  constructor(code, message = code) {
    super(message);
    this.name = "PasswordsError";
    this.code = code;
  }
}

function fail(code) {
  throw new PasswordsError(code);
}

// -- look-alike sites (flow D) ----------------------------------------------------------

/* Characters that read as others. A small, explicit table: Latin look-alikes and the Cyrillic
   and Greek letters most used in phishing names. */
const CONFUSABLE = new Map(
  Object.entries({
    0: "o", 1: "l", 3: "e", 5: "s", 7: "t", 8: "b", "|": "l", ı: "i", ł: "l",
    а: "a", е: "e", о: "o", р: "p", с: "c", у: "y", х: "x", і: "i", ј: "j", ѕ: "s", ԁ: "d", ӏ: "l", ԛ: "q", ԝ: "w",
    α: "a", ο: "o", ρ: "p", ν: "v", τ: "t", κ: "k", ι: "i",
  })
);

/** A host label reduced to how it reads: confusables mapped, "rn" as "m", "vv" as "w", no hyphens. */
export function skeleton(label) {
  const mapped = Array.from(String(label).normalize("NFKC").toLowerCase(), c => CONFUSABLE.get(c) ?? c).join("");
  return mapped.replaceAll("rn", "m").replaceAll("vv", "w").replaceAll("-", "");
}

/** Damerau-Levenshtein distance (adjacent swaps count as one edit). */
export function distance(a, b) {
  const d = Array.from({ length: a.length + 1 }, (_, i) => [i, ...new Array(b.length).fill(0)]);
  for (let j = 1; j <= b.length; j++) {
    d[0][j] = j;
  }
  for (let i = 1; i <= a.length; i++) {
    for (let j = 1; j <= b.length; j++) {
      const cost = a[i - 1] === b[j - 1] ? 0 : 1;
      d[i][j] = Math.min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost);
      if (i > 1 && j > 1 && a[i - 1] === b[j - 2] && a[i - 2] === b[j - 1]) {
        d[i][j] = Math.min(d[i][j], d[i - 2][j - 2] + 1);
      }
    }
  }
  return d[a.length][b.length];
}

function siteOf(host) {
  try {
    return Services.eTLD.getBaseDomainFromHost(host);
  } catch {
    return host;
  }
}

function brandOf(site) {
  try {
    const suffix = Services.eTLD.getPublicSuffixFromHost(site);
    return site.slice(0, site.length - suffix.length - 1) || site;
  } catch {
    return site.split(".")[0];
  }
}

/** The host in Unicode, whatever the engine would display (mixed-script names stay punycode there). */
function unicodeHost(host) {
  try {
    return Cc["@mozilla.org/network/idn-service;1"].getService(Ci.nsIIDNService).convertACEtoUTF8(host);
  } catch {
    return host;
  }
}

function displayHost(host) {
  try {
    return Cc["@mozilla.org/network/idn-service;1"].getService(Ci.nsIIDNService).convertToDisplayIDN(host);
  } catch {
    return host;
  }
}

/**
 * The saved site `host` imitates, or null. Same site is never suspicious; a saved brand is
 * compared with every label of the visited host, so "paypal.com.login-check.example" matches too.
 */
export function lookalikeOf(host, savedSites) {
  const site = siteOf(host);
  if (savedSites.includes(site)) {
    return null;
  }
  const labels = unicodeHost(host).split(".");
  const siteLabels = labels.slice(0, labels.length - (site.split(".").length - 1));
  for (const saved of savedSites) {
    const brand = brandOf(saved);
    if (brand.length < 4) {
      continue; // too short to compare without false alarms
    }
    const target = skeleton(brand);
    for (const label of siteLabels) {
      const shape = skeleton(label);
      if (shape === target) {
        return saved;
      }
      if (distance(shape, target) <= (target.length >= 8 ? 2 : 1)) {
        return saved;
      }
      const words = label.toLowerCase().split(/[-_]/);
      if (words.length > 1 && words.some(w => skeleton(w) === target) && words.some(w => LOGIN_WORDS.includes(w))) {
        return saved;
      }
    }
  }
  return null;
}

// -- the module -----------------------------------------------------------------------------

class Passwords {
  #data = null;
  #savedSites = null;
  #reading = null; // the read of the saved logins under way, shared by the checks that start meanwhile
  #generation = 0; // a change to the saved logins makes a read under way stale
  #observing = false;
  #warnings = new WeakMap(); // a tab's browser -> the warning the engine's actor opened in it for a field in a frame
  // Pairs confirmed in a private window stay in memory and apply only to private windows. See #watchPrivate().
  #privatePairs = new Set();
  #privateSession = 0; // advances on last-pb-context-exited to invalidate a "Continue" already under way
  #watchingPrivate = false;
  // The profile's confirmed pairs as checkLogin() compares them, built once per value of the pref: the list has no
  // limit, so a check looks a pair up in this set instead of going through the list. Kept by the pref's text, so a
  // change made elsewhere (about:config, another copy of the list) is read on the next check.
  #confirmedCache = { raw: null, pairs: new Set() };

  async #providers() {
    if (!this.#data) {
      this.#data = await new Promise((resolve, reject) => {
        lazy.NetUtil.asyncFetch({ uri: DATA_URL, loadUsingSystemPrincipal: true }, (stream, status) => {
          if (!Components.isSuccessCode(status)) {
            reject(new PasswordsError("data-missing"));
            return;
          }
          resolve(JSON.parse(lazy.NetUtil.readInputStreamToString(stream, stream.available(), { charset: "UTF-8" })));
        });
      });
    }
    return this.#data.providers;
  }

  async #nativeHost(name) {
    for (const key of ["XREUserNativeManifests", "XRESysNativeManifests"]) {
      try {
        const base = Services.dirsvc.get(key, Ci.nsIFile).path;
        if (await IOUtils.exists(PathUtils.join(base, "native-messaging-hosts", `${name}.json`))) {
          return true;
        }
      } catch {}
    }
    return false;
  }

  /** Who saves and fills passwords in this profile, and what each option needs. */
  async state() {
    const providers = await this.#providers();
    const engineOn = Services.prefs.getBoolPref("signon.rememberSignons", true);
    const list = [];
    for (const key of ORDER.filter(k => providers[k])) {
      const provider = providers[key];
      const item = { key, extension: null, native: null };
      if (provider.extension) {
        const addon = await lazy.AddonManager.getAddonByID(provider.extension.id);
        item.extension = {
          name: provider.extension.name,
          pinned: provider.extension.version,
          installed: Boolean(addon),
          enabled: Boolean(addon?.isActive),
          version: addon?.version ?? null,
        };
      }
      if (provider.native) {
        item.native = { required: Boolean(provider.native.required), found: await this.#nativeHost(provider.native.name) };
      }
      list.push(item);
    }
    let current = engineOn ? "builtin" : null;
    if (!current) {
      current = list.find(i => i.extension?.enabled)?.key ?? "none";
    }
    // A count only, and counted without reading the logins: reading them decrypts them, which asks for the primary
    // password of a profile that has one, every time a page shows this state.
    return { current, providers: list, engineLogins: await Services.logins.countLoginsAsync("", "", "") };
  }

  /**
   * Use a provider in this profile (after the user's confirmation in the page). Installs the pinned
   * official extension if needed, turns it on, and sets the engine's prompts. Saved engine logins
   * are never deleted; choosing "builtin" does not remove any extension (flow H).
   */
  async choose(key) {
    const providers = await this.#providers();
    const provider = providers[key];
    if (!provider) {
      fail("unknown-provider");
    }
    if (provider.extension) {
      const pinned = provider.extension;
      let addon = await lazy.AddonManager.getAddonByID(pinned.id);
      if (!addon) {
        // The engine refuses, before it installs anything, a file whose SHA-256 (checked on the download), version
        // or add-on ID (AddonInstall.loadManifest) is not the lock's, or that Mozilla did not sign: install() rejects.
        const install = await lazy.AddonManager.getInstallForURL(pinned.url, {
          hash: `sha256:${pinned.sha256}`,
          id: pinned.id,
          name: pinned.name,
          version: pinned.version,
          telemetryInfo: { source: "nulavio-shell" },
        });
        addon = await install.install().catch(() => null);
        if (!addon) {
          fail("install-failed"); // download, hash, version, ID or signature check failed: nothing changed
        }
        // A second check of the ID, after the install. The engine's own check makes it redundant; it stays in case a
        // later engine stops honouring the option, which getInstallForURL would ignore without a word. Should it ever
        // fail, the add-on is installed (it may be an update of one the person had: not removed here), and the
        // engine's prompts are left as they are.
        if (addon.id !== pinned.id) {
          fail("install-failed");
        }
      }
      if (!addon.isActive) {
        await addon.enable();
      }
    }
    for (const [name, value] of Object.entries(provider.prefs)) {
      Services.prefs.setBoolPref(name, value);
    }
    return this.state();
  }

  // -- flow D ------------------------------------------------------------------------------

  /* The sites of the saved logins, or null while a Primary Password is set and not entered in this session.
     Reading the logins decrypts them, and with the token locked that asks for the Primary Password, on
     whatever site the person is on: the engine's own fill asks only on a site with a matching login, and
     no other call lists the logins' sites without decrypting them. So the check waits for the person to
     unlock the token where the engine asks for it, and nothing is kept meanwhile (R41). isLoggedIn is
     also false while the store starts, which is why its start is awaited first. */
  async #sites(attempt = 0) {
    if (this.#savedSites) {
      return this.#savedSites;
    }
    if (!this.#observing) {
      this.#observing = true;
      Services.obs.addObserver(() => {
        this.#savedSites = this.#reading = null;
        this.#generation++;
      }, "passwordmgr-storage-changed");
    }
    // Checks that start while the logins are read (several frames of one tab) wait for the same read.
    if (!this.#reading) {
      const reading = this.#readSites(attempt).finally(() => {
        if (this.#reading === reading) {
          this.#reading = null;
        }
      });
      this.#reading = reading;
    }
    return this.#reading;
  }

  async #readSites(attempt) {
    const generation = this.#generation;
    await Services.logins.initializationPromise;
    if (!Services.logins.isLoggedIn) {
      return null;
    }
    const logins = await Services.logins.getAllLogins();
    const sites = new Set();
    for (const login of logins) {
      try {
        sites.add(siteOf(new URL(login.origin).hostname));
      } catch {}
    }
    if (generation !== this.#generation) {
      // The saved logins changed meanwhile: read them again, up to READS times in all for one check; then answer
      // with this read, not kept, so a burst of changes cannot hold the check back.
      return attempt + 1 < READS ? this.#sites(attempt + 1) : [...sites];
    }
    this.#savedSites = [...sites];
    return this.#savedSites;
  }

  #dismissedRaw() {
    try {
      return Services.prefs.getStringPref(PREF_DISMISSED, "[]");
    } catch {
      return "[]";
    }
  }

  #dismissed(raw = this.#dismissedRaw()) {
    try {
      const list = JSON.parse(raw);
      // Only entries of the form dismiss() writes, two sites with one space between them: anything else (the pref
      // edited by hand: not text, one site, a third field, an empty field, a tab or other whitespace in a field or as
      // the separator) is not a pair, confirms nothing and is skipped rather than read, so the pairs around it still
      // count; Settings does not list it and the next write (Continue, Remove) leaves it out.
      return Array.isArray(list) ? list.filter(isPairEntry) : [];
    } catch {
      return [];
    }
  }

  /** The profile's confirmed pairs, each in the form pairEntry() gives. */
  #confirmedPairs() {
    const raw = this.#dismissedRaw();
    if (raw !== this.#confirmedCache.raw) {
      const pairs = new Set(this.#dismissed(raw).map(entry => pairEntry(...String(entry).split(" "))));
      this.#confirmedCache = { raw, pairs };
    }
    return this.#confirmedCache.pairs;
  }

  /**
   * The site of `url` and the saved site it imitates, confirmed or not; otherwise null. `saved` is the list of saved
   * sites it was found in: it is the module's kept list only while the saved logins have not changed since that read
   * (a burst of changes answers with an outdated read, not kept).
   * `{ locked: true }` when the saved logins cannot be read without asking for the Primary Password.
   */
  async #pairFor(url) {
    let parsed;
    try {
      parsed = new URL(url);
    } catch {
      return null;
    }
    if (!/^https?:$/.test(parsed.protocol) || !parsed.hostname) {
      return null;
    }
    const saved = await this.#sites();
    if (!saved) {
      return { locked: true };
    }
    const similar = lookalikeOf(parsed.hostname, saved);
    return similar ? { site: siteOf(parsed.hostname), similar, saved } : null;
  }

  /** Whether the pair of `site` and `similar` was confirmed in this profile or, if `inPrivate`, is in memory. */
  #confirmed(site, similar, inPrivate = false) {
    const pair = pairEntry(site, similar);
    if (inPrivate && this.#privatePairs.has(pair)) {
      return true;
    }
    return this.#confirmedPairs().has(pair);
  }

  /** The site of `url` and the saved site it imitates, unless that pair was confirmed; otherwise null (or locked). */
  async #lookalike(url, inPrivate) {
    const found = await this.#pairFor(url);
    if (!found || found.locked) {
      return found;
    }
    return this.#confirmed(found.site, found.similar, inPrivate) ? null : found;
  }

  /** Clear private pairs on last-pb-context-exited. Gecko sends it when the last private context exits
   * in ordinary private browsing, and skips that notification when browser.privatebrowsing.autostart
   * is enabled (CanonicalBrowsingContext.cpp). In that mode the pairs stay in memory until process exit
   * or a private session restart, which sends the same notification in either mode (ClearDataService.sys.mjs).
   */
  #watchPrivate() {
    if (!this.#watchingPrivate) {
      this.#watchingPrivate = true;
      Services.obs.addObserver(() => {
        this.#privatePairs.clear();
        this.#privateSession++;
      }, "last-pb-context-exited");
    }
  }

  /** Remember a confirmed pair in memory for private windows only. See #watchPrivate() for its lifetime. */
  #confirmPrivate(pair) {
    this.#privatePairs.add(pair);
  }

  /**
   * Whether a password field on `url` belongs to a site that imitates one with a saved login. Also what
   * the warning page shows: it passes only the address it was opened for, and names what this returns.
   * `locked: true` says that nothing was compared, as the Primary Password has not been entered yet.
   * `inPrivate`: the engine says the field, or the warning page, is in a private window. Pairs confirmed in a private
   * window count there only, and the answer says it is private (`inPrivate: true`), so the page says what
   * "Continue" keeps there.
   */
  async checkLogin(url, { inPrivate = false } = {}) {
    const found = await this.#lookalike(url, inPrivate === true);
    if (found?.locked) {
      return { suspicious: false, locked: true };
    }
    if (!found) {
      return { suspicious: false };
    }
    const answer = { suspicious: true, site: displayHost(found.site), similar: found.similar };
    return inPrivate === true ? { ...answer, inPrivate: true } : answer;
  }

  /** Nulavio's own pages take a protected profile's password (unlock, protection, phone). The engine's
     password manager must never offer to keep it: it would copy that password into the logins of the
     profile that happens to be open, which may have no protection at all. Saving is turned off for the
     Shell's origin, the exception a person sets with "never save for this site". The engine checks it
     before a submitted form and before an edited password field (LoginManagerParent), and offers no
     generated password where saving is off. Set again at every start, so removing the exception in
     the engine's settings does not last. The permission service is used directly: Services.logins
     would load the password manager during startup. */
  excludeShellPages(origin) {
    const principal = Services.scriptSecurityManager.createContentPrincipal(Services.io.newURI(origin), {});
    if (Services.perms.testExactPermissionFromPrincipal(principal, PERMISSION_SAVE_LOGINS) !== Services.perms.DENY_ACTION) {
      Services.perms.addFromPrincipal(principal, PERMISSION_SAVE_LOGINS, Services.perms.DENY_ACTION);
    }
  }

  /** Watch password fields in web pages, in the tab's page and in every frame of it, through the engine's
     window actors. The child asks only after the person's own input (NulavioLookalikeChild.sys.mjs says
     which); the parent checks the sites the engine gives the field's document and the documents around it
     (NulavioLookalikeParent.sys.mjs). */
  registerLookalikeCheck() {
    if (this.registered) {
      return;
    }
    this.registered = true;
    const base = "resource://builtin-addons/nulavio-shell/modules/";
    ChromeUtils.registerWindowActor("NulavioLookalike", {
      parent: { esModuleURI: `${base}NulavioLookalikeParent.sys.mjs` },
      child: {
        esModuleURI: `${base}NulavioLookalikeChild.sys.mjs`,
        events: { focusin: { capture: true }, mousedown: { capture: true }, keydown: { capture: true }, pageshow: { createActor: false } },
      },
      // The engine matches a document's own address: a site's page, and the documents a page makes
      // that take its site (about:blank, about:srcdoc, blob:) or none (data:). Never an extension's
      // page (moz-extension:, Nulavio's own unlock, protection and phone pages) or a browser page.
      matches: ["http://*/*", "https://*/*", "about:blank", "about:srcdoc", "blob:*", "data:*"],
      allFrames: true,
      messageManagerGroups: ["browsers"],
      // Runs in web content processes: the parent trusts no data from them. The only message carries
      // no data, and the addresses come from the engine (documentURI, documentPrincipal), not from the page.
      safeForUntrustedWebProcess: true,
    });
  }

  /**
   * "Continue anyway" on the warning page, for the pair it showed (the `site` and `similar` that checkLogin()
   * gave it). That pair is remembered only if the module still finds it for the address from this
   * profile's saved logins: the saved logins can change while the warning is open, and the person confirmed the
   * pair they read, not another one. Otherwise nothing is remembered (`dismissed: false`), and the page says so.
   * What is saved is the module's own pair, never a site the page names.
   * `inPrivate` (the engine says the warning is in a private window): the pair is kept in memory for private windows
   * only. See #watchPrivate() for its lifetime.
   */
  async dismissFor(url, { site, similar, back = false, browser = null, inPrivate = false } = {}) {
    if (typeof site !== "string" || typeof similar !== "string" || !site || !similar) {
      return { dismissed: false };
    }
    // Start observing before the read below so a private session ending during the read invalidates it.
    if (inPrivate === true) {
      this.#watchPrivate();
    }
    const session = this.#privateSession;
    // "Continue" that goes back to the tab's page (a field in a frame): nothing is remembered unless the tab has a
    // page to go back to.
    if (back && !this.canGoBack(browser)) {
      fail("no-way-back");
    }
    const found = await this.#pairFor(url);
    if (back && !this.canGoBack(browser)) {
      fail("no-way-back"); // the tab left the warning while the saved logins were read
    }
    // Only from a read of the saved logins as they are now, checked in the same turn as the save: a change notified
    // while this call waited for the read clears the kept list.
    const shown = pairEntry(site, similar);
    if (!found || found.locked || found.saved !== this.#savedSites || pairEntry(found.site, found.similar) !== shown) {
      return { dismissed: false };
    }
    if (inPrivate === true) {
      if (session !== this.#privateSession) {
        return { dismissed: false }; // Gecko ended the private session during the read
      }
      this.#confirmPrivate(shown);
      return { dismissed: true };
    }
    // A pair already confirmed (in another tab with the same warning) is still the pair shown: kept as it is, in its
    // place in the list.
    if (!this.#confirmed(found.site, found.similar)) {
      this.dismiss(found.site, found.similar);
    }
    return { dismissed: true };
  }

  /** The warning the engine's actor opened in the tab of `browser` for a field in a frame: the entry of the tab's
     history it takes and its address. Its "continue" goes back to the entry before it (NulavioLookalikeParent). */
  bindWarning(browser, { index, url }) {
    this.#warnings.set(browser, { index, url });
  }

  /** Whether "continue" may go back in the tab of `browser`: the tab shows the warning the engine's actor opened in
     it, at the entry of its history it took (not one another extension opened, nor a later entry of it). */
  canGoBack(browser) {
    const warning = browser ? this.#warnings.get(browser) : null;
    const index = browser?.browsingContext?.sessionHistory?.index;
    return Boolean(
      warning && index > 0 && index === warning.index && browser.currentURI?.specIgnoringRef === warning.url
    );
  }

  /** Not asked again for this pair of sites (kept in this profile only), until it is removed in Settings: the list
     has no limit, so no pair is ever dropped to make room for another. */
  dismiss(site, similar) {
    const entry = pairEntry(site, similar);
    const raw = this.#dismissedRaw();
    const list = this.#dismissed(raw).filter(e => e !== entry);
    list.push(entry);
    const written = JSON.stringify(list);
    Services.prefs.setStringPref(PREF_DISMISSED, written);
    // The kept pairs were built from the list this call read: they only gain this pair, so the next check does not go
    // through the whole list again. Kept pairs built from another value (changed elsewhere) are rebuilt on that check.
    if (this.#confirmedCache.raw === raw) {
      this.#confirmedCache = { raw: written, pairs: this.#confirmedCache.pairs.add(entry) };
    }
  }

  /** The pairs the person chose to continue on, newest first (Settings › Passwords). */
  listConfirmed() {
    return this.#dismissed()
      .map(entry => {
        const [site = "", similar = ""] = String(entry).split(" ");
        return { site: displayHost(site), similar };
      })
      .filter(pair => pair.site && pair.similar)
      .reverse();
  }

  /** Undo "continue anyway": the warning comes back for this pair. Removing a pair that is not there changes nothing. */
  removeConfirmed(site, similar) {
    const wanted = pairEntry(site, similar);
    const left = this.#dismissed().filter(entry => {
      const [s = "", t = ""] = String(entry).split(" ");
      return pairEntry(s, t) !== wanted;
    });
    if (left.length) {
      Services.prefs.setStringPref(PREF_DISMISSED, JSON.stringify(left));
    } else {
      Services.prefs.clearUserPref(PREF_DISMISSED);
    }
    return this.listConfirmed();
  }
}

/** Two fields without whitespace (ECMAScript's \s and Unicode's White_Space, which adds U+0085) and one space. */
const PAIR_ENTRY = /^[^\s\p{White_Space}]+ [^\s\p{White_Space}]+$/u;

/** Whether an entry of the stored list has the form pairEntry() gives: text with exactly two fields, neither empty nor
   holding any whitespace (a tab, a line break, a no-break or ideographic space...), one ASCII space between them. */
function isPairEntry(entry) {
  return typeof entry === "string" && PAIR_ENTRY.test(entry);
}

/** A stored pair: both sites in the engine's ASCII form, as checkLogin() compares them. */
function pairEntry(site, similar) {
  const ace = host => {
    try {
      return Cc["@mozilla.org/network/idn-service;1"].getService(Ci.nsIIDNService).convertUTF8toACE(String(host)).toLowerCase();
    } catch {
      return String(host).toLowerCase();
    }
  };
  return `${ace(site)} ${ace(similar)}`;
}

export const NulavioPasswords = new Passwords();
