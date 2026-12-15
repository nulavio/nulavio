/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at http://mozilla.org/MPL/2.0/. */

/* Protected profiles in the browser (ADR 0006, S6).

   The browser never holds profile keys. Every Vault operation runs in the
   Nulavio tools shipped next to the engine (nulavio-tools/bin/nulavio vault
   api): an argument list without secrets, one JSON request on stdin (where a
   password or recovery code travels), one JSON answer on stdout. JavaScript
   strings cannot be wiped, so a typed secret lives in this process only as
   long as the page and this call keep it.

   Unlocking mounts the profile's encrypted volume and starts a watcher that
   locks it again when that profile's window closes. A profile that is open
   cannot be locked from another one: its own windows must close first. */

const lazy = {};
ChromeUtils.defineESModuleGetters(lazy, {
  NulavioProfiles: "resource://builtin-addons/nulavio-shell/modules/NulavioProfiles.sys.mjs",
  NulavioRouting: "resource://builtin-addons/nulavio-shell/modules/NulavioRouting.sys.mjs",
  PrivateBrowsingUtils: "resource://gre/modules/PrivateBrowsingUtils.sys.mjs",
  SelectableProfileService: "resource:///modules/profiles/SelectableProfileService.sys.mjs",
  callTool: "resource://builtin-addons/nulavio-shell/modules/NulavioTools.sys.mjs",
  profileLockState: "resource://builtin-addons/nulavio-shell/modules/NulavioVaultState.sys.mjs",
});

const SHELL_ID = "shell@nulavio.net";
const TIMEOUT_MS = 90000; // Argon2id (256 MiB) plus mounting; encryption of a new profile copies files
// A new key copies every file of the profile into a new volume (ADR 0015): minutes for a large one. If the
// tools are stopped here, the next use of the profile undoes it (the copy was not whole yet) or finishes it
// (it was): the page reads the profile again and says what it has, never "nothing was changed".
const REKEY_TIMEOUT_MS = 60 * 60 * 1000;
const KINDS = new Set(["password", "recovery-code", "os-keyring", "phone", "combined"]);
const METHODS = new Set(["password", "recovery-code", "os-keyring"]);
// Connecting a phone is not offered yet (D10): off unless this pref says otherwise. Unlocking with a
// phone that is already connected, and removing it, never depend on it.
const PREF_PHONE_PAIRING = "nulavio.vault.phone.pairing";
const phonePairing = () => Services.prefs.getBoolPref(PREF_PHONE_PAIRING, false);
// "confirm-recovery-code": the new code, typed back, is the `current` secret; the old code goes (#187).
const CHANGES = new Set(["new-recovery-code", "confirm-recovery-code", "add-password", "add-keyring", "remove-method"]);
// What an unlock did with a recovery code replacement left unfinished (the helper's fixed words).
const SETTLED = new Set(["finished", "undone", "unsettled", "unknown"]);
const settled = answer => (SETTLED.has(answer?.recovery_code) ? answer.recovery_code : null);
// A change that was saved but could not be recorded inside the profile (#177): the page says so next
// to the result. Only these words pass; anything else the helper might write is dropped.
const WARNINGS = new Set(["not-recorded"]);
const warning = answer => (WARNINGS.has(answer?.warning) ? answer.warning : null);
// Removing the computer login goes through when the system keyring keeps its key (#968): the helper's answer then
// names the keyring's error, and the page says the key was left. Only these codes pass; anything else is dropped.
const KEYRING_LEFT = new Set(["keyring-clear-failed", "keyring-unavailable"]);
const keyringLeft = answer => (KEYRING_LEFT.has(answer?.keyring_left) ? answer.keyring_left : null);
const MAX_SECRET = 1024;
// The code of a refusal of the window after an unlock (#1389), as the experiment passes codes on; anything else, or an
// error with no code, is "unexpected".
const REFUSAL_CODE = /^[a-z][a-z-]{0,63}$/;

export class VaultError extends Error {
  constructor(code, message = code) {
    super(message);
    this.name = "VaultError";
    this.code = code;
  }
}

function fail(code, message) {
  throw new VaultError(code, message);
}

function checkSecret(value) {
  if (typeof value !== "string" || !value.length || value.length > MAX_SECRET) {
    fail("bad-secret");
  }
  return value;
}

// What the helper's "storage-failed" says beside it for a folder at `P.plaintext-migrating` with a file system mounted
// at a folder inside it (the launcher's storage.MOUNTED_INSIDE, #991): refused, since it may be the protection's own
// folder, and kept as it is, the mount included. The Shell says it as "staging-mounted-inside" (#1493), whose words
// (err_*, the chooser's notice) name that folder and say to move nothing, as `nulavio run` and `nulavio vault status`
// do; any other "storage-failed" stays as it is.
const MOUNTED_INSIDE = "a folder with a file system mounted inside it";

/** One request to the Vault helper; resolves to its JSON answer or throws its error code. */
export async function helper(request, timeoutMs = TIMEOUT_MS) {
  try {
    return await lazy.callTool(["vault", "api"], request, timeoutMs);
  } catch (e) {
    if (e?.code === "storage-failed" && e?.what === MOUNTED_INSIDE) {
      fail("staging-mounted-inside");
    }
    fail(e.code ?? "helper-failed");
  }
}

// Without these the Vault's tools are not there to hold a profile: it is started as before #1108, unheld.
const NO_TOOLS = new Set(["tools-missing", "storage-unavailable"]);

/**
 * Before an engine is started on a protected profile read as unlocked (#1108): the Vault's tools keep its auto-lock
 * watcher off it until that engine holds it (the helper's `hold-for-engine`, under the profile's state lock, which the
 * watcher unmounts under). Without it, a watcher whose grace period ended between the Shell's look and the engine's
 * start, or one closing the profile whose engine had just exited, unmounted the volume, and the engine started on the
 * bare, read-only folder. Resolves "held", or "unheld" when the tools are not there (tools-missing,
 * storage-unavailable), which never stopped an unlocked profile from starting. Throws VaultError: "locked" when the
 * volume is gone by now (the caller turns the launch into an unlock), or the helper's refusal ("storage-failed",
 * "failed", "helper-failed"; "hold-failed" for an answer that is no hold), and nothing may be started then. The
 * helper's "busy" is "hold-busy" here (#1464): it means that another change holds the profile's state lock, which
 * err_busy's words (files of the profile still in use) do not say. A file system mounted inside the staged folder,
 * which the hold meets as it settles the profile, is "staging-mounted-inside", as helper() says it for `status`
 * (#1493, #1532).
 */
export async function holdForStart(path) {
  let answer;
  try {
    answer = await helper({ op: "hold-for-engine", path });
  } catch (e) {
    if (NO_TOOLS.has(e?.code)) {
      return "unheld";
    }
    if (e?.code === "busy") {
      fail("hold-busy");
    }
    throw e;
  }
  if (answer?.held !== true) {
    fail("hold-failed"); // an answer that is no hold: nothing is started
  }
  return "held";
}

class Vault {
  #capabilities = null;

  async capabilities() {
    if (this.#capabilities) {
      return { ...this.#capabilities, phonePairing: phonePairing() };
    }
    try {
      const found = await helper({ op: "capabilities" });
      if (found.storage && found.sodium) {
        this.#capabilities = found; // only a working setup is remembered; a missing one is checked again
      }
      return { ...found, phonePairing: phonePairing() };
    } catch (e) {
      return { storage: false, sodium: false, keyring: false, phonePairing: false, reason: e.code ?? "unexpected" };
    }
  }

  /**
   * The profile with this id, and its directory. `expected`: the directory of the profile the caller was opened for
   * (the unlock page's held link), or null. A profile with the id at another directory is a new one that reused a
   * deleted profile's id: "not-found", as for a profile that is gone, before the helper is asked anything (#1105).
   */
  async #path(profileId, expected = null) {
    const service = lazy.SelectableProfileService;
    await service.init();
    const profile = await service.getProfile(Number(profileId));
    if (!profile || (expected !== null && profile.path !== expected)) {
      fail("not-found");
    }
    return { profile, path: profile.path, isCurrent: profile.id === service.currentProfile?.id };
  }

  /**
   * Fails with "not-found" when the id no longer names the profile at `path`: deleted, or its id given to a new profile
   * at another directory, while the caller waited (#1169). Read after the caller's last wait.
   */
  async #still(profileId, path) {
    const now = await lazy.SelectableProfileService.getProfile(Number(profileId));
    if (now?.path !== path) {
      fail("not-found");
    }
  }

  /**
   * What the unlock page needs: name, colour, methods (ids and kinds only), lock state. The profile is read again after
   * the list and the helper (#1169): one deleted meanwhile, whose missing vault directory the helper reads as not
   * protected, or whose id a new profile got, is "not-found", which the page shows as gone, never as one to "Open".
   * `path`: the directory read and checked here. The page opened with none (a bare id: the popup, Settings, a new
   * profile) binds itself to it on its first read, so its unlock, its phone and its "Open" go only to that profile.
   */
  async status(profileId, expected = null) {
    const { profile, path, isCurrent } = await this.#path(profileId, expected);
    // Its colour from the list by id and directory: never a newer profile's that got the id meanwhile (#1105).
    const listed = (await lazy.NulavioProfiles.list()).profiles.find(p => p.id === profile.id && p.path === path);
    const state = await helper({ op: "status", path });
    await this.#still(profile.id, path);
    return {
      id: profile.id,
      path,
      name: profile.name,
      avatar: profile.avatar,
      color: listed?.color ?? null,
      isCurrent,
      encrypted: state.encrypted,
      locked: state.encrypted ? state.locked : false,
      running: Boolean(state.running),
      openWithoutEngine: Boolean(state.open_without_engine),
      // `unconfirmed`: a new recovery code not typed back yet (#187); the old one still opens the profile.
      methods: (state.methods ?? []).map(m => ({ id: m.id, method: m.method, label: m.label, unconfirmed: m.unconfirmed === true })),
      protection: state.protection ?? [],
      // When the profile's key was made, and when a method was last removed or replaced since (ADR 0015).
      // `tracked` false: a key file from before this was kept; what was removed since is not known.
      key: {
        created: typeof state.key?.created === "string" ? state.key.created : null,
        lastRemoval: typeof state.key?.last_removal === "string" ? state.key.last_removal : null,
        tracked: state.key?.tracked === true,
      },
    };
  }

  /**
   * Unlock with one method, then open the profile (with a held-back address, if any). `expected`: as for #path. The
   * held-back address goes only to the profile unlocked here: by the time the unlock is done, the id may name another.
   * The helper's own refusals fail as before. A refusal of the window after the helper unlocked the profile does not:
   * it is answered as `refused`, with no `opened`, so the page can say the profile was unlocked (#1389).
   */
  async unlock(profileId, method, secret = null, url = null, expected = null) {
    if (!METHODS.has(method)) {
      fail("no-such-method");
    }
    const { path } = await this.#path(profileId, expected);
    const request = { op: "unlock", path, method };
    if (method !== "os-keyring") {
      request.secret = checkSecret(secret);
    }
    const answer = await helper(request);
    // What the unlock did with a recovery code replacement left unfinished, only when it did something, and
    // whether that could be recorded inside the profile (only the helper's fixed word passes).
    const note = settled(answer) ? { settled: settled(answer) } : {};
    if (settled(answer) && answer.warning === "not-recorded") {
      note.warning = "not-recorded";
    }
    return { ...(await this.#openAfterUnlock(profileId, url, path)), ...note };
  }

  /**
   * The window after an unlock: the profile, with the held-back address if any, only to `expected` (#1105), and without
   * one by id and directory too (#1169): a profile that got the id while the helper unlocked, or the phone was asked, is
   * not started or brought forward ("not-found", which the page shows as gone). Answers `{ opened }`, or
   * `{ opened: null, refused }` with the code of the refusal (routing's openIn, switchTo(): the staging path's codes,
   * "migrating", "locked", "invalid-profile", "not-found", "agent-window", ...), which is the window's and not the
   * unlock's (#1389).
   */
  async #openAfterUnlock(profileId, url, expected) {
    try {
      const done = url
        ? await lazy.NulavioRouting.openIn(Number(profileId), url, expected)
        : await lazy.NulavioProfiles.switchTo(Number(profileId), expected);
      return { opened: done.action };
    } catch (e) {
      const coded = typeof e?.code === "string" && REFUSAL_CODE.test(e.code);
      if (!coded) {
        console.error(e); // as the experiment logs an error it passes on as "unexpected"
      }
      return { opened: null, refused: coded ? e.code : "unexpected" };
    }
  }

  async lock(profileId) {
    const { path, isCurrent } = await this.#path(profileId);
    if (isCurrent) {
      fail("lock-current"); // a profile cannot lock itself while it is open: "Lock now" closes its windows first
    }
    return helper({ op: "lock", path });
  }

  /**
   * "Bloquear agora" for this browser's own profile (UX4): a profile cannot lock itself while it
   * is open, so the tools first start a watcher that locks it once this instance has exited, and
   * then the browser quits the way the person would. The engine still asks about unsaved work
   * and many open tabs; if the person keeps the windows, nothing closes and the watcher locks
   * the profile at the next exit instead.
   */
  async lockCurrent() {
    const path = Services.dirsvc.get("ProfD", Ci.nsIFile).path;
    if ((await lazy.profileLockState(path)) !== "unlocked") {
      fail("not-encrypted");
    }
    await helper({ op: "lock-on-exit", path });
    const cancel = Cc["@mozilla.org/supports-PRBool;1"].createInstance(Ci.nsISupportsPRBool);
    Services.obs.notifyObservers(cancel, "quit-application-requested");
    if (cancel.data) {
      return { quit: false };
    }
    Services.startup.quit(Ci.nsIAppStartup.eAttemptQuit);
    return { quit: true };
  }

  /** Create a profile that is encrypted from the start; returns its id and the recovery code (shown once). */
  async createProtected({ name, templateId = null, avatar, color, password = null, keyring = false } = {}) {
    if (!password && !keyring) {
      fail("no-method");
    }
    if (password !== null) {
      checkSecret(password);
    }
    const id = await lazy.NulavioProfiles.create({ name, templateId, avatar, color });
    const { path } = await this.#path(id);
    try {
      const { recovery_code: recoveryCode } = await helper({ op: "encrypt", path, password, keyring: Boolean(keyring) });
      return { id, recoveryCode };
    } catch (e) {
      // Never leave a profile the user believes is protected but is not. (When every other profile has a
      // password, this one is for a moment the last without: it goes all the same, it never was one to keep.)
      await lazy.NulavioProfiles.remove(id, { lastUnprotected: true }).catch(console.error);
      throw e;
    }
  }

  /** Add or remove a method, or replace the recovery code: an existing secret is asked again first. */
  async change(profileId, op, { current, password = null, envelope = null } = {}) {
    if (!CHANGES.has(op)) {
      fail("bad-request");
    }
    const { path } = await this.#path(profileId);
    const request = { op, path, current: checkSecret(current) };
    if (op === "add-password") {
      request.password = checkSecret(password);
    }
    if (op === "remove-method") {
      request.envelope = String(envelope ?? "");
    }
    const answer = await helper(request);
    return { done: true, recoveryCode: answer.recovery_code ?? null, warning: warning(answer), keyringLeft: keyringLeft(answer) };
  }

  /** What a new key for the profile needs (its size, the free space), and whether it is closed (ADR 0015). */
  async rekeyCheck(profileId) {
    const { path, isCurrent } = await this.#path(profileId);
    const found = await helper({ op: "rekey-check", path });
    return {
      size: Number(found.size) || 0,
      free: Number(found.free) || 0,
      enough: found.enough === true,
      closed: !isCurrent && found.locked === true && found.running !== true,
    };
  }

  /**
   * A new key for the profile's volume (ADR 0015): after it, a key file from before opens nothing with any
   * secret. The profile must be closed. Returns what became of each unlock method (kind and label only).
   */
  async rekey(profileId, { current } = {}) {
    const { path, isCurrent } = await this.#path(profileId);
    if (isCurrent) {
      fail("rekey-current"); // its files are in use by this very browser
    }
    const answer = await helper({ op: "rekey", path, current: checkSecret(current) }, REKEY_TIMEOUT_MS);
    const listed = items =>
      (Array.isArray(items) ? items : []).filter(m => KINDS.has(m?.method)).map(m => ({ method: m.method, label: String(m.label ?? "") }));
    return { done: true, carried: listed(answer.carried), dropped: listed(answer.dropped) };
  }

  // -- phone (Nulavio Companion, ADR 0005, S11) ---------------------------------------------

  /**
   * Start pairing a phone ("pair", needs a current secret) or an unlock with the paired phone
   * ("unlock"). The Nulavio tools run the operation; the page gets the session id and the code to
   * show, as rows of QR modules drawn by the engine's own encoder.
   */
  async phoneStart(profileId, kind, { current = null, path: expected = null } = {}) {
    if (kind === "pair" && !phonePairing()) {
      fail("phone-not-yet"); // the page does not offer it; a call from elsewhere is refused the same way
    }
    const { path } = await this.#path(profileId, expected);
    const request = kind === "pair" ? { op: "phone-pair-start", path, current: checkSecret(current) } : { op: "phone-unlock-start", path };
    const answer = await helper(request);
    if (answer.error || typeof answer.qr !== "string") {
      fail(answer.error ?? "failed");
    }
    const { QR } = ChromeUtils.importESModule("moz-src:///toolkit/components/qrcode/encoder.mjs");
    const { matrix } = QR.encodeToMatrix(answer.qr, "L");
    const rows = matrix.map(row => row.map(dark => (dark ? "1" : "0")).join(""));
    return { session: answer.session, expiry: answer.expiry, qr: rows, code: answer.qr };
  }

  /** A running session: "status", "confirm" (the user's answer about the 6 digits) or "cancel". */
  async phoneSession(session, action, match = false) {
    const answer = await helper({ op: "phone-session", session: String(session), action, match: Boolean(match) });
    if ("recovery_code" in answer) {
      answer.settled = settled(answer);
      delete answer.recovery_code;
    }
    if ("warning" in answer) {
      answer.warning = warning(answer);
    }
    return answer;
  }

  /**
   * After an unlock with the phone: open the profile, with the held-back address if any, only the one at `expected`
   * when the page is bound to a directory, with a link or not (#1105, #1169).
   * A refusal is answered as `refused`, as unlock() answers it (#1389): the page already knows the phone unlocked it.
   */
  async phoneOpen(profileId, url = null, expected = null) {
    return this.#openAfterUnlock(profileId, url, expected);
  }

  /**
   * The page shown instead of a locked profile: never the site, never the profile itself. In a normal window, a new
   * one when only private ones are open, as routing opens its held-link pages (#670): it may carry a held link, and
   * its caller may have waited (routing reads the profile first), so the last window used may be another, private one
   * (#1066 review, round 2). With permanent private browsing every window is private, and any of them is used.
   *
   * With a link, the page is bound to the profile that has the id now, by its directory (#1105): `expected`, the
   * directory its caller checked (routing's reading, the held-link page's button), or else the one read here. A
   * profile with the id at another directory gets no page ("not-found"), and the page refuses a profile that gets the
   * id later. Read before the window, so nothing waits between holding the link and opening its page. With no link
   * but an `expected` directory (the engine's menus, which read the profile's lock first), the page is bound to that
   * directory too, without a read here: a profile deleted, or whose id a new one got, meanwhile is shown as gone, not
   * as the new profile to unlock (#1130 review).
   */
  async openUnlockPage(profileId, url = null, source = null, expected = null) {
    const profile = url ? (await this.#path(profileId, expected)).profile : null;
    const win = Services.wm.getMostRecentBrowserWindow();
    const policy = WebExtensionPolicy.getByID(SHELL_ID);
    if (!win || !policy) {
      fail("no-window");
    }
    const params = new URLSearchParams({ p: String(profileId) });
    if (url) {
      // The page gets only an id for the link: it reads the link and the profile from the routing module.
      const held = { u: url, p: Number(profileId), path: profile.path, src: source };
      params.set("h", lazy.NulavioRouting.hold("vault/unlock.html", held));
    } else if (expected !== null) {
      const held = { u: null, p: Number(profileId), path: expected, src: source };
      params.set("h", lazy.NulavioRouting.hold("vault/unlock.html", held));
    }
    const forceNonPrivate = !lazy.PrivateBrowsingUtils.permanentPrivateBrowsing;
    win.openTrustedLinkIn(`${policy.getURL("vault/unlock.html")}?${params}`, "tab", { forceNonPrivate });
  }
}

export const NulavioVault = new Vault();

/** The helper call, for other Shell modules (profile deletion). */
export const vaultHelper = helper;
