/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at http://mozilla.org/MPL/2.0/. */

/* Nulavio Guard at run time (docs/security/hardening.md, threat model S11).

   When the browser starts, compare this profile with what Nulavio recorded
   the last time: extensions, settings that protect you, certificate
   authorities you trust, security modules, programs registered to talk to
   extensions (native messaging), managed policies, user.js, and the default
   search engine. Anything that changed outside the browser is listed for
   review; nothing is reverted without the user's click.

   Detection, not prevention: a program running as you can also edit the
   record (kept in the profile, so it is encrypted with a protected profile
   and never readable while it is locked). It catches persistence left by
   tools and generic malware that do not know Nulavio. */

const lazy = {};
ChromeUtils.defineESModuleGetters(lazy, {
  SearchService: "moz-src:///toolkit/components/search/SearchService.sys.mjs",
  SessionStore: "moz-src:///browser/components/sessionstore/SessionStore.sys.mjs",
  AddonManager: "resource://gre/modules/AddonManager.sys.mjs",
  AddonManagerPrivate: "resource://gre/modules/AddonManager.sys.mjs",
  AsyncShutdown: "resource://gre/modules/AsyncShutdown.sys.mjs",
  NetUtil: "resource://gre/modules/NetUtil.sys.mjs",
  NulavioAI: "resource://builtin-addons/nulavio-shell/modules/NulavioAI.sys.mjs",
});

/* Lines the AI Bridge adds to user.js while an agent drives this profile, and removes afterwards. */
const AI_TEMPORARY = "nulavio-ai-temporary";

export const RECORD = "nulavio-guard.json";
const SCHEMA = 1;

/* Settings watched for changes made outside the browser. Exact names, or a
   prefix ending in "." for a whole branch. Kept short on purpose: each one
   protects the user or redirects their traffic or searches. */
export const WATCHED_PREFS = Object.freeze([
  "network.proxy.",
  "network.trr.mode",
  "network.trr.uri",
  "network.trr.custom_uri",
  "security.enterprise_roots.enabled",
  "security.tls.version.min",
  "security.ssl.require_safe_negotiation",
  "security.ssl.treat_unsafe_negotiation_as_broken",
  "security.cert_pinning.enforcement_level",
  "security.OCSP.enabled",
  "security.mixed_content.block_active_content",
  "security.sandbox.content.level",
  "security.sandbox.rdd.level",
  "security.sandbox.socket.process.level",
  "fission.autostart",
  "xpinstall.signatures.required",
  "extensions.autoDisableScopes",
  "extensions.enabledScopes",
  "extensions.webextensions.remote",
  "extensions.update.enabled",
  "devtools.debugger.remote-enabled",
  "devtools.chrome.enabled",
  "browser.safebrowsing.",
  "dom.security.https_only_mode",
  "browser.contentblocking.category",
  "privacy.trackingprotection.enabled",
  "privacy.fingerprintingProtection",
  "privacy.fingerprintingProtection.",
  "privacy.baselineFingerprintingProtection",
  "nulavio.fingerprinting.shareAccessibility", // tells sites the system's motion and contrast preferences (ADR 0018)
  "network.cookie.cookieBehavior",
  "browser.startup.homepage",
  "browser.newtabpage.enabled",
  "general.config.filename",
  "general.config.obscure_value",
  "signon.rememberSignons",
  "media.peerconnection.enabled",
]);

/* The two default search engines the Guard follows: the regular one and the one for private windows. */
const SEARCH_DEFAULTS = Object.freeze(["default", "private"]);

/* Watched settings whose seed (browser/config/prefs/baseline.js) came after profiles were in use, with the seed's
   value (#1319). Such a profile's Guard record has no value for the setting, and at the first start after the update
   the source launcher (`nulavio run`) writes the seed's value into its prefs.js while the browser is closed: the Guard
   took that for a change made outside. A change of a listed setting from no value to exactly that value is not
   reported. It goes by the setting and the two values alone, at every start and whoever wrote it, on every entry point:
   the value is also the build's default (distribution.ini), so a user value of it where there was none changes nothing
   in effect. The record does not keep the build's default of the start before, so this direction cannot be judged by
   the value in effect, and goes by this list. A seed added later to a watched setting goes here, or the launcher's
   write is reported once in every profile it ran (tests/unit/test_prefs_and_guard.py checks the list against the
   baseline). The engine does not save a user value equal to the default, so at the start after that one the value is
   gone from prefs.js; that change, to no value, is left out by the value in effect (Guard.withoutDefaultInEffect), as
   for every watched setting. Any other change of these settings is reported: off, from off to on, locked off, and taken
   out where the build's default is not the seed's value. */
export const SEEDS_ADDED_LATER = Object.freeze({
  "security.ssl.treat_unsafe_negotiation_as_broken": true,
});

/* Kinds of findings and whether the browser can undo them. */
export const UNDOABLE = Object.freeze(new Set(["extension-added", "extension-changed", "pref-changed", "root-added", "module-added", "search-changed"]));

export class GuardError extends Error {
  constructor(code, message = code) {
    super(message);
    this.name = "GuardError";
    this.code = code;
  }
}

function hex(bytes) {
  return Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("");
}

function sha256(bytes) {
  const hash = Cc["@mozilla.org/security/hash;1"].createInstance(Ci.nsICryptoHash);
  hash.init(Ci.nsICryptoHash.SHA256);
  hash.update(bytes, bytes.length);
  return hex(Uint8Array.from(hash.finish(false), c => c.charCodeAt(0)));
}

/* SHA-256 of a file, or of its size and time when it is larger than `maxBytes` (a program a native-messaging
   manifest starts can be any size). An extension's package is always read whole (packageFileDigest). */
async function fileDigest(path, maxBytes = 64 * 1024 * 1024) {
  try {
    const info = await IOUtils.stat(path);
    if (info.type !== "regular" || info.size > maxBytes) {
      return info.type === "regular" ? `size:${info.size}:mtime:${info.lastModified}` : null;
    }
    // Same lowercase hex as sha256(bytes), streamed off the main thread instead of
    // reading up to 64 MB into JS at startup.
    return await IOUtils.computeHexDigest(path, "sha256");
  } catch {
    return null;
  }
}

/** The SHA-256 of an extension's package, whatever its size: its size and time would let another file pass. */
const packageFileDigest = path => fileDigest(path, Infinity);

function prefValue(name) {
  switch (Services.prefs.getPrefType(name)) {
    case Ci.nsIPrefBranch.PREF_BOOL:
      return Services.prefs.getBoolPref(name);
    case Ci.nsIPrefBranch.PREF_INT:
      return Services.prefs.getIntPref(name);
    case Ci.nsIPrefBranch.PREF_STRING:
      return Services.prefs.getStringPref(name);
    default:
      return null;
  }
}

/* The digests of the policies Nulavio ships, written by scripts/build/make_distribution.py beside the Shell's code. */
const OWN_POLICIES_URL = "resource://builtin-addons/nulavio-shell/shared/own-policies.json";

/* Bookkeeping the engine itself writes under a watched branch (update times of the Safe Browsing lists). */
const ENGINE_BOOKKEEPING = /\.(lastupdatetime|nextupdatetime)$/;

/** A setting's value on the default branch (the engine's, the build's distribution.ini, autoconfig's defaultPref), or
    undefined when it has none or it cannot be read. */
function defaultValue(name) {
  const branch = Services.prefs.getDefaultBranch("");
  try {
    switch (branch.getPrefType(name)) {
      case Ci.nsIPrefBranch.PREF_BOOL:
        return branch.getBoolPref(name);
      case Ci.nsIPrefBranch.PREF_INT:
        return branch.getIntPref(name);
      case Ci.nsIPrefBranch.PREF_STRING:
        return branch.getStringPref(name);
      default:
        return undefined;
    }
  } catch {
    return undefined; // a setting with only a user value has a type and no default
  }
}

function watchedNames() {
  const names = new Set();
  for (const entry of WATCHED_PREFS) {
    for (const name of entry.endsWith(".") ? Services.prefs.getChildList(entry) : [entry]) {
      if (!ENGINE_BOOKKEEPING.test(name)) {
        names.add(name);
      }
    }
  }
  return [...names].sort();
}

// From the second start on, the engine fills some policies with empty defaults (SitePolicies: []):
// only policies that set something count.
function settingPolicies(policies) {
  const empty = v => v === null || v === undefined || (typeof v === "object" && !Object.keys(v).length);
  return Object.fromEntries(Object.entries(policies ?? {}).filter(([, v]) => !empty(v)));
}

/** What each policy of a set sets, as a digest: { name: SHA-256 of its value written one way }. Policies that
    set nothing are left out. */
export function policyDigests(policies) {
  const out = {};
  for (const [name, value] of Object.entries(settingPolicies(policies))) {
    out[name] = sha256(new TextEncoder().encode(sortedJSON(value)));
  }
  return out;
}

/** Whether the policies in effect are exactly Nulavio's own, given the digests of those (`shared/own-policies.json`,
    written when the build's policies are: scripts/build/make_distribution.py). Something that is not a set of
    policies, or digests that could not be read, equal nothing. */
export function ownPolicies(active, digests) {
  const usable = v => !!v && typeof v === "object" && !Array.isArray(v);
  return usable(active) && usable(digests) && sortedJSON(policyDigests(active)) === sortedJSON(digests);
}

function sortedJSON(value) {
  if (Array.isArray(value)) {
    return `[${value.map(sortedJSON).join(",")}]`;
  }
  if (value && typeof value === "object") {
    return `{${Object.keys(value)
      .sort()
      .map(k => `${JSON.stringify(k)}:${sortedJSON(value[k])}`)
      .join(",")}}`;
  }
  return JSON.stringify(value ?? null);
}


class Guard {
  #state = null; // { snapshot, pending, expected, owned }
  #listening = false;
  #observer = null;
  #diskObserver = null;
  #barObserver = null;
  #bar = null; // { textFor(count, theOnlyFinding), button }
  #own = []; // prefs (names or "branch." prefixes) Nulavio itself changed at this start
  #owned = {}; // { name: value }: the value of a setting that Nulavio itself holds as its own at this start (ownPrefValue)
  #ownedFrom = {}; // { name: value }: the value Nulavio found there before it wrote its own, at this start (ownPrefValue)
  #timer = null;
  #checked = null;
  #wanted = false; // a look at the record was asked for while the start-up check was still at work
  #looks = Promise.resolve(); // serialize refreshes and review decisions that write the same record
  #firstSearchRead = true;
  #touched = new Set(); // extensions the browser itself installed, removed, turned on or off since the last look
  #scanning = 0; // our own readings of the extensions folders under way

  get #profileDir() {
    return Services.dirsvc.get("ProfD", Ci.nsIFile).path;
  }

  get #recordPath() {
    return PathUtils.join(this.#profileDir, RECORD);
  }

  // -- collecting ----------------------------------------------------------

  async #extensions() {
    // The engine registers extensions placed in the profile folder only when it scans for them
    // (after start-up, for its "added by another program" prompt); scan now, with its own function.
    this.#scanning++;
    try {
      await lazy.AddonManagerPrivate.getNewSideloads().catch(() => []);
    } finally {
      this.#scanning--;
    }
    // The engine's own and Nulavio's built-in Shell are left out.
    const addons = (await lazy.AddonManager.getAddonsByTypes(["extension"])).filter(a => !(a.isBuiltin || a.isSystem || a.hidden));
    // The file itself, not the engine's word for it (#136): the engine keeps reading a replaced file through
    // the archive it had open, and says the old version for as long as it runs, and after.
    const digests = await Promise.all(addons.map(addon => Guard.packageDigest(addon)));
    const out = {};
    addons.forEach((addon, i) => {
      out[addon.id] = {
        name: String(addon.name ?? addon.id),
        version: String(addon.version ?? ""),
        active: Boolean(addon.isActive),
        foreign: Boolean(addon.foreignInstall),
        // Installed by a managed policy (Nulavio's own policies.json installs uBlock Origin): a change
        // of policies is reported as such, so the extension it brings is not reported again.
        policy: addon.installTelemetryInfo?.source === "enterprise-policy",
        digest: digests[i],
      };
    });
    return out;
  }

  /** The SHA-256 of an extension's package as it is on disk now, or null when it has no one file to read. */
  static async packageDigest(addon) {
    try {
      const uri = addon?.getResourceURI();
      const file = uri instanceof Ci.nsIJARURI ? uri.JARFile.QueryInterface(Ci.nsIFileURL).file : null;
      return file ? await packageFileDigest(file.path) : null;
    } catch {
      return null;
    }
  }

  #prefs() {
    const out = {};
    for (const name of watchedNames()) {
      if (Services.prefs.prefHasUserValue(name) || Services.prefs.prefIsLocked(name)) {
        out[name] = prefValue(name);
      }
    }
    return out;
  }

  /** The default-branch value of each watched setting that has one: what is in effect where the profile has no value
      of its own and nothing locks it. Not kept in the record. */
  #defaults() {
    const out = {};
    for (const name of watchedNames()) {
      const value = defaultValue(name);
      if (value !== undefined) {
        out[name] = value;
      }
    }
    return out;
  }

  async #roots() {
    const certdb = Cc["@mozilla.org/security/x509certdb;1"].getService(Ci.nsIX509CertDB);
    // Only this profile's own certificate store (cert9.db), the NSS internal module's tokens (their
    // names are localized). The built-in roots and the tokens of other modules are not in it; a new
    // module is reported as such.
    const db = Cc["@mozilla.org/security/pkcs11moduledb;1"].getService(Ci.nsIPKCS11ModuleDB);
    const internal = new Set();
    for (const module of await db.listModules()) {
      const tokens = module.slots.map(slot => slot.tokenName);
      if (!module.libName && !tokens.includes("Builtin Object Token")) {
        tokens.forEach(token => internal.add(token));
      }
    }
    const out = {};
    for (const cert of await certdb.getCerts()) {
      if (!internal.has(cert.tokenName)) {
        continue;
      }
      if (cert.certType !== Ci.nsIX509Cert.CA_CERT || !certdb.isCertTrusted(cert, Ci.nsIX509Cert.CA_CERT, Ci.nsIX509CertDB.TRUSTED_SSL)) {
        continue; // only authorities trusted to vouch for websites
      }
      out[cert.sha256Fingerprint] = { subject: cert.subjectName };
    }
    return out;
  }

  async #modules() {
    const db = Cc["@mozilla.org/security/pkcs11moduledb;1"].getService(Ci.nsIPKCS11ModuleDB);
    const gre = Services.dirsvc.get("GreD", Ci.nsIFile).path;
    const out = {};
    for (const module of await db.listModules()) {
      if (!module.libName || module.libName.startsWith(gre + "/")) {
        continue; // NSS's internal module and modules shipped with the engine
      }
      out[module.name] = { library: module.libName };
    }
    return out;
  }

  #policies() {
    if (Services.policies.status !== Ci.nsIEnterprisePolicies.ACTIVE) {
      return null;
    }
    const active = settingPolicies(Services.policies.getActivePolicies());
    return { names: Object.keys(active).sort(), digest: sha256(new TextEncoder().encode(sortedJSON(active))) };
  }

  /**
   * Whose the managed policies in effect are: "none" (no policy is active), "own" (exactly the ones Nulavio
   * ships, by their digests) or "other" (anything else: one added, removed or changed, in a system file or
   * in the application's own distribution/policies.json, or digests that could not be read). `count` is how
   * many are in effect. Never "own" on a doubt: the settings page drops the engine's "managed" line only for "own".
   */
  async policiesOrigin() {
    if (Services.policies.status !== Ci.nsIEnterprisePolicies.ACTIVE) {
      return { origin: "none", count: 0 };
    }
    const active = settingPolicies(Services.policies.getActivePolicies());
    // What Nulavio's own policies are comes from inside the Shell, not from distribution/policies.json: that
    // file is where the engine reads its policies, and where an administrator adds one. Compared with itself
    // it would always say "own".
    let own = null;
    try {
      // A file of the Shell itself, read as the options file is (NulavioPersonalise): nothing leaves the browser.
      const text = await new Promise((resolve, reject) => {
        lazy.NetUtil.asyncFetch({ uri: OWN_POLICIES_URL, loadUsingSystemPrincipal: true }, (stream, status) => {
          if (!Components.isSuccessCode(status)) {
            reject(new Error("own-policies.json is missing"));
            return;
          }
          resolve(lazy.NetUtil.readInputStreamToString(stream, stream.available(), { charset: "UTF-8" }));
        });
      });
      own = JSON.parse(text).policies;
    } catch (e) {
      console.error("Nulavio Guard: the list of Nulavio's own policies could not be read", e);
    }
    return { origin: ownPolicies(active, own) ? "own" : "other", count: Object.keys(active).length };
  }

  async #hosts() {
    const out = {};
    const dirs = ["XREUserNativeManifests", "XRESysNativeManifests"].map(key => {
      try {
        return Services.dirsvc.get(key, Ci.nsIFile).path;
      } catch {
        return null;
      }
    });
    for (const base of dirs.filter(Boolean)) {
      for (const type of ["native-messaging-hosts", "pkcs11-modules", "managed-storage"]) {
        const dir = PathUtils.join(base, type);
        let children = [];
        try {
          children = await IOUtils.getChildren(dir);
        } catch {
          continue;
        }
        for (const file of children.filter(p => p.endsWith(".json")).sort()) {
          let manifest = null;
          let raw;
          try {
            raw = await IOUtils.read(file, { maxBytes: 256 * 1024 });
            manifest = JSON.parse(new TextDecoder().decode(raw));
          } catch {
            out[file] = { type, name: PathUtils.filename(file), digest: raw ? sha256(raw) : null, program: null, programDigest: null };
            continue;
          }
          const program = typeof manifest?.path === "string" ? manifest.path : null;
          out[file] = {
            type,
            name: String(manifest?.name ?? PathUtils.filename(file)),
            digest: sha256(raw),
            program,
            programDigest: program && program.startsWith("/") ? await fileDigest(program) : null,
          };
        }
      }
    }
    return out;
  }

  /* user.js by content: blank lines and the AI Bridge's own temporary lines do not count. */
  async #userJs() {
    let text;
    try {
      text = await IOUtils.readUTF8(PathUtils.join(this.#profileDir, "user.js"));
    } catch {
      return null;
    }
    const lines = text
      .split("\n")
      .map(line => line.trim())
      .filter(line => line && !line.includes(AI_TEMPORARY));
    return lines.length ? sha256(new TextEncoder().encode(lines.join("\n"))) : null;
  }

  async #search() {
    try {
      await lazy.SearchService.init();
      return {
        default: (await lazy.SearchService.getDefault())?.name ?? null,
        private: (await lazy.SearchService.getDefaultPrivate())?.name ?? null,
      };
    } catch {
      return null;
    }
  }

  async snapshot() {
    return (await this.#taken()).snapshot;
  }

  /**
   * A snapshot, and the values Nulavio held as its own (ownPrefValue) when it read the settings, with the ones it found
   * before it wrote them, and the settings' default-branch values (#1319): all in one step, with no wait between them,
   * so that each goes with the others (OpenCodeReview on #825). A change of any after that is the next look's.
   */
  async #taken() {
    const build = Services.appinfo.appBuildID;
    const extensions = await this.#extensions();
    const prefs = this.#prefs();
    const owned = { ...this.#owned };
    const from = { ...this.#ownedFrom };
    const defaults = this.#defaults();
    const snapshot = {
      build,
      extensions,
      prefs,
      roots: await this.#roots(),
      modules: await this.#modules(),
      hosts: await this.#hosts(),
      policies: this.#policies(),
      userJs: await this.#userJs(),
      search: await this.#search(),
    };
    return { snapshot, owned, from, defaults };
  }

  // -- comparing -------------------------------------------------------------

  static compare(before, after) {
    const findings = [];
    const add = (kind, key, details) => findings.push({ id: `${kind}:${key}`, kind, key, ...details });
    for (const [id, now] of Object.entries(after.extensions ?? {})) {
      const then = before.extensions?.[id];
      if (!then) {
        if (!now.policy) {
          add("extension-added", id, { after: now });
        }
      } else if (then.version !== now.version || (!then.active && now.active) || Guard.otherFile(then, now)) {
        // A new version, another file (whatever version the engine says), or a disabled extension turned on,
        // without the browser doing it.
        add("extension-changed", id, { before: then, after: now });
      }
    }
    for (const [id, then] of Object.entries(before.extensions ?? {})) {
      if (!after.extensions?.[id]) {
        add("extension-removed", id, { before: then });
      }
    }
    const names = new Set([...Object.keys(before.prefs ?? {}), ...Object.keys(after.prefs ?? {})]);
    for (const name of [...names].sort()) {
      const then = before.prefs?.[name] ?? null;
      const now = after.prefs?.[name] ?? null;
      if (then !== now) {
        add("pref-changed", name, { before: then, after: now });
      }
    }
    for (const [fingerprint, now] of Object.entries(after.roots ?? {})) {
      if (!before.roots?.[fingerprint]) {
        add("root-added", fingerprint, { after: now });
      }
    }
    for (const [name, now] of Object.entries(after.modules ?? {})) {
      const then = before.modules?.[name];
      if (!then || then.library !== now.library) {
        add("module-added", name, { before: then ?? null, after: now });
      }
    }
    for (const [file, now] of Object.entries(after.hosts ?? {})) {
      const then = before.hosts?.[file];
      if (!then) {
        add("host-added", file, { after: now });
      } else if (then.digest !== now.digest || then.program !== now.program || then.programDigest !== now.programDigest) {
        add("host-changed", file, { before: then, after: now });
      }
    }
    // An update of Nulavio itself may bring new managed settings (its own policies.json).
    const updated = Boolean(before.build && after.build && before.build !== after.build);
    if (!updated && (before.policies?.digest ?? null) !== (after.policies?.digest ?? null)) {
      add("policies-changed", "policies", { before: before.policies ?? null, after: after.policies ?? null });
    }
    if (before.userJs !== after.userJs && after.userJs !== null) {
      add(before.userJs === null ? "userjs-added" : "userjs-changed", "user.js", {});
    }
    // A record without the search defaults (a record from before this check, or one whose first start could not
    // read them) is not compared against: there is no previous engine to name or put back (#896). The record takes
    // them at this start.
    const search = Guard.compareSearch(before.search, after.search);
    if (search) findings.push(search);
    return findings;
  }

  static compareSearch(before, after) {
    if (!before || !after || !Guard.searchChanges(before, after).length) return null;
    return { id: "search-changed:search", kind: "search-changed", key: "search", before, after };
  }

  /** Which of the two search defaults differ between two readings: "default" (the regular one), "private". */
  static searchChanges(before, after) {
    return SEARCH_DEFAULTS.filter(part => (before?.[part] ?? null) !== (after?.[part] ?? null));
  }

  /** Keep the original target for each outstanding context. New differences are reported only on the first
   * readable comparison of a session; during the session an unreported context follows the person's choices. */
  #reconcileSearch(current, targets = null) {
    const { pending, snapshot } = this.#state;
    const index = pending.findIndex(f => f.kind === "search-changed");
    const waiting = pending[index];
    if (!current) {
      // Older records could contain a card for a reading that had never succeeded.
      if (waiting && !waiting.before) pending.splice(index, 1);
      return null;
    }
    if (!targets) {
      targets = { ...(this.#firstSearchRead && snapshot.search ? snapshot.search : current) };
      if (waiting?.before && waiting.after) {
        for (const part of Guard.searchChanges(waiting.before, waiting.after)) targets[part] = waiting.before[part];
      }
    }
    this.#firstSearchRead = false;
    snapshot.search = current;
    const change = Guard.compareSearch(targets, current);
    if (change) {
      const card = { ...change, at: waiting?.at ?? new Date().toISOString() };
      if (waiting) pending[index] = card;
      else pending.push(card);
      return card;
    }
    if (waiting) pending.splice(index, 1);
    return null;
  }

  /**
   * Whether an extension's package is another file than the record's: its digest differs, or it had one and can
   * no longer be read. A record written before digests were kept has none: nothing to compare, and the digest
   * is taken into the record at that look.
   */
  static otherFile(then, now) {
    return typeof then?.digest === "string" && then.digest !== (now?.digest ?? null);
  }

  /**
   * Updates the engine itself holds for the next start, from its list of installs: { id: version }.
   * An extension can ask the engine to wait before it is replaced (uBlock Origin does); the engine
   * then keeps the verified file and installs it when the browser starts again.
   */
  static heldUpdates(installs) {
    const out = {};
    for (const install of installs ?? []) {
      const id = install?.existingAddon?.id;
      if (install?.state === lazy.AddonManager.STATE_POSTPONED && id && install.version) {
        out[id] = String(install.version);
      }
    }
    return out;
  }

  /**
   * Findings without the engine's own held updates: an extension that only went to the version the record
   * expected, and whose file is the very one the engine held (`installed`: { id: digest of the file there
   * now }). Anything else about it is still reported: another version, another file with that version, a
   * file whose digest could not be taken on either side, turned on while closed.
   */
  /**
   * Whether a difference in the extensions, found while the browser runs, was made outside it. An extension that
   * appeared: when another program placed it (the engine marks those). Any other difference (another version,
   * turned on, gone): unless the browser itself installed, updated, removed, turned on or off that extension
   * since the last look (`touched`: the engine announces each of those). What the browser did is followed, not
   * reported; what it did not announce was done to its files.
   */
  static madeOutside(finding, touched = new Set()) {
    if (finding.kind === "extension-added") {
      return Boolean(finding.after?.foreign);
    }
    return !touched.has(finding.key);
  }

  /**
   * Findings of the start-up check without what the browser itself did to an extension while the check was at
   * work (`touched`): an install or an update that began before the snapshot was taken and ended after it is
   * the browser's doing, as it is at any later look. The look that follows takes its result into the record.
   */
  static withoutOwnDoings(findings, touched = new Set()) {
    // An extension another program placed stays reported whatever the browser did to it since (as in
    // madeOutside): the look that follows would find it already in the record and say nothing.
    const placed = f => f.kind === "extension-added" && Boolean(f.after?.foreign);
    return findings.filter(f => !f.kind.startsWith("extension-") || !touched.has(f.key) || placed(f));
  }

  /** Without a setting of SEEDS_ADDED_LATER that went from no value to exactly its seed's value (#1319). */
  static withoutLauncherSeeds(findings) {
    const seeded = f =>
      f.kind === "pref-changed" && f.before === null && Object.hasOwn(SEEDS_ADDED_LATER, f.key) && f.after === SEEDS_ADDED_LATER[f.key];
    return findings.filter(f => !seeded(f));
  }

  /**
   * Without a setting whose own value is gone (no user value, not locked) where the default branch now holds exactly
   * the value the record kept (`defaults`, read with the settings): the value in effect did not change (#1319). The
   * source launcher writes a seed's value into prefs.js and the engine keeps it for that session; where it equals the
   * build's default (a seed distribution.ini also sets) the engine does not save it, so at the next start the value is
   * gone. Turned off, locked off, or gone where the default is another value or none, it is still reported.
   */
  static withoutDefaultInEffect(findings, defaults = {}) {
    const same = f =>
      f.kind === "pref-changed" && f.after === null && f.before !== null && Object.hasOwn(defaults, f.key) && defaults[f.key] === f.before;
    return findings.filter(f => !same(f));
  }

  static withoutHeldUpdates(findings, expected, installed = {}) {
    const held = f => {
      const kept = f.kind === "extension-changed" && Object.hasOwn(expected ?? {}, f.key) ? expected[f.key] : null;
      return Boolean(
        kept && typeof kept === "object" && kept.version === f.after.version &&
        kept.digest && kept.digest === installed?.[f.key] && f.before.active === f.after.active
      );
    };
    return findings.filter(f => !held(f));
  }

  // -- the record ----------------------------------------------------------------

  async #load() {
    try {
      const data = await IOUtils.readJSON(this.#recordPath);
      if (data?.schema === SCHEMA && data.snapshot && typeof data.snapshot === "object") {
        const expected = data.expected && typeof data.expected === "object" && !Array.isArray(data.expected) ? data.expected : {};
        return { snapshot: data.snapshot, pending: Array.isArray(data.pending) ? data.pending : [], expected, owned: Guard.ownedValues(data.owned) };
      }
    } catch {}
    return null;
  }

  async #save() {
    const { snapshot, pending, expected = {}, owned = {} } = this.#state;
    await IOUtils.writeJSON(
      this.#recordPath,
      { schema: SCHEMA, updated: new Date().toISOString(), snapshot, pending, expected, owned },
      { tmpPath: `${this.#recordPath}.tmp` }
    );
    await IOUtils.setPermissions(this.#recordPath, 0o600).catch(() => {});
    Services.obs.notifyObservers(null, "nulavio-guard-changed");
  }

  /** Why the Guard does not watch this instance: a temporary profile, or one an agent drives right now. */
  async #skipReason() {
    if (Services.prefs.getBoolPref("nulavio.profile.temporary", false)) {
      return "temporary";
    }
    if (await lazy.NulavioAI.workspaceAgent().catch(() => null)) {
      return "ai-workspace";
    }
    return null;
  }

  /**
   * Compare with the last record, once per session. New differences are added
   * to the findings waiting for review; the record then holds the current state.
   */
  check() {
    this.#checked ??= this.#inOrder(() => this.#check()).catch(e => {
      console.error("Nulavio Guard: check failed", e);
      this.#checked = null;
      throw e;
    });
    return this.#checked;
  }

  async #check() {
    const skipped = await this.#skipReason();
    if (skipped) {
      return { state: "skipped", reason: skipped, findings: [] };
    }
    this.#listen(); // changes made while the snapshot is taken are recorded right after it
    const { snapshot: now, owned: ownedNow, from: ownedFrom, defaults } = await this.#taken();
    const saved = await this.#load();
    const expected = await this.#heldUpdates(); // what the engine holds now, for the start after this one
    if (!saved) {
      this.#state = { snapshot: now, pending: [], expected, owned: ownedNow };
      this.#firstSearchRead = !now.search;
      await this.#save();
      this.#lookAgainIfAsked();
      return { state: "first", findings: [] };
    }
    const own = name => this.#own.some(entry => (entry.endsWith(".") ? name.startsWith(entry) : name === entry));
    // An update the engine downloaded during the last session and installed as this one started is the
    // browser's own doing, like an update made while it runs: not a change made outside it.
    const installed = {};
    for (const id of Object.keys(saved.expected)) {
      installed[id] = await this.#installedDigest(id);
    }
    // What the engine announced for an extension since this check began listening is not consumed here: the
    // look that follows (asked for by the same announcement) still counts it, and follows the result. A seed added
    // later, from no value to exactly its value, is left out (SEEDS_ADDED_LATER, #1319), and so is a setting whose
    // own value is gone where the default now holds that very value (withoutDefaultInEffect, #1319).
    const { search: previousSearch, ...previous } = saved.snapshot;
    const found = Guard.withoutDefaultInEffect(Guard.withoutLauncherSeeds(Guard.withoutOwnDoings(
      Guard.withoutHeldUpdates(Guard.compare(previous, now), saved.expected, installed),
      this.#touched
    )), defaults).filter(f => f.kind !== "pref-changed" || !own(f.key));
    const fresh = Guard.withoutOwnValues(found, saved.owned, ownedNow, ownedFrom);
    const seen = new Set(fresh.map(f => f.id));
    const at = new Date().toISOString();
    const pending = [...saved.pending.filter(f => !seen.has(f.id)), ...fresh.map(f => ({ ...f, at }))];
    this.#state = { snapshot: { ...now, search: previousSearch ?? null }, pending, expected, owned: ownedNow };
    this.#reconcileSearch(now.search);
    await this.#save();
    this.#lookAgainIfAsked();
    return { state: pending.length ? "changed" : "clean", findings: this.findings() };
  }

  /** The engine's notice, or a change in the browser, came while the start-up check was at work: look now. */
  #lookAgainIfAsked() {
    if (this.#wanted) {
      this.#wanted = false;
      this.#scheduleRefresh();
    }
  }

  /** What the engine holds for the next start: { id: { version, digest } }, the digest being that of the file it
      keeps in the profile's staging folder. The version alone would also fit another file. */
  async #heldUpdates() {
    const out = {};
    for (const [id, version] of Object.entries(Guard.heldUpdates(await lazy.AddonManager.getAllInstalls().catch(() => [])))) {
      out[id] = { version, digest: await packageFileDigest(PathUtils.join(this.#profileDir, "extensions", "staged", `${id}.xpi`)) };
    }
    return out;
  }

  /** The digest of an installed extension's file as it is now, or null when it has none to read. */
  async #installedDigest(id) {
    return Guard.packageDigest(await lazy.AddonManager.getAddonByID(id).catch(() => null));
  }

  /** Settings Nulavio itself changes at this start (its own defaults): not changes made outside the browser. */
  ownPrefChanges(entries) {
    this.#own.push(...entries);
  }

  /**
   * The value of a setting that Nulavio itself holds as its own at this start (null: none), kept in the record for the
   * next start (#654), and the value Nulavio found there before it wrote it (`from`; null: none), kept for this start
   * only. The fingerprinting module holds the set it makes from the build's default, and writes it again at each
   * start; with a build whose default changed, that write is Nulavio's own. Only the record says which value was
   * Nulavio's at the last start: never the profile at this one, which a program can change while the browser is closed
   * (the module's own memory of its set included). And only `from` says that Nulavio wrote over exactly that value,
   * not over one put there while the browser was closed (OpenCodeReview on #825, round 3).
   */
  ownPrefValue(name, value, from = null) {
    const key = String(name);
    const plain = Guard.ownedValues({ value, from });
    if (plain.value === undefined) {
      delete this.#owned[key];
      delete this.#ownedFrom[key];
    } else {
      this.#owned[key] = plain.value;
      if (plain.from === undefined) {
        delete this.#ownedFrom[key];
      } else {
        this.#ownedFrom[key] = plain.from;
      }
    }
    // The record takes it with the prefs, at the next look (#look); one asked for while the start-up check is at
    // work comes when that check ends. Before the check begins, the check itself takes it.
    if (this.#state) {
      this.#scheduleRefresh();
    } else if (this.#listening) {
      this.#wanted = true;
    }
  }

  /** The record's own values, as ownPrefValue keeps them: plain values by name, anything else left out. */
  static ownedValues(owned) {
    if (!owned || typeof owned !== "object" || Array.isArray(owned)) {
      return {};
    }
    return Object.fromEntries(Object.entries(owned).filter(([, value]) => ["string", "number", "boolean"].includes(typeof value)));
  }

  /**
   * Findings without a setting Nulavio itself rewrote: one whose value went from exactly the value the record held as
   * Nulavio's (`before`, the last start's ownPrefValue) to exactly the value Nulavio holds as its own now (`after`),
   * which Nulavio wrote over exactly that value (`from`, what it found before its write at this start). Not by name,
   * as ownPrefChanges. A setting the record held at another value, or not as Nulavio's (a person's own set, also when
   * the module's memory was changed while the browser was closed to name it), that holds another value now, or that
   * held another value (or none) when Nulavio wrote its own (a set, this build's included, put in or taken out of the
   * closed profile), is still reported.
   */
  static withoutOwnValues(findings, before = {}, after = {}, from = {}) {
    const has = f => [before, after, from].every(values => Object.hasOwn(values, f.key));
    const own = f => has(f) && before[f.key] === f.before && from[f.key] === f.before && after[f.key] === f.after;
    return findings.filter(f => f.kind !== "pref-changed" || !own(f));
  }

  findings() {
    return (this.#state?.pending ?? []).map(f => ({ ...f, undoable: UNDOABLE.has(f.kind) }));
  }

  // -- keeping the record current during the session --------------------------------

  /* Changes the user makes in the browser are not "made outside it": the
     record follows extensions, watched settings and the default search
     engine as they change, and is written again when the browser quits.
     Certificate authorities, security modules, native-messaging manifests,
     policies and user.js keep the state seen at start-up: a change to them
     while the browser runs (including one made in its certificate manager)
     is reported at the next start, so nothing reaches the record unseen. */
  #listen() {
    if (this.#listening) {
      return;
    }
    this.#listening = true;
    const refresh = () => this.#scheduleRefresh();
    // What the browser itself does to an extension is followed. The engine announces each of these as it begins
    // and as it ends; a difference in an extension that it did not announce is not the browser's doing.
    const touched = addon => {
      if (addon?.id) {
        this.#touched.add(addon.id);
      }
      this.#scheduleRefresh();
    };
    lazy.AddonManager.addAddonListener({
      // As each begins, too: the engine can find the file of an install under way before it says "installed".
      onInstalling: touched,
      onInstalled: touched,
      onUninstalling: touched,
      onUninstalled: touched,
      onEnabling: touched,
      onEnabled: touched,
      onDisabling: touched,
      onDisabled: touched,
      onOperationCancelled: touched, // "Undo" after "Remove": on again, and nothing else is said
    });
    const installing = install => touched(install?.existingAddon ?? install?.addon);
    lazy.AddonManager.addInstallListener({
      onInstallStarted: installing,
      onInstallEnded: installing,
      // The engine downloaded an update and keeps it for the next start: the record notes the version to expect.
      onInstallPostponed: refresh,
      onInstallCancelled: refresh,
    });
    // Held for the whole session (the observers below are weak).
    this.#observer = { observe: refresh, QueryInterface: ChromeUtils.generateQI(["nsIObserver", "nsISupportsWeakReference"]) };
    for (const entry of WATCHED_PREFS) {
      Services.prefs.addObserver(entry, this.#observer, true);
    }
    Services.obs.addObserver(this.#observer, "browser-search-engine-modified", true);
    // The engine reads the profile's extensions folder a little after start-up, and its reading can end after
    // the start-up check took its snapshot (its scan and ours can overlap, and the one that came second does not
    // wait for the first). This is the engine saying it has taken in what it found on disk: an extension placed
    // there, a file replaced by another version. Look again. Our own reading can cause the notice too, and the
    // look under way reads the list after it: asking again then would have the Guard answer itself once a second
    // for as long as the engine finds something.
    this.#diskObserver = {
      observe: () => {
        if (!this.#scanning) {
          this.#scheduleRefresh();
        }
      },
      QueryInterface: ChromeUtils.generateQI(["nsIObserver", "nsISupportsWeakReference"]),
    };
    Services.obs.addObserver(this.#diskObserver, "xpi-provider:database-updated", true);
    lazy.AsyncShutdown.appShutdownConfirmed.addBlocker("Nulavio Guard: record", () => this.#refresh());
  }

  #scheduleRefresh() {
    if (this.#timer) {
      return;
    }
    this.#timer = Cc["@mozilla.org/timer;1"].createInstance(Ci.nsITimer);
    this.#timer.initWithCallback(() => this.#refresh().catch(e => console.error("Nulavio Guard", e)), 1000, Ci.nsITimer.TYPE_ONE_SHOT);
  }

  /** Bring the record up to date with what the browser did, and report what it did not do. One at a time. */
  #refresh() {
    return this.#inOrder(() => this.#look());
  }

  #inOrder(operation) {
    const result = this.#looks.then(operation);
    this.#looks = result.catch(() => {});
    return result;
  }

  async #look() {
    this.#timer?.cancel();
    this.#timer = null;
    if (!this.#state) {
      this.#wanted = true; // the start-up check is still at work: it looks again when it ends
      return;
    }
    const earlier = this.#touched;
    this.#touched = new Set(); // what the browser does from here on is for the next look as well
    let extensions, search, expected;
    try {
      [extensions, search, expected] = await Promise.all([this.#extensions(), this.#search(), this.#heldUpdates()]);
    } catch (e) {
      earlier.forEach(id => this.#touched.add(id)); // nothing was read: what the browser did still counts
      throw e;
    }
    const touched = new Set([...earlier, ...this.#touched]);
    // What the browser did not do to an extension is reported, not taken into the record, also when it is only
    // found during the session: an extension placed in the profile, another version, another file under the
    // same version (the engine goes on saying the old one for a file replaced while it runs), a file gone.
    const before = { extensions: this.#state.snapshot.extensions };
    const pendingIds = new Set(this.#state.pending.map(f => f.id));
    const at = new Date().toISOString();
    let grew = false;
    for (const finding of Guard.compare(before, { extensions })) {
      if (Guard.madeOutside(finding, touched) && !pendingIds.has(finding.id)) {
        this.#state.pending.push({ ...finding, at });
        grew = true;
      } else if (finding.kind === "extension-changed" && pendingIds.has(finding.id)) {
        // #337: the engine takes in a file replaced while it was closed a little after the start-up check that
        // reported it. For that same file, the waiting finding says what the engine says now (its version).
        const waiting = this.#state.pending.find(f => f.id === finding.id);
        if (waiting.after?.digest && waiting.after.digest === finding.after?.digest) {
          waiting.after = finding.after;
        }
      }
    }
    // The prefs, and what Nulavio holds as its own among them, in one step (as #taken).
    this.#state.snapshot = { ...this.#state.snapshot, extensions, prefs: this.#prefs() };
    const count = this.#state.pending.length;
    this.#reconcileSearch(search);
    this.#state.owned = { ...this.#owned };
    this.#state.expected = expected;
    await this.#save();
    if (grew || count !== this.#state.pending.length) this.#updateBar();
  }

  // -- the user's decisions ------------------------------------------------------------

  /**
   * "keep": the change stays and leaves the list. "undo": remove what was
   * added or restore the previous value, then leave the list.
   */
  async resolve(id, action) {
    await this.check();
    return this.#inOrder(() => this.#resolve(id, action));
  }

  async #resolve(id, action) {
    const finding = this.#state?.pending.find(f => f.id === id);
    if (!finding) {
      throw new GuardError("not-found");
    }
    if (action === "undo") {
      if (!UNDOABLE.has(finding.kind)) {
        throw new GuardError("not-undoable");
      }
      if (finding.kind === "search-changed") return this.#restoreSearch();
      await this.#undo(finding);
    } else if (action !== "keep") {
      throw new GuardError("bad-action");
    }
    this.#state.pending = this.#state.pending.filter(f => f.id !== id);
    this.#updateBar();
    if (action === "undo") {
      const snapshot = this.#state.snapshot;
      if (finding.kind === "root-added" || finding.kind === "module-added") {
        const part = finding.kind === "root-added" ? "roots" : "modules";
        snapshot[part] = Object.fromEntries(Object.entries(snapshot[part] ?? {}).filter(([key]) => key !== finding.key));
      } else {
        await this.#look();
        return this.findings();
      }
    }
    await this.#save();
    return this.findings();
  }

  #updateBar() {
    if (!this.#bar) return;
    if (this.#state.pending.length) this.showBar();
    else this.hideBar();
  }

  async #restoreSearch() {
    let current = await this.#search();
    if (!current) throw new GuardError("search-unreadable");
    const card = this.#reconcileSearch(current);
    const wanted = card ? Guard.searchChanges(card.before, current) : [];
    const missing = new Set();
    for (const part of wanted) {
      if (current[part] === card.before[part]) continue;
      // Gecko's private setter enables the split itself, or changes the regular engine if the feature is off.
      const split = Services.prefs.getBoolPref("browser.search.separatePrivateDefault.featureGate", false) &&
                    Services.prefs.getBoolPref("browser.search.separatePrivateDefault.enabled", false);
      try {
        const service = lazy.SearchService;
        const engine = service.getEngineByName(card.before[part]);
        if (!engine) {
          if (card.before[part]) missing.add(part);
          continue;
        }
        if (engine.hidden) continue;
        // A linked engine can still be missing. Check its availability before deciding which setters are safe.
        if (!split && (part === "private" || !wanted.includes("private"))) continue;
        if (part === "default") await service.setDefault(engine, service.CHANGE_REASON.USER);
        else await service.setDefaultPrivate(engine, service.CHANGE_REASON.USER_PRIVATE_SPLIT);
      } catch {
        // A setter can throw after a side effect. Its effective result determines the card, as for a fallback.
      }
      current = await this.#search();
      if (!current) throw new GuardError("search-unreadable");
    }
    const remaining = this.#reconcileSearch(current, card?.before);
    const left = remaining ? Guard.searchChanges(remaining.before, current) : [];
    const context = left.length === 2 ? "both" : left[0];
    this.#updateBar();
    try {
      await this.#save();
    } catch {
      // The previous atomic record survives. The next successful write (or next start) reconciles it again.
      Services.obs.notifyObservers(null, "nulavio-guard-changed");
      throw new GuardError(`search-save-${context ?? "restored"}`);
    }
    if (left.length) {
      if (left.every(part => missing.has(part))) {
        throw new GuardError(left.length === wanted.length ? "engine-gone" : `engine-gone-${context}`);
      }
      throw new GuardError(`search-restore-${context}`);
    }
    return this.findings();
  }

  async #undo(finding) {
    switch (finding.kind) {
      case "extension-added":
      case "extension-changed": {
        const addon = await lazy.AddonManager.getAddonByID(finding.key);
        await addon?.uninstall();
        return;
      }
      case "pref-changed": {
        const name = finding.key;
        if (!watchedNames().includes(name) && !WATCHED_PREFS.some(e => e.endsWith(".") && name.startsWith(e))) {
          throw new GuardError("not-watched");
        }
        if (Services.prefs.prefIsLocked(name)) {
          throw new GuardError("pref-locked"); // set by policy or autoconfig: not changeable here
        }
        const before = finding.before;
        if (before === null) {
          Services.prefs.clearUserPref(name);
        } else if (typeof before === "boolean") {
          Services.prefs.setBoolPref(name, before);
        } else if (typeof before === "number") {
          Services.prefs.setIntPref(name, before);
        } else {
          Services.prefs.setStringPref(name, String(before));
        }
        return;
      }
      case "root-added": {
        const certdb = Cc["@mozilla.org/security/x509certdb;1"].getService(Ci.nsIX509CertDB);
        const cert = (await certdb.getCerts()).find(c => c.sha256Fingerprint === finding.key);
        if (cert) {
          certdb.deleteCertificate(cert);
        }
        return;
      }
      case "module-added": {
        const db = Cc["@mozilla.org/security/pkcs11moduledb;1"].getService(Ci.nsIPKCS11ModuleDB);
        await db.deleteModule(finding.key);
        return;
      }
      default:
        throw new GuardError("not-undoable");
    }
  }

  /** Show the file behind a finding (user.js, a native-messaging manifest) in the file manager. */
  reveal(id) {
    const finding = this.#state?.pending.find(f => f.id === id);
    let path = null;
    if (finding?.kind === "host-added" || finding?.kind === "host-changed") {
      path = finding.key;
    } else if (finding?.kind === "userjs-added" || finding?.kind === "userjs-changed") {
      path = PathUtils.join(this.#profileDir, "user.js");
    }
    if (!path) {
      throw new GuardError("not-found");
    }
    const file = Cc["@mozilla.org/file/local;1"].createInstance(Ci.nsIFile);
    file.initWithPath(path);
    file.reveal();
  }

  // -- telling the user -----------------------------------------------------------

  /**
   * When the Shell starts with the browser: check once the windows are back (so the bar has
   * somewhere to go), then show the bar if anything waits for review. Never throws.
   */
  atStartup(textFor, button) {
    this.configureBar(textFor, button);
    lazy.SessionStore.promiseAllWindowsRestored.then(() => this.check())
      .then(() => this.showBar())
      .catch(e => console.error("Nulavio Guard", e));
  }

  /** The bar's words, in the user's language (from the Shell, which owns the strings). */
  configureBar(textFor, button) {
    this.#bar = { textFor, button };
  }

  /** A bar in every window while findings wait; "Review" opens the Shell's review page. */
  showBar() {
    const pending = this.#state?.pending.length ?? 0;
    const url = WebExtensionPolicy.getByID("shell@nulavio.net")?.getURL("guard/review.html");
    if (!pending || !url || !this.#bar) {
      return;
    }
    const mark = win => {
      const box = win.gNotificationBox;
      const waiting = this.#state?.pending.length ?? 0;
      if (!box || !waiting || !this.#bar) {
        return;
      }
      // One change is named in the bar; more than one are counted, and the review names each. The words are
      // worked out as each window is marked: a window opened later says what waits then, not what waited before.
      const text = String(this.#bar.textFor(waiting, waiting === 1 ? this.findings()[0] : null));
      const existing = box.getNotificationWithValue("nulavio-guard");
      if (existing?.messageText?.textContent === text) {
        return;
      }
      existing?.close();
      const button = {
        label: String(this.#bar.button),
        callback: () => {
          win.openTrustedLinkIn(url, "tab");
          return false;
        },
      };
      box.appendNotification("nulavio-guard", { label: text, priority: box.PRIORITY_WARNING_MEDIUM }, [button]);
    };
    for (const win of Services.wm.getEnumerator("navigator:browser")) {
      mark(win);
    }
    if (!this.#barObserver) {
      this.#barObserver = subject => mark(subject);
      Services.obs.addObserver(this.#barObserver, "browser-delayed-startup-finished");
    }
  }

  hideBar() {
    for (const win of Services.wm.getEnumerator("navigator:browser")) {
      win.gNotificationBox?.getNotificationWithValue("nulavio-guard")?.close();
    }
    if (this.#barObserver) {
      Services.obs.removeObserver(this.#barObserver, "browser-delayed-startup-finished");
      this.#barObserver = null;
    }
  }
}

export const NulavioGuard = new Guard();
export const compareSnapshots = Guard.compare;
