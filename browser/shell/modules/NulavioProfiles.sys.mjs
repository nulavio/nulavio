/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at http://mozilla.org/MPL/2.0/. */

/* Nulavio Profiles (docs/adr/0003-nulavio-profiles-and-routing.md).

   A thin layer over the engine's own profile management
   (SelectableProfileService). Each profile is a separate engine instance with
   its own directory: cookies, storage, history, extensions, saved passwords
   and search settings never mix. Nulavio adds templates, an identity colour
   and the toolbar selector; creating, switching and deleting are the
   engine's operations, including its profile lock (a running profile cannot
   be deleted). Switching starts or activates the other profile through the
   engine's local remote service or an argument list; never a shell. */

const lazy = {};
ChromeUtils.defineESModuleGetters(lazy, {
  AsyncShutdown: "resource://gre/modules/AsyncShutdown.sys.mjs",
  NulavioAgentNetwork: "resource://builtin-addons/nulavio-shell/modules/NulavioAgentNetwork.sys.mjs",
  callTool: "resource://builtin-addons/nulavio-shell/modules/NulavioTools.sys.mjs",
  clearTimeout: "resource://gre/modules/Timer.sys.mjs",
  engineOnProfile: "resource://builtin-addons/nulavio-shell/modules/NulavioEngineLock.sys.mjs",
  holdForStart: "resource://builtin-addons/nulavio-shell/modules/NulavioVault.sys.mjs",
  profileLockState: "resource://builtin-addons/nulavio-shell/modules/NulavioVaultState.sys.mjs",
  PENDING_FILE: "resource://builtin-addons/nulavio-shell/modules/NulavioSearch.sys.mjs",
  validatePending: "resource://builtin-addons/nulavio-shell/modules/NulavioSearch.sys.mjs",
  isLink: "resource://builtin-addons/nulavio-shell/modules/NulavioSearch.sys.mjs",
  setTimeout: "resource://gre/modules/Timer.sys.mjs",
  vaultHelper: "resource://builtin-addons/nulavio-shell/modules/NulavioVault.sys.mjs",
  NulavioVault: "resource://builtin-addons/nulavio-shell/modules/NulavioVault.sys.mjs",
  SelectableProfileService: "resource:///modules/profiles/SelectableProfileService.sys.mjs",
  ENABLED_PREF: "resource://builtin-addons/nulavio-shell/modules/NulavioRouter.sys.mjs",
  ROUTED_FLAG: "resource://builtin-addons/nulavio-shell/modules/NulavioRouter.sys.mjs",
  ROUTE_BY_FLAG: "resource://builtin-addons/nulavio-shell/modules/NulavioRouter.sys.mjs",
  RULES_PREF: "resource://builtin-addons/nulavio-shell/modules/NulavioRouter.sys.mjs",
  namesProfile: "resource://builtin-addons/nulavio-shell/modules/NulavioRouter.sys.mjs",
  normalizeHost: "resource://builtin-addons/nulavio-shell/modules/NulavioRouter.sys.mjs",
  parseRules: "resource://builtin-addons/nulavio-shell/modules/NulavioRouter.sys.mjs",
});

/** Identity colour per profile id, shared by every profile of the group (JSON). */
export const PREF_COLORS = "nulavio.profiles.colors";
/* The engine turns its own start-up profile chooser on when a profile group is made. Profiles are switched
   and unlocked from the band's menu, so Nulavio turns the chooser off once per group; this shared pref
   records it, and a later choice of the person (the engine's own checkbox) stays. Since #43 the chooser
   unlocks a protected profile before it starts it (browser/shell/chooser/), and it is what a plain start
   shows when every profile has a password: then it is kept on (#chooserWhenAllProtected). */
export const PREF_START_CHOOSER = "nulavio.profiles.startChooserAdopted";
/* The profile a plain start opens. The engine makes it the profile used last: it rewrites the group's entry in
   profiles.ini as a profile starts and whenever one of its windows is activated. A protected profile is locked
   again when its last window closes, and its folder is then empty: started there, the engine makes a new, empty
   profile outside the group instead (seen on 160.0: the first run again, and no way back to the person's
   profiles from that window). So a protected profile is never left as the start-up profile: the engine's own
   function is given the unprotected profile used last, which this shared pref names (its id in the group). */
export const PREF_START_PROFILE = "nulavio.profiles.startProfile";
// On SelectableProfileService.launchInstance once Nulavio's lock check stands in front of it: the engine's own method.
const GUARDED = Symbol.for("nulavio.profiles.launchGuard");
// The bar that says why a launch from the engine's menus started nothing (#1464), in the words the profile panel and
// Settings show for that refusal.
const REFUSED_BAR = "nulavio-launch-refused";
// How long a refusal's bar waits for the one before it to be in place, so that it replaces that one (#1464).
const REFUSAL_WAIT_MS = 5000;
// The Vault helper's refusals of what is at `P.plaintext-migrating` for what it is (the launcher's vault.cli
// STAGING_CODES): each has words of its own (err_*, the chooser's notices) that say what to do, which no wait helps.
// Passed on as they are by #settled (#1186); any other code of the helper's there is "migrating". With them, a folder
// there with a file system mounted inside it, the helper's "storage-failed" that NulavioVault's helper says as
// "staging-mounted-inside" (#991, #1493): "migrating" asked the person to wait for something no wait fixes.
const STAGING_REFUSALS = new Set(["staging-refused", "staging-unproven", "profile-folder-refused", "staging-mounted-inside"]);
// The engine's flag that brings a running profile's window forward (SelectableProfileService's COMMAND_LINE_ACTIVATE):
// what its launchInstance sends a running instance when there are no addresses, and starts the engine with otherwise.
// The Shell sends it itself for a profile's window (#1334), so an engine update checks that launchInstance still does
// only this (docs/architecture/update-policy.md, Process).
const ACTIVATE_FLAG = "profiles-activate";
// A start of a profile is in flight from the moment its engine is started until a command line reaches that
// directory's engine, or for this long at most (#1093): another launch of the same profile meanwhile does not start a
// second engine, it sends its own command line again every START_POLL_MS until the first one answers.
const START_WAIT_MS = 15000;
const START_POLL_MS = 250;
// The remote service's send is synchronous (on Linux a D-Bus call this window waits on): an engine that has taken its
// bus name but does not answer holds this window until D-Bus gives up (#1093 review). A send that failed after taking
// longer than START_POLL_MS met such an engine (when nothing owns the name, the send fails at once): nothing is sent to
// that directory again while a start there is in flight until STALL_FACTOR times as long has passed, so that the sends
// a launch repeats while it waits for a start keep this window blocked a fifth of the time at most. Not counted there:
// the send that finds such an engine (each launch's first one, as before #1093), and the sends made when no start is
// in flight (a launch's caller reading the profile again after a wait that ended at the deadline), which go out
// whatever the mark says: for an engine that never answers, three tabs moved there at once make three such sends, the
// first two back to back. A send that fails at once or reaches the engine finds nothing there that does not answer, and
// ends the mark.
const STALL_FACTOR = 4;
// The band's profile summary is rebuilt at least this often, even without a change notice.
const BAND_CACHE_MS = 30000;
const PREF_COLOR_MIGRATION = "nulavio.profiles.colors.farol";
const LEGACY_COLORS = ["mint", "sky", "violet", "rose", "sand", "slate"];

/** Colour keys; the values are design tokens (--nv-color-identity-<key>). */
export const COLORS = Object.freeze(["lima", "sky", "violet", "coral", "sand", "slate"]);

/** Icons the engine ships (SelectableProfile STANDARD_AVATARS) offered by Nulavio. */
export const AVATARS = Object.freeze([
  "heart", "briefcase", "diamond", "book", "leaf", "star", "folder", "lightbulb",
  "palette", "plane", "shopping", "message", "history", "sparkle-single",
]);

/** File the launcher writes into a temporary profile (launcher/nulavio_launcher/temporary.py). */
export const TEMPORARY_MARKER = "nulavio-temporary.json";

/* Templates are starting points (name, icon, colour), never mandatory
   profiles. A temporary profile is not a template: it is opened with
   openTemporary() and deleted by the Nulavio tools when it closes.

   "Sensitive sites" also writes settings into the new profile's user.js
   (docs/security/phase5-spikes.md): its cookies, site data, history and cache
   are deleted every time it closes, and web pages cannot install extensions in
   it. Being its own profile, it has its own extensions: those of the user's
   other profiles never see its pages. */
export const TEMPLATES = Object.freeze([
  Object.freeze({ id: "personal", avatar: "heart", color: "lima" }),
  Object.freeze({ id: "work", avatar: "briefcase", color: "sky" }),
  Object.freeze({ id: "banking", avatar: "diamond", color: "sand" }),
  Object.freeze({ id: "research", avatar: "book", color: "violet" }),
  Object.freeze({ id: "sensitive", avatar: "history", color: "slate" }),
]);

const KIND_PREF = "nulavio.profile.kind";
/** What the "Sensitive sites" template writes into the profile (engine prefs only). */
export const SENSITIVE_PREFS = Object.freeze({
  [KIND_PREF]: "sensitive",
  "privacy.sanitize.sanitizeOnShutdown": true,
  "privacy.clearOnShutdown_v2.cookiesAndStorage": true,
  "privacy.clearOnShutdown_v2.cache": true,
  "privacy.clearOnShutdown_v2.browsingHistoryAndDownloads": true,
  "privacy.clearOnShutdown_v2.formdata": true,
  "browser.formfill.enable": false,
  "xpinstall.enabled": false, // no installs started by web pages (addons.mozilla.org included)
});

function userJs(prefs, title) {
  const lines = Object.entries(prefs).map(([k, v]) => `user_pref(${JSON.stringify(k)}, ${JSON.stringify(v)});`);
  return `// ${title}\n// Written by Nulavio when this profile was created. Deleting this file turns these settings off.\n${lines.join("\n")}\n`;
}

/** #151: a new profile's search choice, written into its folder: owner-only, atomically, never through a link. */
async function writeSearchChoice(folder, choice) {
  const path = PathUtils.join(folder, lazy.PENDING_FILE);
  if (lazy.isLink(path)) {
    fail("unsafe-file");
  }
  // A temporary file of a random name, created new (never an existing file or link), owner-only before it is
  // renamed into place; and the result checked before its mode is set again.
  const tmp = `${path}.${Services.uuid.generateUUID().toString().slice(1, 9)}.tmp`;
  await IOUtils.writeJSON(tmp, choice, { mode: "create" });
  await IOUtils.setPermissions(tmp, 0o600);
  await IOUtils.move(tmp, path);
  if (lazy.isLink(path)) {
    fail("unsafe-file");
  }
  await IOUtils.setPermissions(path, 0o600);
}

export class ProfilesError extends Error {
  constructor(code, message = code) {
    super(message);
    this.name = "ProfilesError";
    this.code = code;
  }
}

function fail(code, message) {
  throw new ProfilesError(code, message);
}

/**
 * An engine the AI Bridge started (its environment names the agent) starts no other profile's engine: the new one
 * would inherit that environment and count as an agent's for its whole run. The person opens other profiles from
 * one of their own windows.
 */
function refuseInAgentEngine() {
  if (lazy.NulavioAgentNetwork.driven()) {
    fail("agent-window");
  }
}

/**
 * The new profile's carried search choice, checked by NulavioSearch. Its refusal of the choice's shape is the
 * chooser's code, whose message speaks of the chooser's list, so it becomes this module's own (#495).
 */
function checkSearchChoice(search) {
  try {
    return lazy.validatePending(search);
  } catch (error) {
    if (error?.code === "invalid-search-choice") {
      fail("invalid-profile-search");
    }
    throw error;
  }
}

export function normalizeProfileName(raw) {
  const name = String(raw ?? "").trim().replace(/\s+/g, " ");
  if (!name || name.length > 60 || /[\u0000-\u001f\u007f/\\]/.test(name)) {
    fail("invalid-name");
  }
  return name;
}

// A new install's profiles come with the engine's own names ("default-release", "default"), and
// the engine names the first profile it puts in a group "Original profile". Neither is a name the
// person chose. The profile they started with keeps its name, or is "Personal" (the first template).
const ENGINE_PROFILE_NAME = /^default(-[a-z]+)?$/;

/** The name the profile the person started with shows, before and after the group exists. */
export function startingProfileName(toolkitName) {
  if (toolkitName && !ENGINE_PROFILE_NAME.test(toolkitName)) {
    try {
      return normalizeProfileName(toolkitName);
    } catch {
      // Not a usable name: fall through to the template's.
    }
  }
  return WebExtensionPolicy.getByID("shell@nulavio.net")?.extension?.localizeMessage("templatePersonal") || "Personal";
}

/** The Shell's own message `key` (its _locales), or "" when it has none or the Shell is not there. */
function shellMessage(key) {
  return WebExtensionPolicy.getByID("shell@nulavio.net")?.extension?.localizeMessage(key) || "";
}

function checkColor(color) {
  if (!COLORS.includes(color)) {
    fail("invalid-color");
  }
  return color;
}

function checkAvatar(avatar) {
  if (!AVATARS.includes(avatar)) {
    fail("invalid-avatar");
  }
  return avatar;
}

class NulavioProfilesClass {
  #listeners = new Set();
  #observing = false;
  #temporary = null;
  #migratingColors = null;
  // The band's view of the current profile (name, colour, avatar), rebuilt only
  // when the group store or the colours change, or after BAND_CACHE_MS at most.
  #band = null;
  #bandAt = 0;
  #storeSetup = null;
  #startKept = false;
  // Profile directory -> the start in flight there (#1093): { over: a promise that settles when it ends, end, timer,
  // answered: true when it ended because its engine answered }.
  #starts = new Map();
  // Profile directory -> the time before which nothing is sent there while a start is in flight (STALL_FACTOR); gone once
  // something shows that no engine there holds the name without answering.
  #stalled = new Map();
  // The menus' refusal bars, one at a time in the order they came (#1464): what the next one waits for.
  #refusals = Promise.resolve();

  get #service() {
    return lazy.SelectableProfileService;
  }

  /**
   * Profiles need the engine's profile service, which works for profiles
   * registered in profiles.ini (the normal way to start Nulavio). A profile
   * started with --profile <dir> (Track A launcher, test harness) is not
   * registered, so switching is not offered there.
   */
  availability() {
    const service = this.#service;
    if (!Services.prefs.getBoolPref("browser.profiles.enabled", false)) {
      return { available: false, reason: "disabled" };
    }
    if (!service.isEnabled) {
      return { available: false, reason: "unregistered" };
    }
    return { available: true, reason: null };
  }

  #requireAvailable() {
    const { available, reason } = this.availability();
    if (!available) {
      fail(reason);
    }
  }

  // Gecko shares one init promise between normal reads and first-store setup.
  // A normal init in the middle of setup sees an empty database and resets it.
  // Finish earlier reads first, then hold new readers until setup completes.
  // Shared by all Shell writers, including routing preferences.
  ensureStore() {
    this.#requireAvailable();
    if (!this.#storeSetup) {
      const setup = (async () => {
        await this.#service.init();
        const joining = !this.#service.currentProfile;
        const name = startingProfileName(this.#service.groupToolkitProfile?.name);
        await this.#service.maybeSetupDataStore();
        // The engine named this profile "Original profile" as it joined the group: keep the name the
        // band showed until now (review 2026-11-09 V3).
        const current = this.#service.currentProfile;
        if (joining && current && current.name !== name) {
          await current.setNameAsync(name);
        }
        await this.#adoptStartChooser();
        await this.#keepStartProfile();
        // Setting up the store can give this profile its id and group name: the band's cached
        // summary (and the new tab's rules here) must not wait 30 s to see them.
        this.#band = null;
      })().finally(() => {
        if (this.#storeSetup === setup) {
          this.#storeSetup = null;
        }
      });
      this.#storeSetup = setup;
    }
    return this.#storeSetup;
  }

  /** Once per profile group: the engine's start-up chooser off (PREF_START_CHOOSER). */
  async #adoptStartChooser() {
    const service = this.#service;
    if (Services.prefs.getBoolPref(PREF_START_CHOOSER, false) || !service.currentProfile) {
      return;
    }
    try {
      // (Not for a group whose every profile is protected: there the chooser is the way in, and stays as it is.)
      if (!(await this.#everyProfileProtected())) {
        await service.setShowProfileSelectorWindow(false);
      }
      Services.prefs.setBoolPref(PREF_START_CHOOSER, true);
      await service.trackPref(PREF_START_CHOOSER);
    } catch (e) {
      console.error("Nulavio Profiles: start-up chooser", e);
    }
  }

  /** "plain", "locked" or "unlocked"; "unknown" when it could not be read, which is never taken for unprotected. */
  async #protection(profile) {
    return lazy.profileLockState(profile.path).catch(() => "unknown");
  }

  /** Once per instance: a protected profile is never left as the start-up profile (PREF_START_PROFILE). */
  async #keepStartProfile() {
    const service = this.#service;
    if (this.#startKept || !service.currentProfile) {
      return;
    }
    this.#startKept = true;
    const plain = async profile => (await this.#protection(profile)) === "plain";
    /** The profile to start in instead of a protected one: the unprotected one used last, else the oldest.
        Read from the group as it is now, so a profile deleted since is never chosen. */
    const instead = async wanted => {
      const here = service.currentProfile;
      const others = [];
      for (const each of await service.getAllProfiles()) {
        // Never the one asked for. And when another profile than this instance's was asked for, never this
        // instance's own either: the engine asks for another one only as it deletes or resets this one.
        if (each.id === wanted.id || (here && wanted.id !== here.id && each.id === here.id)) {
          continue;
        }
        if (await plain(each)) {
          others.push(each);
        }
      }
      const last = Services.prefs.getIntPref(PREF_START_PROFILE, 0);
      return others.find(each => each.id === last) ?? others.sort((a, b) => a.id - b.id)[0] ?? null;
    };
    const engine = service.setDefaultProfileForGroup.bind(service);
    /** The engine calls this by name as it starts, on every window activation and when a profile is deleted
        or reset. Answers the profile that was made the start-up one, or null when there was none to make. */
    service.setDefaultProfileForGroup = async (wanted = service.currentProfile) => {
      if (!wanted) {
        return null;
      }
      if (await plain(wanted)) {
        await engine(wanted);
        if (Services.prefs.getIntPref(PREF_START_PROFILE, 0) !== wanted.id) {
          Services.prefs.setIntPref(PREF_START_PROFILE, wanted.id);
          await service.trackPref(PREF_START_PROFILE);
        }
        return wanted;
      }
      const start = await instead(wanted);
      if (start) {
        await engine(start);
        return start;
      }
      // No stand-in. When that is because no profile at all opens without a password, the start-up chooser is
      // what a plain start shows (it asks for the password first), and the entry is the profile asked for: one
      // that exists, never the folder of a profile deleted since. Otherwise the entry stays as it is.
      if (await this.#chooserWhenAllProtected()) {
        await engine(wanted);
        return wanted;
      }
      return null;
    };
    // The engine's own pages delete the profile of their window through this.
    const remove = service.deleteCurrentProfile.bind(service);
    service.deleteCurrentProfile = async (...args) => {
      await this.#keepOneUnprotected(service.currentProfile);
      return remove(...args);
    };
    // The chooser is not switched off while every profile is protected, whoever asks in this instance (the
    // chooser's own checkbox says so, and this holds when it could not: its words missing, a state not read there).
    const show = service.setShowProfileSelectorWindow.bind(service);
    service.setShowProfileSelectorWindow = async wanted => show(Boolean(wanted) || (await this.#everyProfileProtected().catch(() => false)));
    await this.#chooserWhenAllProtected();
    try {
      const start = await service.setDefaultProfileForGroup(); // the engine already ran its own, before any window
      if (!(await plain(service.currentProfile))) {
        // Seen on 160.0: the engine's write inside the call above does not reach profiles.ini while the write it
        // made as this profile started is still under way (a write waits up to five seconds for an instance that
        // is starting), and that one can land last. So the entry is written again now, once more when that wait
        // is over, and when this instance closes. Each time the start-up profile is worked out again from the
        // group as it is then: the one chosen before may have been deleted, or another may have been used since.
        const profiles = Cc["@mozilla.org/toolkit/profile-service;1"].getService(Ci.nsIToolkitProfileService);
        const again = async () => {
          try {
            if (await service.setDefaultProfileForGroup()) {
              await profiles.asyncFlushCurrentProfile();
            }
          } catch (e) {
            console.error("Nulavio Profiles: start-up profile", e);
          }
        };
        if (start) {
          await profiles.asyncFlushCurrentProfile(); // at once: every moment before it is one a kill leaves the entry wrong
        }
        lazy.setTimeout(again, 6000);
        lazy.AsyncShutdown.quitApplicationGranted.addBlocker("Nulavio: the start-up profile is not a protected one", again);
      }
    } catch (e) {
      console.error("Nulavio Profiles: start-up profile", e);
    }
  }

  /** Whether, with `target` gone, no profile would open without a password: `target` is not known to have one,
      no other profile is known to be without one, and at least one other is known to have one. (The rule of
      #everyProfileProtected, for the group as it would be; a profile whose state could not be read is neither.) */
  async #lastUnprotected(target) {
    if (!target || ["locked", "unlocked"].includes(await this.#protection(target))) {
      return false;
    }
    const others = (await this.#service.getAllProfiles()).filter(each => each.id !== target.id);
    const states = await Promise.all(others.map(each => this.#protection(each)));
    return !states.includes("plain") && states.some(state => state === "locked" || state === "unlocked");
  }

  /** The profile of this very window is not deleted while no other profile is known to open without a password:
      the engine would start one of the others in its place, straight on a locked folder. Stricter than
      #lastUnprotected, on purpose: here a profile whose state could not be read is not taken for one that
      opens, so others that are all unread refuse it too. It can go from a window of a protected profile
      instead (remove(), which keeps the start-up chooser on). */
  async #keepOneUnprotected(target) {
    if (!target || ["locked", "unlocked"].includes(await this.#protection(target))) {
      return;
    }
    const others = (await this.#service.getAllProfiles()).filter(each => each.id !== target.id);
    const states = await Promise.all(others.map(each => this.#protection(each)));
    if (others.length && !states.includes("plain")) {
      fail("last-unprotected");
    }
  }

  /**
   * Whether no profile opens without a password: none is known to be without one, and at least one is known
   * to have one. A profile whose state could not be read is not taken for either: alone it decides nothing,
   * and beside a protected one it does not count as the profile a plain start could open. The chooser's own
   * `mustChoose` (browser/shell/chooser/) goes by the same rule.
   */
  async #everyProfileProtected() {
    const states = await Promise.all((await this.#service.getAllProfiles()).map(each => this.#protection(each)));
    return !states.includes("plain") && states.some(state => state === "locked" || state === "unlocked");
  }

  /**
   * With no profile left that opens without a password, a plain start has nothing to start in: started on a
   * locked profile's folder, the engine made a new, empty profile outside the group (#68). The start-up
   * chooser asks for the password before it starts a profile (#43), so then it is kept on, whatever was
   * chosen before. Answers whether every profile is protected (false too when that could not be worked out).
   */
  async #chooserWhenAllProtected() {
    const service = this.#service;
    try {
      if (!(await this.#everyProfileProtected())) {
        return false;
      }
      if (!service.groupToolkitProfile?.showProfileSelector) {
        await service.setShowProfileSelectorWindow(true);
      }
      return true;
    } catch (e) {
      console.error("Nulavio Profiles: start-up chooser", e);
      return false;
    }
  }

  /**
   * Switch the start-up chooser on and see it written. The engine's own call sets the value in memory and
   * only logs a write to profiles.ini that failed, so the value read back says nothing: the file is written
   * once more here, as the engine does it, and a failure is this call's failure.
   */
  async #chooserOnAndWritten() {
    await this.#service.setShowProfileSelectorWindow(true);
    if (!this.#service.groupToolkitProfile?.showProfileSelector) {
      fail("chooser-not-set");
    }
    const profiles = Cc["@mozilla.org/toolkit/profile-service;1"].getService(Ci.nsIToolkitProfileService);
    try {
      await profiles.asyncFlushCurrentProfile();
    } catch {
      try {
        await profiles.asyncFlush(); // the engine's own second try (another instance changed the file)
      } catch (e) {
        fail("chooser-not-set", String(e?.message ?? e));
      }
    }
  }

  // -- colours (shared across the group) ---------------------------------

  colors() {
    try {
      const map = JSON.parse(Services.prefs.getStringPref(PREF_COLORS, "{}"));
      return map && typeof map === "object" && !Array.isArray(map) ? map : {};
    } catch {
      return {};
    }
  }

  #colorMigration() {
    try {
      const value = JSON.parse(Services.prefs.getStringPref(PREF_COLOR_MIGRATION, "{}"));
      if (Number.isInteger(value?.version) && value.version > 2) {
        return { version: value.version, mint: [] }; // future payloads need not use this release's schema
      }
      if (Number.isInteger(value?.version) && Array.isArray(value.mint)) {
        return { version: value.version, mint: value.mint.filter(id => Number.isSafeInteger(id) && id > 0) };
      }
    } catch {
      // A missing/invalid record is retried without changing other profile data.
    }
    return { version: 0, mint: [] };
  }

  /** Upgrade legacy colour keys only. The record is shared, and later choices always win. */
  async #migrateColors(profiles) {
    if (this.#migratingColors) {
      return this.#migratingColors;
    }
    this.#migratingColors = (async () => {
      const previous = this.#colorMigration();
      if (previous.version > 2) {
        return; // a newer release owns its migration record
      }
      let map;
      try {
        map = JSON.parse(Services.prefs.getStringPref(PREF_COLORS, "{}"));
      } catch {
        return; // do not overwrite malformed or future data
      }
      if (!map || typeof map !== "object" || Array.isArray(map)) {
        return;
      }
      const mint = new Set(previous.mint);
      let changed = false;
      for (const profile of profiles) {
        const id = String(profile.id);
        // The first palette also supplied an implicit colour for profiles with no stored choice.
        const fallback = previous.version < 2 ? LEGACY_COLORS[(profile.id - 1) % LEGACY_COLORS.length] : null;
        const old = Object.hasOwn(map, id) ? map[id] : fallback;
        if (old === "mint" || old === "rose") {
          map[id] = old === "mint" ? "lima" : "coral";
          if (old === "mint") {
            mint.add(profile.id);
          }
          changed = true;
        }
      }
      if (previous.version < 2 || mint.size !== previous.mint.length) {
        // Record the notice first. If interrupted here, legacy keys are still upgraded on retry.
        Services.prefs.setStringPref(PREF_COLOR_MIGRATION, JSON.stringify({ version: 2, mint: [...mint] }));
        await this.#service.trackPref(PREF_COLOR_MIGRATION);
      }
      if (changed) {
        Services.prefs.setStringPref(PREF_COLORS, JSON.stringify(map));
        await this.#service.trackPref(PREF_COLORS);
      }
    })();
    try {
      await this.#migratingColors;
    } finally {
      this.#migratingColors = null;
    }
  }

  async #setColor(id, color) {
    await this.#migrateColors(await this.#service.getAllProfiles());
    const map = this.colors();
    if (color === null) {
      delete map[id];
    } else {
      map[id] = checkColor(color);
    }
    Services.prefs.setStringPref(PREF_COLORS, JSON.stringify(map));
    // The engine copies tracked prefs to the group store, so every profile sees them.
    await this.#service.trackPref(PREF_COLORS);
    const migration = this.#colorMigration();
    if (migration.version === 2 && migration.mint.includes(id)) {
      migration.mint = migration.mint.filter(other => other !== id);
      Services.prefs.setStringPref(PREF_COLOR_MIGRATION, JSON.stringify(migration));
      await this.#service.trackPref(PREF_COLOR_MIGRATION);
    }
  }

  #colorFor(profile, map) {
    const stored = map[String(profile.id)];
    return COLORS.includes(stored) ? stored : COLORS[(profile.id - 1 + COLORS.length) % COLORS.length];
  }

  // -- temporary profiles -------------------------------------------------

  /**
   * Whether this instance runs a temporary profile, and where it is kept.
   * Read from the launcher's marker in the profile folder; the browser never
   * deletes anything itself (the Nulavio tools do, after it exits).
   */
  async temporaryState() {
    if (!this.#temporary) {
      const marker = PathUtils.join(Services.dirsvc.get("ProfD", Ci.nsIFile).path, TEMPORARY_MARKER);
      const data = await IOUtils.readJSON(marker).catch(() => null);
      this.#temporary =
        data && typeof data === "object" && !Array.isArray(data)
          ? { temporary: true, inMemory: data.in_memory === true, swapOnDisk: data.swap_on_disk !== false }
          : { temporary: false, inMemory: false, swapOnDisk: false };
    }
    return this.#temporary;
  }

  /**
   * Open a new temporary profile in its own instance. The Nulavio tools create
   * it (in memory where the system allows) and start a watcher that deletes it
   * when that instance exits; the engine is started with an argument list.
   */
  async openTemporary() {
    refuseInAgentEngine();
    const answer = await lazy.callTool(["temporary", "api"], { op: "create" });
    if (typeof answer?.path !== "string" || !answer.path.startsWith("/") || answer.path.includes("\0")) {
      fail("helper-failed");
    }
    try {
      const process = Cc["@mozilla.org/process/util;1"].createInstance(Ci.nsIProcess);
      process.init(Services.dirsvc.get("XREExeF", Ci.nsIFile));
      const args = ["--profile", answer.path];
      process.runw(false, args, args.length);
    } catch (e) {
      // The profile and its watcher already exist: "nothing was changed" would not be true. The watcher deletes a
      // profile whose engine never starts after two minutes, and the message says so (#546).
      console.error(e);
      fail("temporary-not-opened");
    }
    return { inMemory: answer.inMemory === true, swapOnDisk: answer.swapOnDisk !== false };
  }

  /** In a temporary instance, a bar in every window says that its data is deleted on close. */
  async markTemporary(text) {
    if (!(await this.temporaryState()).temporary) {
      return;
    }
    const mark = win => {
      const box = win.gNotificationBox;
      if (!box || box.getNotificationWithValue("nulavio-temporary")) {
        return;
      }
      box.appendNotification("nulavio-temporary", { label: String(text), priority: box.PRIORITY_INFO_MEDIUM }, []);
    };
    for (const win of Services.wm.getEnumerator("navigator:browser")) {
      mark(win);
    }
    Services.obs.addObserver(subject => mark(subject), "browser-delayed-startup-finished");
  }

  /** What the UI may offer: templates, colours and icons. */
  options() {
    return { templates: TEMPLATES, colors: COLORS, avatars: AVATARS };
  }

  // -- reading ------------------------------------------------------------

  /** "sensitive" when the profile's own user.js still says so; null otherwise or when it cannot be read (locked). */
  async #kind(path) {
    try {
      const text = await IOUtils.readUTF8(PathUtils.join(path, "user.js"));
      return text.includes(`user_pref("${KIND_PREF}", "sensitive");`) ? "sensitive" : null;
    } catch {
      return null;
    }
  }

  /** Whether an instance has this profile open now (UX4 profile menu), from the engine's lock as the launcher reads
      it (profile.py) and the chooser does: NulavioEngineLock. A lock left by a crash, an engine that exited and was
      not reaped yet, and a later process that got the crashed engine's PID are none (#1052). */
  async #running(path) {
    return lazy.engineOnProfile(path);
  }

  async #describe(profile, map, currentId) {
    // A protection that could not be read is said as such (#142), never "no password"; everything that
    // needs to know whether the profile is encrypted still reads it as not known to be.
    const lock = await lazy.profileLockState(profile.path).catch(() => "unknown");
    const color = this.#colorFor(profile, map);
    const isCurrent = profile.id === currentId;
    return {
      running: isCurrent || (lock !== "locked" && (await this.#running(profile.path))),
      kind: lock === "locked" ? null : await this.#kind(profile.path),
      id: profile.id,
      name: profile.name,
      avatar: profile.avatar,
      color,
      colorMigration: color === "lima" && this.#colorMigration().mint.includes(profile.id) ? "mint-to-lima" : null,
      isCurrent,
      encrypted: lock === "locked" || lock === "unlocked",
      locked: lock === "locked",
      protectionUnknown: lock === "unknown",
      path: profile.path,
    };
  }

  /**
   * Profiles of this group, current first. Reading never creates the group
   * store: before the first extra profile exists, only the current one is listed.
   */
  async list() {
    const temporary = await this.temporaryState();
    if (temporary.temporary) {
      // Not part of the profile group: no switching from here, and nothing to rename.
      const self = { id: null, name: "", avatar: null, color: "slate", isCurrent: true, temporary: true };
      return { available: false, reason: "temporary", temporary, profiles: [self] };
    }
    const availability = this.availability();
    if (!availability.available) {
      return { ...availability, profiles: [] };
    }
    const service = this.#service;
    if (this.#storeSetup) {
      await this.#storeSetup;
    } else if (!service.initialized) {
      // Idempotent; the Shell can start before the engine has opened the group store.
      await service.init().catch(e => console.error("Nulavio Profiles: profile service", e));
    }
    const current = service.currentProfile;
    if (!current) {
      const name = startingProfileName(service.groupToolkitProfile?.name);
      return { ...availability, profiles: [{ id: null, name, avatar: "default-favicon", color: COLORS[0], isCurrent: true }] };
    }
    const all = await service.getAllProfiles();
    await this.#migrateColors(all);
    const map = this.colors();
    const profiles = await Promise.all(all.map(p => this.#describe(p, map, current.id)));
    profiles.sort((a, b) => Number(b.isCurrent) - Number(a.isCurrent));
    return { ...availability, profiles };
  }

  async current() {
    const { profiles } = await this.list();
    return profiles.find(p => p.isCurrent) ?? null;
  }

  /**
   * What the identity band shows for this instance: name, colour and avatar of
   * the current profile. The band asks every 1.5 s in every window; list()
   * reads every profile of the group (database, lock state, user.js) to answer
   * that, so this keeps one summary, rebuilt from the database when the engine
   * reports a change (sps-profiles-updated, from this or another instance), the
   * colours change, or BAND_CACHE_MS have passed. A failed read is not kept.
   */
  /** The new tab's "Você está em" line (UX4): the band's cached summary of this profile, its
      protection in the Vault's words ("plain", "unlocked" or "unknown") and the rules that open
      sites here. Reads no other profile, so a new tab stays cheap. */
  async here() {
    const [band, protection] = await Promise.all([
      this.currentForBand(),
      lazy.profileLockState(Services.dirsvc.get("ProfD", Ci.nsIFile).path).catch(() => "unknown"),
    ]);
    if (!band) {
      return null;
    }
    let routes = [];
    if (band.id !== null && Services.prefs.getBoolPref(lazy.ENABLED_PREF, true)) {
      // By id and directory, as routing decides: a rule made for a deleted profile whose id this one got is not one of
      // this profile's (#1128). The directory is the service's record, the one a rule stores and openIn checks.
      const path = this.#service.currentProfile?.path ?? null;
      routes = lazy
        .parseRules(Services.prefs.getStringPref(lazy.RULES_PREF, "[]"))
        .filter(rule => rule.action === "open-in" && lazy.namesProfile(rule, band.id, path))
        .map(rule => {
          try {
            return lazy.normalizeHost(rule.value).display;
          } catch {
            return rule.value;
          }
        });
    }
    return {
      name: band.name,
      color: band.color,
      avatar: band.avatar,
      temporary: Boolean(band.temporary),
      protection: band.temporary ? "plain" : protection,
      routeCount: routes.length,
      routes: routes.slice(0, 5),
    };
  }

  currentForBand() {
    this.#observe();
    if (this.#band && Date.now() - this.#bandAt < BAND_CACHE_MS) {
      return this.#band;
    }
    const pending = this.#readBand();
    this.#band = pending;
    this.#bandAt = Date.now();
    pending.catch(() => {
      if (this.#band === pending) {
        this.#band = null;
      }
    });
    return pending;
  }

  async #readBand() {
    if ((await this.temporaryState()).temporary) {
      return { id: null, name: "", avatar: null, color: "slate", isCurrent: true, temporary: true };
    }
    if (!this.availability().available) {
      return null;
    }
    const service = this.#service;
    if (this.#storeSetup) {
      await this.#storeSetup;
    } else if (!service.initialized) {
      await service.init().catch(e => console.error("Nulavio Profiles: profile service", e));
    }
    const current = service.currentProfile;
    if (!current) {
      const name = startingProfileName(service.groupToolkitProfile?.name);
      return { id: null, name, avatar: "default-favicon", color: COLORS[0], isCurrent: true };
    }
    // A group made before Nulavio adopted the chooser (the alpha): once, on the first window after the update.
    await this.#adoptStartChooser();
    await this.#keepStartProfile();
    // currentProfile is not refreshed when another instance renames the profile; the database is.
    const profile = (await service.getProfile(current.id)) ?? current;
    return { id: profile.id, name: profile.name, avatar: profile.avatar, color: this.#colorFor(profile, this.colors()), isCurrent: true };
  }

  async #profile(id) {
    this.#requireAvailable();
    await this.ensureStore();
    const profile = await this.#service.getProfile(Number(id));
    if (!profile) {
      fail("not-found");
    }
    return profile;
  }

  async #nameTaken(name, exceptId = null) {
    const lower = name.toLocaleLowerCase();
    return (await this.#service.getAllProfiles()).some(p => p.id !== exceptId && p.name.toLocaleLowerCase() === lower);
  }

  // -- changing -----------------------------------------------------------

  /**
   * Create a profile (not launched). `name` is the template's name in the
   * user's language, as shown in the UI.
   */
  async create({ name, avatar, color, templateId = null, search = null } = {}) {
    this.#requireAvailable();
    const template = templateId === null ? null : TEMPLATES.find(t => t.id === templateId);
    if (templateId !== null && !template) {
      fail("unknown-template");
    }
    // #151: the new profile's search, applied at its first start (NulavioSearch's PENDING_FILE); none keeps ADR 0002's.
    const searchChoice = search === null ? null : checkSearchChoice(search);
    name = normalizeProfileName(name);
    avatar = checkAvatar(avatar ?? template?.avatar ?? AVATARS[0]);
    color = checkColor(color ?? template?.color ?? COLORS[0]);
    const service = this.#service;
    const newGroup = !service.currentProfile;
    await this.ensureStore();
    if (newGroup && !Services.prefs.prefHasUserValue(PREF_COLORS) && this.#colorMigration().version === 0) {
      // This group has never used the legacy palette; do not describe a migration that did not happen.
      Services.prefs.setStringPref(PREF_COLOR_MIGRATION, JSON.stringify({ version: 2, mint: [] }));
      await service.trackPref(PREF_COLOR_MIGRATION);
    }
    await this.#migrateColors(await service.getAllProfiles());
    if (await this.#nameTaken(name)) {
      fail("name-taken");
    }
    const profile = await service.createNewProfile(false, null, "nulavio-shell");
    if (template?.id === "sensitive") {
      // Before its first start, so the settings apply from the first page.
      await IOUtils.writeUTF8(PathUtils.join(profile.path, "user.js"), userJs(SENSITIVE_PREFS, "Nulavio: sensitive sites profile"));
    }
    if (searchChoice) {
      await writeSearchChoice(profile.path, searchChoice);
    }
    await profile.setNameAsync(name);
    await profile.setAvatar(avatar);
    await this.#setColor(profile.id, color);
    return profile.id;
  }

  async update(id, { name, avatar, color } = {}) {
    const profile = await this.#profile(id);
    if (name !== undefined) {
      name = normalizeProfileName(name);
      if (await this.#nameTaken(name, profile.id)) {
        fail("name-taken");
      }
      await profile.setNameAsync(name);
    }
    if (avatar !== undefined) {
      await profile.setAvatar(checkAvatar(avatar));
    }
    if (color !== undefined) {
      await this.#setColor(profile.id, color);
    }
  }

  /**
   * Open (or bring to front) a profile's window. A running instance is asked
   * first through the engine's local remote service, so a profile never runs
   * twice; otherwise the binary is started with an argument list (sendOrStart,
   * with the engine's activation flag, as its launchInstance does; #1334).
   *
   * Through the same check as the engine's menus (#launchChecked), whose one reading decides, and whose outcome is
   * the answer (#1062): "launched" only when the profile was started or reached. It read the profile's state itself
   * first and the menus' check read it again, so a profile that locked in between got the unlock page while this
   * answered "launched", and a staged profile whose lock names a live process was refused as "locked" (or with the lock
   * state's own error) where that check refuses it ("migrating"). Fails with "locked" where the menus would open the
   * unlock page (the panel and Settings say it, and the unlock page shows its methods again), "migrating" for a
   * protection it cannot settle (#1033), "staging-refused", "staging-unproven" or "profile-folder-refused" for an entry
   * at the staging path that is refused for what it is, read here or by the helper (#1069, #1186; their words say what
   * to do, as the chooser's do), "not-found" when the profile was deleted, or its id given to another, while it was
   * read; with the lock state's own error when that cannot be read.
   *
   * `path`: the directory of the profile the caller checked (the unlock page bound to it, the Vault's unlock of it), or
   * null. With one, the profile is switched to by id and directory (#1169): a profile that has the id at another
   * directory, a new one that got a deleted profile's id after the caller's check, fails with "not-found" before
   * anything is read of it, started or brought forward. The comparison is made on the record the id names now, in the
   * same turn as that lookup; #launchChecked compares it again after its own last wait, before anything is sent.
   */
  async switchTo(id, path = null) {
    if (path !== null && typeof path !== "string") {
      fail("bad-request");
    }
    const profile = await this.#profile(id);
    if (path !== null && profile.path !== path) {
      fail("not-found");
    }
    if (profile.id === this.#service.currentProfile?.id) {
      return { action: "current" };
    }
    refuseInAgentEngine();
    const done = await this.#launchChecked(profile, [], { panel: true });
    if (done === "launched") {
      return { action: "launched" };
    }
    // Nothing was started or reached. Each code by name, so that what this module throws stays readable here.
    if (done === "locked") {
      fail("locked"); // its files are encrypted until the user unlocks it
    }
    if (done === "not-found") {
      fail("not-found");
    }
    if (done === "staging-refused") {
      fail("staging-refused"); // no protection's files where a protection stages them: said to be moved away (#1069)
    }
    if (done === "staging-unproven") {
      fail("staging-unproven"); // this profile's set-aside files beside a protected copy not shown complete (#1181)
    }
    if (done === "profile-folder-refused") {
      fail("profile-folder-refused"); // the profile's own folder is a file, a link or another user's (#1192)
    }
    if (done === "staging-mounted-inside") {
      fail("staging-mounted-inside"); // a file system mounted inside the staged folder: nothing to move (#991, #1493)
    }
    fail("migrating"); // a protection it cannot settle now (#1033), or a lock that names a live process (#1043)
  }

  /**
   * The engine's own ways of starting another profile of the group (the app menu's and the menu bar's Profiles
   * lists, "Move tab to profile", a new profile, the profile chooser opened from a window) all go through
   * SelectableProfileService.launchInstance, which starts the engine on the profile's folder. From the Shell's
   * start, Nulavio's lock check stands in front of it in this instance: a locked protected profile, or one whose
   * state cannot be read, gets the unlock page in this window and no engine on its folder; any other profile
   * starts as the engine meant, except that the addresses it is sent carry the routed flag (#715): moving a tab to
   * a profile is the person's explicit choice, which ADR 0003's precedence puts before any rule, so the other
   * profile opens them and its rules do not send them back or ask; marked "explicit", its band does not credit them to
   * a rule either. Its window alone gets the engine's activation flag, as the engine's launchInstance sends it, but
   * through sendOrStart, which holds only an engine it started (#1334). A protection left unsettled beside the profile
   * is settled first, as the chooser does, or nothing is started (#settled, #1033). The state is read at each launch,
   * from the profile's files, as switchTo() and routing read it. Of several addresses meant for a locked profile, the
   * unlock page carries the first. In an engine an agent drives, they start nothing (agent-window, as switchTo()).
   * A launch refused for any other reason (the hold's refusals, an interrupted protection, an entry refused at the
   * staging path, a profile gone) starts nothing and says why in a bar of the window (#1464), where it was only logged.
   */
  guardLaunches() {
    const service = this.#service;
    if (service.launchInstance?.[GUARDED]) {
      return;
    }
    const guarded = (profile, urls) => {
      const origin = Services.wm?.getMostRecentWindow?.("navigator:browser") ?? null;
      this.#launchChecked(profile, urls).then(
        done => {
          if (done !== "launched" && done !== "unlock") {
            this.#sayRefused(done, origin); // logged where it was decided
          }
        },
        e => {
          console.error("Nulavio profiles: launch", e);
          this.#sayRefused(e?.code, origin);
        }
      );
    };
    guarded[GUARDED] = service.launchInstance;
    service.launchInstance = guarded;
  }

  /**
   * Why a launch from the engine's menus started nothing (#1464): a bar in the browser window where the launch started
   * (captured before the async check, falling back to the most recent browser window if it closed meanwhile), in the
   * words the profile panel and Settings show for the same refusal: the Shell's `err_<code>` message, or err_unexpected
   * for a code it has no message for (as lib/ui.js errorText). A later refusal replaces it. Bars are shown one at a
   * time, in the order the refusals came: the engine's appendNotification waits before it puts a window's first bar in
   * place, and a refusal meanwhile would not see that bar to replace it (as NulavioRouting.showRefusal, #1167); the next
   * one waits for that for REFUSAL_WAIT_MS at most. With no browser window, or without the Shell's messages, nothing is
   * shown, and the refusal stays logged.
   */
  #sayRefused(code, origin = null) {
    const turn = this.#refusals.then(() => {
      const win = origin && !origin.closed ? origin : Services.wm?.getMostRecentWindow?.("navigator:browser") ?? null;
      const box = win && !win.closed ? win.gNotificationBox : null;
      const key = typeof code === "string" && /^[a-z][a-z-]{0,63}$/.test(code) ? `err_${code.replaceAll("-", "_")}` : null;
      const label = (key && shellMessage(key)) || shellMessage("err_unexpected");
      if (!box || !label) {
        return null;
      }
      box.getNotificationWithValue(REFUSED_BAR)?.close();
      return { appended: box.appendNotification(REFUSED_BAR, { label, priority: box.PRIORITY_WARNING_MEDIUM }, []) };
    });
    this.#refusals = turn
      .then(async shown => {
        if (!shown) {
          return;
        }
        let timer;
        try {
          await Promise.race([shown.appended, new Promise(resolve => (timer = lazy.setTimeout(resolve, REFUSAL_WAIT_MS)))]);
        } finally {
          lazy.clearTimeout(timer);
        }
      })
      .catch(() => {});
    turn.catch(e => console.error("Nulavio profiles: refusal bar", e));
  }

  /** The engine's own launchInstance again (the Shell stopped without the application). */
  unguardLaunches() {
    const service = this.#service;
    if (Object.hasOwn(service, "launchInstance") && service.launchInstance[GUARDED]) {
      delete service.launchInstance;
    }
  }

  /**
   * What is at `P.plaintext-migrating`: null when nothing is, "folder" for a real folder (not a link), "other" for
   * anything else, "unreadable" for an entry that cannot be looked up; the chooser's reading (chooser.mjs, staging). A folder there is the profile's files set aside by a
   * protection that was started and not settled (storage.encrypt_existing): the profile then reads as plain before
   * `P.vault` is written, as unlocked while the copy's volume stays mounted after a killed launcher (#1023), and as
   * unreadable before its key file is. None may be started as it reads (#1033). Read as the launcher reads it, with
   * lstat (storage._staged_folder, #1032; `isSymlink()` reads the entry itself): a link that leads nowhere is an entry
   * there too ("other"), and only NS_ERROR_FILE_NOT_FOUND is nothing there. A look-up that fails otherwise (EIO, a FUSE
   * mount whose daemon is gone) is "unreadable": refused too, as the launcher refuses it (#1068 review), but never said
   * to be moved away (#1069), since it may be the protection's own folder.
   */
  #staging(path) {
    const file = Cc["@mozilla.org/file/local;1"].createInstance(Ci.nsIFile);
    file.initWithPath(PathUtils.join(PathUtils.parent(path), `${PathUtils.filename(path)}.plaintext-migrating`));
    let link;
    try {
      link = file.isSymlink();
    } catch (e) {
      return e?.result === Cr.NS_ERROR_FILE_NOT_FOUND ? null : "unreadable";
    }
    return !link && file.isDirectory() ? "folder" : "other";
  }

  /**
   * Whether the profile may be started as its lock state reads, as the chooser decides it (beforeLaunch, #1028):
   * "start" with nothing staged beside it; "reuse" when an engine has it open already, which may only be reused as
   * it is, never started anew (the helper's undo would run under that engine, and the launcher refuses it then too;
   * #launchChecked settles it again if that engine is gone by the time it is asked, #1043 review). A staged folder
   * is settled first by the Vault helper's `status` (the launcher's recover_interrupted: undone, or finished), and
   * the profile is read again after it. Refused, and logged, when the helper fails or refuses, when the staged files
   * are still there afterwards (a protection is running now), or when anything but a folder is there, which is not
   * handed to the helper: its undo took that entry for the profile's files, and the launcher refuses it now (#1032).
   * A refusal is answered as its reason, from this reading alone (#1132): "staging-refused" for a file or a link it
   * read there (#1069); the helper's own code when it refused the entry for what it is (STAGING_REFUSALS, #1186: a
   * folder of another user's or a mount, one beside a P that holds files, an unproven protected copy, a profile folder
   * that is a file, a link or another user's); "migrating" for anything else (an entry that cannot be looked up, which
   * may be the protection's own folder, a helper that failed otherwise, staged files still there). The engine's menus
   * say it in a bar (#1464), and switchTo() and routing fail with it, in the same words, which say what to do.
   */
  async #settled(profile) {
    let staged;
    try {
      staged = this.#staging(profile.path);
    } catch (e) {
      console.error("Nulavio profiles: interrupted protection", e); // not started: it may be one
      return "migrating";
    }
    if (!staged) {
      return "start";
    }
    if (await this.#running(profile.path)) {
      return "reuse";
    }
    if (staged === "folder") {
      try {
        await lazy.vaultHelper({ op: "status", path: profile.path });
      } catch (e) {
        console.error("Nulavio profiles: interrupted protection", e); // without the tools, or it could not be settled
        return STAGING_REFUSALS.has(e?.code) ? e.code : "migrating"; // refused for what is there, or not settled now
      }
      try {
        staged = this.#staging(profile.path);
      } catch {
        staged = "unreadable";
      }
      if (!staged) {
        return "start"; // settled: read now, as any profile (undone, it is plain; finished, it is locked)
      }
    }
    console.error("Nulavio profiles: interrupted protection", new ProfilesError("migrating"));
    return staged === "other" ? "staging-refused" : "migrating"; // a file or a link there is no protection's (#1069)
  }

  /**
   * #settled for the Shell's other way of starting a profile, routing (NulavioRouting: "Open link in profile", the
   * ask and blocked pages, rules, the unlock page's held-back link; #1040), so that every launch reads an
   * interrupted protection the same way: "start", "reuse", or the reason it was refused (logged): "migrating", or one
   * of STAGING_REFUSALS, which routing fails with as switchTo() does (#1186).
   */
  settledForLaunch(profile) {
    return this.#settled(profile);
  }

  /**
   * Hand `args` to the engine on the profile at `path`, as every launch of the Shell does (#1093): through the remote
   * service; when nothing answers there and `start` is true, by starting an engine on that directory with an argument
   * list ("--profile <path>", no shell). Answers "delivered" or "started". Two launches of one profile at once (two
   * command lines, "Open link in profile" beside a rule's launch, the menus) used to each find no engine answering
   * while the first one was still starting, and each start one. Now a start stays in flight for its directory until a
   * command line reaches that engine or START_WAIT_MS pass: a launch that finds nothing answering meanwhile starts
   * nothing, and sends its own command line again every START_POLL_MS. Answers "waited" when that start ended
   * without its engine answering, and null when nothing answered and `start` is false (an engine was taken for open,
   * and did not answer): the caller reads the profile again before it starts anything, since its state may have
   * changed meanwhile. A start that fails leaves nothing in flight; other profiles never wait for this one.
   *
   * Each send blocks this window until the engine answers or the remote service gives up (#1093 review): an engine that
   * has taken its bus name and does not answer holds it for D-Bus's timeout. The first send of a launch is the one it
   * made before #1093 as well; the waits add no more of them than this: after a send that failed slowly (STALL_FACTOR),
   * no launch sends to that directory while a start is in flight there until that much time has passed, unless a send
   * there fails at once or reaches the engine meanwhile (nothing there holds the name without answering), and a launch
   * whose wait ended at the deadline sends nothing more itself (its caller reads the profile again, and that send is
   * the next one).
   *
   * `beforeStart`: an async check run after nothing answered and before an engine is started, when one would be
   * (#1106): routing reads the profile's lock state again there, since its engine may have exited and its Vault locked
   * the profile while the link was sent; routing and the menus have the Vault's tools hold an unlocked profile there,
   * until the engine started next has it (holdForStart, #1108). What it throws is thrown, and nothing is started or
   * held. A start that
   * another launch began while it ran is waited for, as by any launch that finds one in flight.
   */
  async sendOrStart(path, args, start = true, beforeStart = null) {
    const service = this.#service;
    const quiet = () => ChromeUtils.now() < (this.#stalled.get(path) ?? 0);
    const send = () => {
      const began = ChromeUtils.now();
      try {
        service.sendCommandLine(path, args, true);
      } catch {
        // No running instance of that profile answers (yet). One that took this long met an engine that has its bus
        // name and does not answer: no launch sends there again for a while while a start is in flight.
        const took = ChromeUtils.now() - began;
        if (took > START_POLL_MS) {
          this.#stalled.set(path, ChromeUtils.now() + STALL_FACTOR * took);
        } else {
          // Failed at once: nothing holds the name now, so an earlier mark was left by an engine that is gone (#1093
          // review, round 2), and launches waiting for the start in flight send to the one that comes up.
          this.#stalled.delete(path);
        }
        return false;
      }
      this.#stalled.delete(path);
      const held = this.#starts.get(path);
      if (held) {
        held.answered = true; // its engine answers: that start is over, and the launches waiting for it send now
      }
      this.#endStart(path, held);
      return true;
    };
    if (!(this.#starts.has(path) && quiet()) && send()) {
      return "delivered";
    }
    const pending = this.#starts.get(path);
    if (pending) {
      for (;;) {
        const wait = Math.max(START_POLL_MS, (this.#stalled.get(path) ?? 0) - ChromeUtils.now());
        await Promise.race([pending.over, new Promise(resolve => lazy.setTimeout(resolve, wait))]);
        if (this.#starts.get(path) !== pending) {
          // Over: an engine answered another launch, and this one is sent there too; or the deadline passed, and the
          // caller reads the profile again before it sends or starts anything.
          return pending.answered && send() ? "delivered" : "waited";
        }
        if (!quiet() && send()) {
          return "delivered";
        }
      }
    }
    if (!start) {
      return null;
    }
    if (beforeStart) {
      await beforeStart();
      if (this.#starts.has(path)) {
        return this.sendOrStart(path, args, start, beforeStart); // another launch started it meanwhile: wait for that
      }
    }
    // In flight from here, in the same turn as the failed send above, or as the look for a start in flight after the
    // check: no other launch runs in between.
    this.#startHeld(path, () => service.execProcess(["--profile", path, ...args]));
    return "started";
  }

  /**
   * Run `start`, which may start an engine on the profile at `path`, as the start in flight there (#1093): until a
   * command line reaches that directory's engine, or START_WAIT_MS pass. Called in the same turn as the check that
   * found none in flight. A `start` that throws started nothing, and holds nothing.
   */
  #startHeld(path, start) {
    const record = {};
    record.over = new Promise(resolve => (record.end = resolve));
    this.#starts.set(path, record);
    try {
      start();
    } catch (e) {
      this.#endStart(path, record); // nothing started: nothing is held
      throw e;
    }
    record.timer = lazy.setTimeout(() => this.#endStart(path, record), START_WAIT_MS);
  }

  /** The start in flight at `path` is over (its engine answered, it failed, or START_WAIT_MS passed). */
  #endStart(path, record) {
    if (!record) {
      return;
    }
    if (this.#starts.get(path) === record) {
      this.#starts.delete(path);
    }
    if (record.timer !== undefined) {
      lazy.clearTimeout(record.timer);
    }
    record.end();
  }

  /**
   * What was done (#1062): "launched" (the profile started or reached), "unlock" (its unlock page opened), or the code
   * of the refusal ("migrating", one of STAGING_REFUSALS, "not-found", and "locked" for the panel). `panel`: for
   * switchTo(), which fails with "locked" where the menus open the unlock page, and with the lock state's error when it
   * cannot be read. `again`: read anew after an engine taken for open did not answer.
   */
  async #launchChecked(profile, urls, { again = false, panel = false } = {}) {
    // In an engine an agent drives, these menus start no other profile and open no unlock page for one, as
    // switchTo() and openTemporary() refuse: the engine started would inherit the agent's environment.
    refuseInAgentEngine();
    // Before the lock state, as the chooser does: a protection that finishes while that is read is still seen.
    const settled = await this.#settled(profile);
    if (settled !== "start" && settled !== "reuse") {
      // Refused: for the reason #settled read, itself or from the helper (#1069, #1186), with no second look (#1132).
      return this.#refusal(profile, settled);
    }
    if (again && settled === "reuse") {
      // Its engine did not answer and its lock still names a live process: nothing is started beside it.
      console.error("Nulavio profiles: interrupted protection", new ProfilesError("migrating"));
      return this.#refusal(profile, "migrating");
    }
    let state = null;
    let unread = null;
    try {
      state = await lazy.profileLockState(profile.path);
    } catch (e) {
      unread = e;
      console.error("Nulavio profiles: lock state", e); // not started: it may be a locked one
    }
    if (state === "plain" || state === "unlocked") {
      // The last wait before anything is sent or started: the profile is still the one this launch began with. Deleted
      // meanwhile (as a launch that waited for a start in flight may find it, #1093 review), or its id given to a new
      // profile elsewhere, nothing goes to its old directory, where the engine's --profile would make a new, empty
      // profile outside the group. As routing reads it again (NulavioRouting, #reachable).
      const now = await this.#service.getProfile(profile.id).catch(() => null);
      if (now?.path !== profile.path) {
        fail("not-found");
      }
      // The engine's launchInstance with the routed flag in front of its "-new-tab <address>" pairs, as Nulavio's
      // own "Open link in profile" sends them (NulavioRouting.openIn): to the running instance through the remote
      // service, or to a new one started on the profile's folder with an argument list, no shell.
      // "explicit": the band of the other profile does not credit the tab to a rule there (#785 review).
      // Its window alone (the menus' Profiles lists, the profile panel's "Open"): the engine's activation flag, which
      // its launchInstance (Firefox 162.0) sends a running instance when there are no addresses, and otherwise
      // starts the engine with, after "--profile <path>". Through sendOrStart, which knows which of the two it did
      // (#1334): only a start is held as a start in flight, so a window brought forward holds nothing, and a profile
      // closed after that starts again at its next launch. While a start of the profile is in flight it waits for that
      // engine to answer rather than start a second one (#1093).
      // An open profile with a protection's files staged beside it is only reached through the remote service; if its
      // engine is gone by then, it is settled again before anything starts (#1043 review).
      const args = urls?.length
        ? [`--${lazy.ROUTED_FLAG}`, `--${lazy.ROUTE_BY_FLAG}`, "explicit", ...urls.flatMap(url => ["-new-tab", url])]
        : [`--${ACTIVATE_FLAG}`];
      // An unlocked profile is held by the Vault's tools from just before its engine is started until that engine has
      // it (#1108): its auto-lock watcher, whose grace period may end meanwhile, or which may be closing the profile
      // whose engine has just exited, would otherwise unmount it under the new engine, which then starts on the bare,
      // read-only folder. Its volume gone by then ("locked"), nothing is started and the launch is an unlock, below.
      const hold = state === "unlocked" ? () => lazy.holdForStart(profile.path) : null;
      let done;
      try {
        done = await this.sendOrStart(profile.path, args, settled === "start", hold);
      } catch (e) {
        if (e?.code !== "locked") {
          throw e;
        }
        console.error("Nulavio profiles: locked before its start", e);
        state = "locked";
      }
      if (done === "delivered" || done === "started") {
        return "launched";
      }
      if (state !== "locked") {
        // Nothing answered: an engine taken for open did not (it exited, or its remote service is not there), or a
        // start in flight ended without its engine answering. Read again before anything starts.
        return this.#launchChecked(profile, urls, { again: settled === "reuse", panel });
      }
    }
    if (settled === "reuse") {
      // An open engine runs on a plain or unlocked profile only: this lock names some other process. No unlock page,
      // whose `status` would reach the undo that #settled kept the staged entry from (round 3); for a file or a link
      // there, the launcher refuses it as well now (#1032). The panel says the same (#1062).
      console.error("Nulavio profiles: interrupted protection", new ProfilesError("migrating"));
      return this.#refusal(profile, "migrating");
    }
    if (panel) {
      // The panel and Settings say it is locked (their unlock is the Vault's own page), or that its state could not be
      // read, which is never taken for locked or for plain.
      if (unread) {
        throw unread;
      }
      return this.#refusal(profile, "locked");
    }
    const url = (urls ?? []).find(u => /^https?:/i.test(u)) ?? null;
    try {
      await lazy.NulavioVault.openUnlockPage(profile.id, url, null, profile.path); // only this profile (#1105)
    } catch (e) {
      if (!url || e?.code !== "not-found") {
        throw e;
      }
      // Deleted (or its id given to a new profile) while its lock was read: the unlock page bound to it says it is
      // gone, as it did before the link was bound (#1130 review). The moved tab stays where it was.
      await lazy.NulavioVault.openUnlockPage(profile.id, null, null, profile.path);
    }
    return "unlock";
  }

  /**
   * `code`, the refusal of a launch, unless the profile is no longer the one the launch began with: deleted while it
   * was read (the Vault helper's `status` can take a while), or its id given to a new profile elsewhere. Then
   * "not-found", as the launch that goes ahead reads it (#1062; routing's #reachable, #1066). A look-up that fails
   * confirms nothing: the refusal stays as it was.
   */
  async #refusal(profile, code) {
    let now;
    try {
      now = await this.#service.getProfile(profile.id);
    } catch {
      return code;
    }
    return now?.path === profile.path ? code : "not-found";
  }

  /**
   * Delete another profile and its files. The engine refuses while that
   * profile is running (its lock), and the current profile is deleted
   * through the engine's own page, which closes this instance safely.
   *
   * `lastUnprotected`: the person was told that this is the last profile without a password and that Nulavio
   * will ask which profile to open, and for its password, at every start; without it that profile is refused.
   * The start-up chooser is turned on and written to profiles.ini before the profile goes, and the deletion
   * does not happen if that write fails. Answers `{ lastUnprotected }`: whether it was that profile, as the
   * module saw it when it deleted it (the page may have seen the group differently a moment before).
   */
  async remove(id, { lastUnprotected = false } = {}) {
    const profile = await this.#profile(id);
    if (profile.id === this.#service.currentProfile?.id) {
      fail("is-current");
    }
    const last = await this.#lastUnprotected(profile);
    if (last && !lastUnprotected) {
      fail("last-unprotected");
    }
    const lock = await lazy.profileLockState(profile.path);
    if (lock === "unlocked") {
      fail("unlocked"); // lock it first: its files are open
    }
    if (lock === "locked") {
      // Drop its keys first: without them the encrypted files can never be read again.
      await lazy.vaultHelper({ op: "forget", path: profile.path });
    }
    const chooserWas = Boolean(this.#service.groupToolkitProfile?.showProfileSelector);
    if (last) {
      // Before it goes: from the next start on, the chooser is the only way in.
      try {
        await this.#chooserOnAndWritten();
      } catch (e) {
        if (!chooserWas) {
          // Not written, so nothing is deleted, and the value in memory goes back too: a later write of the
          // engine's would otherwise switch the chooser on for a profile that is still there.
          await this.#service.setShowProfileSelectorWindow(false).catch(console.error);
        }
        throw e;
      }
    }
    try {
      await this.#service.deleteProfile(profile);
    } catch (e) {
      if (last && !chooserWas) {
        // The profile is still there (it is running): the chooser goes back to what the person had chosen.
        await this.#service.setShowProfileSelectorWindow(false).catch(console.error);
      }
      fail("in-use", String(e?.message ?? e));
    }
    await this.#setColor(profile.id, null);
    if (last) {
      // The start-up entry named the profile that is gone: it is this window's now, and written at once. (If
      // this write fails the chooser is still what a plain start shows; the entry is put right when a window
      // of this profile is next used, as at every start.)
      try {
        if (await this.#service.setDefaultProfileForGroup()) {
          await Cc["@mozilla.org/toolkit/profile-service;1"].getService(Ci.nsIToolkitProfileService).asyncFlushCurrentProfile();
        }
      } catch (e) {
        console.error("Nulavio Profiles: start-up profile", e);
      }
    }
    return { lastUnprotected: last };
  }

  // -- engine pages ---------------------------------------------------------

  #window() {
    const win = Services.wm.getMostRecentBrowserWindow();
    if (!win) {
      fail("no-window");
    }
    return win;
  }

  async openManager() {
    this.#requireAvailable();
    await this.ensureStore();
    this.#window().toOpenWindowByType("about:profilemanager", "about:profilemanager", "chrome,resizable,toolbar,centerscreen");
  }

  async openCurrentPage(page) {
    this.#requireAvailable();
    if (page !== "edit" && page !== "delete") {
      fail("unknown-page");
    }
    await this.ensureStore();
    if (page === "delete") {
      await this.#keepOneUnprotected(this.#service.currentProfile);
    }
    this.#window().openTrustedLinkIn(page === "edit" ? "about:editprofile" : "about:deleteprofile", "tab");
  }

  // -- icons ----------------------------------------------------------------

  // -- change notifications ---------------------------------------------------

  #observe() {
    if (this.#observing) {
      return;
    }
    this.#observing = true;
    Services.obs.addObserver(this, "sps-profiles-updated");
    Services.prefs.addObserver(PREF_COLORS, this);
    Services.prefs.addObserver(PREF_COLOR_MIGRATION, this);
  }

  observe() {
    this.#band = null;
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

export const NulavioProfiles = new NulavioProfilesClass();
