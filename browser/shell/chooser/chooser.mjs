/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at http://mozilla.org/MPL/2.0/. */

/* The engine's profile chooser (about:profilemanager, #43): the window a plain start shows when the
   chooser is on, and the one "Gerenciar perfis" opens from a running profile. It runs before any
   profile has started, so nothing of the Shell is running there: the engine's patch 0011 imports
   this module into the chooser's own document (system principal) and asks it before every launch.

   - lockStates(profiles): which profiles are protected and locked, for the cards (a lock and the word).
   - mustChoose(profiles, states): the words for "this window is shown at every start" when every profile
     has a password, for the chooser to show in place of its checkbox's own.
   - beforeLaunch(document, profile): true when the profile may be launched now; for a locked protected
     profile, after it was unlocked here with one of its methods (password, this computer's login,
     recovery code). false when the person went back, and the chooser stays as it was. In an engine an
   agent drives, always false, before anything is read or unlocked: the chooser opened from such a
   window starts no profile and unlocks none (an engine started from there would inherit the agent's
   environment; NulavioProfiles refuses the same launches, agent-window).

   Whether a profile is protected, and locked, is read from its files and the mount table (lockState
   below), not asked of the Vault's tools: they are optional (gocryptfs, FUSE, libsodium), and a profile
   without a password opens the same with or without them. The one exception is a profile with an interrupted
   protection beside it (P.plaintext-migrating, #1023): the helper's `status` settles that first, as the launcher's
   own commands do, and without the tools, or with the staged files still there afterwards, it is not started. That
   folder is looked for first, and anything but a folder there is not handed to the helper: it is refused. A profile
   that is running already is reused as it is, without the helper, whose undo would run under its engine (#1033).
   An unlocked profile is held by the tools, when they are there, from just before its launch until its engine has it,
   so its auto-lock watcher does not unmount it under the starting engine (hold, #1108).

   It talks to the same Vault helper as the unlock page (NulavioVault.helper: `status`, `unlock`; holdForStart), and
   its words are the unlock page's, in Fluent (l10n/<locale>/nulavio/chooser.ftl). The phone is not
   offered here: its session needs the Shell. A secret goes from the field to the helper's stdin and
   the field is emptied; nothing else keeps it. */

import { recoveryGuide } from "../lib/recovery-guide.mjs";

const { helper, holdForStart } = ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioVault.sys.mjs");
const { profileLockState, PLAIN, LOCKED, UNLOCKED } = ChromeUtils.importESModule(
  "resource://builtin-addons/nulavio-shell/modules/NulavioVaultState.sys.mjs"
);

const { engineOnProfile } = ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioEngineLock.sys.mjs");

const { NulavioAgentNetwork } = ChromeUtils.importESModule(
  "resource://builtin-addons/nulavio-shell/modules/NulavioAgentNetwork.sys.mjs"
);

const BASE = "resource://builtin-addons/nulavio-shell/";
const METHODS = ["password", "os-keyring", "recovery-code"];
const SETTLED = { finished: "recovery-finished", undone: "recovery-undone", unsettled: "recovery-unsettled", unknown: "recovery-unknown" };
const UNAVAILABLE = new Set(["tools-missing", "storage-unavailable", "helper-failed"]);
// The helper's refusals of what is at `P.plaintext-migrating` for what it is, each with a notice of its own
// (stagingRefused): wherever the chooser meets one, its `status` before the lock state, its `status` for a locked
// profile, or the unlock step's `unlock`, an entry that came after the chooser's own look included (#1132). And a folder
// there with a file system mounted inside it, the helper's "storage-failed" said as "staging-mounted-inside" (#1493).
const STAGING = new Set(["staging-refused", "staging-unproven", "profile-folder-refused", "staging-mounted-inside"]);

// -- words ----------------------------------------------------------------------------------------

/* The words are Fluent messages inside the Shell (l10n/<locale>/nulavio/chooser.ftl), the same as the
   unlock page's. Before any profile has started the Shell has not registered its files: the chooser
   does it here, under its own name, when they are not there yet. */
const L10N = `${BASE}l10n/{locale}/`;
const IDS = [
  "locked", "headline", "password", "recovery", "unlock", "unlock-recovery", "use-keyring", "use-recovery", "cancel", "back",
  "unlocking", "no-master-key", "wrong-password", "wrong-recovery", "recovery-malformed", "recovery-required",
  "keyring-unavailable", "unavailable-headline", "storage-missing", "gone-headline", "gone", "unread-headline", "unexpected",
  "recovery-finished", "recovery-undone", "recovery-unsettled", "recovery-unknown", "not-recorded", "locked-again",
  "open-unread", "copy-guide", "guide-copied", "guide-copy-failed",
  "must-choose", "agent-headline", "agent-window", "migrating-headline", "migrating", "staging-refused-headline",
  "staging-unproven-headline", "profile-folder-refused-headline", "staging-mounted-inside-headline", "other-mount-headline",
  "busy-headline", "busy",
  "helper-failed-headline", "helper-failed", "left-open",
];
let l10n = null;
const words = new Map();

async function loadWords() {
  if (l10n) {
    return;
  }
  const registry = L10nRegistry.getInstance();
  if (!registry.hasSource("nulavio-shell") && !registry.hasSource("nulavio-chooser")) {
    registry.registerSources([new L10nFileSource("nulavio-chooser", "app", ["en-US", "pt-BR"], L10N)]);
  }
  l10n = new Localization(["nulavio/chooser.ftl"]);
  const values = await l10n.formatValues(IDS.map(id => ({ id: `nulavio-chooser-${id}` })));
  IDS.forEach((id, i) => words.set(id, values[i] ?? id));
}

const t = id => words.get(id) ?? id;
/** A message with the profile's name in it. */
const named = (id, profile) => l10n.formatValue(`nulavio-chooser-${id}`, { profile: profile.name });

// -- is it protected, and locked? --------------------------------------------------------------------

/** The path as the mount table has it: symbolic links followed. */
function real(path) {
  const file = Cc["@mozilla.org/file/local;1"].createInstance(Ci.nsIFile);
  file.initWithPath(path);
  try {
    file.normalize();
  } catch {
    // as given
  }
  return file.path;
}

// /proc's files stat as empty, and without maxBytes IOUtils reads no more than a file's size: nothing (#1080).
// A mount table line is about 100 bytes, a container's overlay a few thousand: room for thousands of mounts.
const MOUNT_TABLE_BYTES = 4 * 1024 * 1024;
// A handle's /proc/self/fdinfo is a few lines; the bound only gives the read a size.
const FDINFO_BYTES = 4096;
// open(2)'s flags for a handle that opens nothing in the file system it reaches (#1495). The same on every
// architecture Nulavio is built for (x86_64, aarch64): O_PATH and O_CLOEXEC are asm-generic's there, where O_DIRECTORY
// and O_NOFOLLOW differ, so those two are left out. Neither is needed: only a mount that is a row at P counts as
// reached, so a handle that followed a link put at P (or reached anything else) reaches no row there, and is refused.
const O_PATH = 0o10000000;
const O_CLOEXEC = 0o2000000;
let libc = null;

/**
 * open(2) and close(2) from the C library, through js-ctypes as NulavioEngineLock reads a link ("a.out", #1448), for a
 * handle on P whose mount can be read (#1495): the Shell's file APIs give none. open() answers -1 when it cannot take
 * one.
 */
function syscalls() {
  if (!libc) {
    const { ctypes } = ChromeUtils.importESModule("resource://gre/modules/ctypes.sys.mjs");
    const lib = ctypes.open("a.out");
    const { default_abi, int, char } = ctypes;
    libc = {
      // path, flags, mode (unused without O_CREAT): declared with its mode, as Mozilla's own OS.File declared it.
      open: lib.declare("open", default_abi, int, char.ptr, int, int),
      close: lib.declare("close", default_abi, int, int),
    };
  }
  return libc;
}

/**
 * The id of the mount the open handle `fd` is on, as the mount table's first field writes it: `mnt_id` in
 * /proc/self/fdinfo, as the launcher's _mount_id() reads it (#992, #1502). null when it cannot be read, has no
 * `mnt_id`, or one that is not a number: then no row at P is the one reached.
 */
async function mountOf(fd) {
  let info;
  try {
    info = new TextDecoder().decode(await IOUtils.read(`/proc/self/fdinfo/${fd}`, { maxBytes: FDINFO_BYTES }));
  } catch {
    return null;
  }
  for (const line of info.split("\n")) {
    const [name, value = ""] = line.split(":");
    if (name === "mnt_id") {
      return /^\d+$/.test(value.trim()) ? value.trim() : null;
    }
  }
  return null;
}

/**
 * Whether this profile's own gocryptfs volume is mounted at `path`, with no other file system there
 * (/proc/self/mountinfo, whose paths escape spaces and the like), by the launcher's own_volume_refusal() since #992,
 * which `status`, `nulavio run`, the AI Bridge and an unlock go by: false with nothing at P; true only when the
 * profile is open there; and otherwise this throws. Another file system there (SSHFS, a bind mount), alone or over or
 * under a volume, is never the profile's open volume (#984). The volume seen at P is the mount a lookup of P reaches
 * (#1495): a handle on P is taken first, the id of the mount it is on read from /proc/self/fdinfo, and the table read
 * after it, so a mount made later is in the table and not taken for reached. That row must be one no other row at P
 * covers, a gocryptfs volume served from this profile's own P.vault/cipher (named as given or with its parent
 * resolved, as gocryptfs keeps the path it was given, the source compared byte for byte after the table's escapes are
 * undone, as the launcher's _own_source(); not another encrypted folder's volume, #1455), with the whole of it (mount
 * root "/", not a bind mount of one of its folders), and no other row of the whole volume under it in the stack at P
 * (not the volume bind-mounted over itself). A volume whose row is at P while the lookup reaches a file system mounted
 * over a folder above P, a handle that cannot be taken or whose mount cannot be read, and a row reached that another
 * row at P covers are not the volume either. Another folder's volume under the profile's own is hidden by it: open.
 * A peer of the volume at the same path (a folder above P bind-mounted over itself on a shared mount tree) is not
 * under it: the one reached is open. A table that fills the bound, which may have been cut short, and one that cannot
 * be read throw too.
 */
async function mounted(path) {
  const unescape = field => field.replace(/\\([0-7]{3})/g, (_m, octal) => String.fromCharCode(parseInt(octal, 8)));
  // Names compared byte for byte, as the launcher's (os.fsdecode): windows-1252 gives each of the 256 bytes its own
  // character, where UTF-8 would read a byte that is not UTF-8 as U+FFFD, as a name with U+FFFD in it (#1096 review).
  const bytewise = new TextDecoder("windows-1252");
  const bytes = name => bytewise.decode(new TextEncoder().encode(name));
  const where = real(path);
  const wanted = bytes(where);
  // The launcher's Container._own_source(): P.vault/cipher beside the folder as given, and beside its resolved parent.
  const cipher = parent => PathUtils.join(parent, `${PathUtils.filename(path)}.vault`, "cipher");
  const own = new Set([cipher(PathUtils.parent(path)), cipher(real(PathUtils.parent(path)))].map(bytes));
  const { open, close } = syscalls();
  const fd = open(where, O_PATH | O_CLOEXEC, 0);
  let reached = null;
  let table;
  try {
    reached = fd >= 0 ? await mountOf(fd) : null;
    table = await IOUtils.read("/proc/self/mountinfo", { maxBytes: MOUNT_TABLE_BYTES });
  } finally {
    if (fd >= 0) {
      close(fd);
    }
  }
  if (table.length >= MOUNT_TABLE_BYTES) {
    throw new Error("the mount table is larger than it is read");
  }
  const rows = [];
  for (const line of bytewise.decode(table).split("\n")) {
    const [head, after = ""] = line.split(" - ");
    const fields = head.split(" ");
    if (unescape(fields[4] ?? "") === wanted) {
      const [kind, source = ""] = after.split(" ");
      rows.push({ mount: fields[0], parent: fields[1], root: fields[3], kind, source });
    }
  }
  if (rows.some(row => row.kind !== "fuse.gocryptfs")) {
    throw new Error("another file system is mounted at the profile's folder");
  }
  if (!rows.length) {
    return false;
  }
  // The launcher's _own_refusal(): the row reached (_reached_row), else the table's visible one (_visible_row).
  const covered = new Set(rows.map(row => row.parent));
  const uncovered = rows.filter(row => !covered.has(row.mount));
  const top = reached === null ? undefined : uncovered.findLast(row => row.mount === reached);
  const shown = top ?? uncovered.at(-1);
  const whole = row => row.kind === "fuse.gocryptfs" && row.root === "/" && own.has(unescape(row.source));
  if (!shown || !own.has(unescape(shown.source))) {
    throw new Error("a volume of another encrypted folder is mounted at the profile's folder");
  }
  if (shown.root !== "/") {
    throw new Error("a folder of the profile's volume, not the whole volume, is mounted at the profile's folder");
  }
  if (!top) {
    throw new Error("the profile's folder does not reach its volume");
  }
  const byId = new Map(rows.map(row => [row.mount, row]));
  const seen = new Set([top.mount]);
  for (let below = byId.get(top.parent); below && !seen.has(below.mount); below = byId.get(below.parent)) {
    if (whole(below)) {
      throw new Error("the profile's volume is mounted at its folder more than once");
    }
    seen.add(below.mount);
  }
  return true;
}

/**
 * PLAIN, LOCKED or UNLOCKED, from the profile's files (NulavioVaultState) and then checked: "unlocked" only
 * when a volume is really mounted there (a record lying in the bare folder is not one), and "plain" only
 * when nothing of a container is beside it (a container without its key file is a protected profile that
 * cannot be read, and this throws). Whatever cannot be established throws: the caller does not start it.
 */
async function lockState(path) {
  const state = await profileLockState(path);
  if (state === PLAIN) {
    if (await IOUtils.exists(PathUtils.join(PathUtils.parent(path), `${PathUtils.filename(path)}.vault`))) {
      throw new Error("a container without its key file");
    }
    return PLAIN;
  }
  if (state !== UNLOCKED) {
    return state;
  }
  let open;
  try {
    open = await mounted(path);
  } catch (e) {
    // Whatever stopped it, its files said it is a protected profile: the error says so (#1096 review, round 2).
    throw Object.assign(new Error("its folder could not be checked", { cause: e }), { protected: true });
  }
  return open ? UNLOCKED : LOCKED;
}

/**
 * What is at `P.plaintext-migrating`: null when nothing is, "folder" for a real folder (not a link), "other" for
 * anything else, "unreadable" for an entry that cannot be looked up. A folder there is the profile's files set aside by
 * a protection that was started and not settled (storage.encrypt_existing). Its folder then reads as plain before
 * `P.vault` is written, as unlocked while the copy's volume stays mounted after a killed launcher (#1023), and as
 * unreadable before its key file is: none may be started as it reads. Anything else there is not a protection's: the
 * launcher refuses it ("staging-refused", #1032, #1069), and it is not handed to the helper. Read as the launcher reads
 * it, with lstat (`isSymlink()`, which reads the entry itself): a link that leads nowhere is an entry there too
 * ("other"), and only NS_ERROR_FILE_NOT_FOUND is nothing there. A look-up that fails otherwise (EIO, a FUSE mount
 * whose daemon is gone) is "unreadable": refused too, as the launcher refuses it (#1068 review, "storage-failed"), but
 * never said to be moved away, since it may be the protection's own folder.
 */
function staging(path) {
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
 * Whether an engine has the profile at `path` open now, from its lock: NulavioEngineLock's reading, the same as
 * NulavioProfiles' (its profile menus). A lock left by a crash, an engine that exited and was not reaped yet, and a
 * later process that got the crashed engine's PID are no engine (#1052).
 */
const running = engineOnProfile;

/**
 * With every profile behind a password the chooser is the only way in, so "ask at start-up" is not a choice
 * (NulavioProfiles keeps it on): the words to say instead of the checkbox's own, or null. By the same rule
 * as NulavioProfiles: no profile is known to be without a password, and at least one is known to have one.
 * A profile whose state could not be read is neither, so it does not make the checkbox a choice again.
 */
export function mustChoose(profiles, states) {
  const known = profiles.map(profile => states?.get(profile.id)?.protected);
  return !known.includes(false) && known.includes(true) ? t("must-choose") : null;
}

// -- the helper -------------------------------------------------------------------------------------

async function status(profile) {
  return helper({ op: "status", path: profile.path });
}

/**
 * id -> { protected, locked, label }, from each profile's files; one that could not be read is left out, except a
 * protected one whose mount table could not be read or has another file system, or another encrypted folder's volume,
 * at its folder (mounted): protected, its lock state unknown (locked null, no label), so it still keeps the start-up
 * checkbox from being a choice (mustChoose).
 */
export async function lockStates(profiles) {
  await loadWords().catch(e => console.error("Nulavio chooser: words", e)); // the cards are drawn either way
  const states = new Map();
  await Promise.all(
    profiles.map(async profile => {
      try {
        const state = await lockState(profile.path);
        states.set(profile.id, { protected: state !== PLAIN, locked: state === LOCKED, label: state === LOCKED ? t("locked") : null });
      } catch (e) {
        console.error("Nulavio chooser: lock state", e);
        if (e?.protected) {
          states.set(profile.id, { protected: true, locked: null, label: null });
        }
      }
    })
  );
  return states;
}

// -- the unlock step ------------------------------------------------------------------------------

function el(document, tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(props)) {
    if (name === "text") {
      node.textContent = value;
    } else if (name.startsWith("on")) {
      node.addEventListener(name.slice(2), value);
    } else if (value === true) {
      node.setAttribute(name, "");
    } else if (value !== false && value !== null && value !== undefined) {
      node.setAttribute(name, value);
    }
  }
  node.append(...children);
  return node;
}

function stylesheet(document) {
  if (!document.getElementById("nulavio-chooser-style")) {
    document.head.append(el(document, "link", { id: "nulavio-chooser-style", rel: "stylesheet", href: `${BASE}chooser/chooser.css` }));
  }
}

/**
 * The dialog for one locked profile; resolves true once it is unlocked, false when the person goes back, or the
 * helper's code when `unlock` was refused at the staging path (STAGING): the dialog is closed then, and its caller
 * shows that refusal's notice in its place (#1132).
 */
function unlockDialog(document, profile, state, texts) {
  stylesheet(document);
  const kinds = new Set((state.methods ?? []).map(m => m.method).filter(m => METHODS.includes(m)));
  const statusLine = el(document, "p", { class: "nulavio-unlock__status", id: "nulavio-unlock-status", role: "status", "aria-live": "polite" });
  const say = (text, level = "info") => {
    statusLine.textContent = text;
    statusLine.dataset.level = level;
  };
  const field = (id, label, attrs) =>
    el(document, "label", { class: "nulavio-unlock__field" }, [
      el(document, "span", { text: label }),
      el(document, "input", { id, required: true, maxlength: attrs.maxlength, "aria-describedby": "nulavio-unlock-status", ...attrs }),
    ]);

  const password = field("nulavio-unlock-password", t("password"), { type: "password", autocomplete: "current-password", maxlength: 1024 });
  const recovery = field("nulavio-unlock-recovery", t("recovery"), {
    type: "text",
    class: "nulavio-unlock__code",
    autocomplete: "off",
    autocapitalize: "characters",
    spellcheck: "false",
    maxlength: 64,
  });
  const passwordForm = el(document, "form", { id: "nulavio-unlock-password-form" }, [password]);
  const recoveryForm = el(document, "form", { id: "nulavio-unlock-recovery-form", hidden: true }, [recovery]);
  const avatar = el(document, "div", { class: "nulavio-unlock__avatar", "aria-hidden": "true" });
  profile
    .getAvatarURL(48)
    .then(url => {
      avatar.style.backgroundImage = `url(${url})`;
      avatar.style.fill = profile.theme.themeBg;
      avatar.style.stroke = profile.theme.themeFg;
    })
    .catch(() => null);

  const back = el(document, "button", { type: "button", id: "nulavio-unlock-cancel", text: t("cancel") });
  const submit = el(document, "button", { type: "submit", class: "primary", id: "nulavio-unlock-submit", text: t("unlock") });
  const alternatives = el(document, "div", { class: "nulavio-unlock__alternatives" });
  const dialog = el(document, "dialog", { class: "nulavio-unlock", id: "nulavio-unlock", "aria-labelledby": "nulavio-unlock-headline" }, [
    el(document, "div", { class: "nulavio-unlock__who" }, [avatar, el(document, "span", { class: "nulavio-unlock__name", text: profile.name })]),
    el(document, "h2", { id: "nulavio-unlock-headline", text: t("headline") }),
    el(document, "p", { class: "nulavio-unlock__explain", text: texts.explain }),
    passwordForm,
    recoveryForm,
    statusLine, // under the field it is about (the field's description)
    alternatives,
    el(document, "p", { class: "nulavio-unlock__hint", text: t("no-master-key") }),
    el(document, "div", { class: "nulavio-unlock__actions" }, [back, submit]),
  ]);
  submit.setAttribute("form", passwordForm.id);

  return new Promise(resolve => {
    let done = false;
    const finish = value => {
      if (done) {
        return;
      }
      done = true;
      for (const input of dialog.querySelectorAll("input")) {
        input.value = "";
      }
      dialog.close();
      dialog.remove();
      resolve(value);
    };
    const busy = on => {
      for (const control of dialog.querySelectorAll("input, button")) {
        control.disabled = on;
      }
    };
    const refused = input => {
      input.value = "";
      input.setAttribute("aria-invalid", "true");
      input.focus();
    };
    const showRecovery = show => {
      for (const input of dialog.querySelectorAll("input")) {
        input.removeAttribute("aria-invalid");
      }
      say("");
      recoveryForm.hidden = !show;
      passwordForm.hidden = show || !kinds.has("password");
      alternatives.hidden = show;
      submit.setAttribute("form", show ? recoveryForm.id : passwordForm.id);
      submit.textContent = t(show ? "unlock-recovery" : "unlock");
      submit.hidden = !show && !kinds.has("password");
      back.textContent = t(show && (kinds.has("password") || kinds.has("os-keyring")) ? "back" : "cancel");
      dialog.querySelector(show ? "#nulavio-unlock-recovery" : "#nulavio-unlock-password")?.focus();
    };
    // The step as it opens: the password, or this computer's login when there is no password, or the
    // recovery code when it is all that is left.
    const firstStep = () => {
      if (!kinds.has("password") && !kinds.has("os-keyring")) {
        showRecovery(true);
        say(t("recovery-required"), "warn");
        return;
      }
      showRecovery(false);
      if (!kinds.has("password")) {
        dialog.querySelector("#nulavio-unlock-keyring")?.focus();
      }
    };
    // Unlocked: open it, unless the unlock settled a recovery code replacement (#187), which is said first.
    const opened = answer => {
      const note = SETTLED[answer?.recovery_code];
      if (!note) {
        finish(true);
        return;
      }
      const unrecorded = answer.warning === "not-recorded" ? ` ${t("not-recorded")}` : "";
      for (const node of [passwordForm, recoveryForm, alternatives, back]) {
        node.hidden = true;
      }
      busy(false);
      submit.hidden = false;
      submit.removeAttribute("form");
      submit.type = "button";
      submit.textContent = texts.open;
      // The note can be read for as long as it takes, and the profile locks itself again when nothing opens
      // it for two minutes: it is opened only if it is still unlocked, and unlocked again only if it is locked. A lock
      // state that cannot be read (a mount table that cannot be read or fills its bound, another file system at the
      // folder: lockState) is not "locked" (#1099): said as an error, under beforeLaunch's headline for it, with no
      // step to unlock it again, and not started. The note stays after it: what it says of the replacement still holds,
      // and "unexpected" ("Nothing was changed") in its place would not say it. Locked again, the step to unlock it
      // is offered again with the note after its words (#1398), said once firstStep has set the step up (its own words
      // would clear the line): a replacement finished or undone is not noted again by the next unlock; one left
      // pending (unsettled, or unknown and not saved) is tried again by the next unlock from locked, with its own note.
      const open = async () => {
        let now;
        try {
          now = await lockState(profile.path);
        } catch (e) {
          console.error("Nulavio chooser: lock state", e);
        }
        if (now === UNLOCKED) {
          finish(true);
          return;
        }
        submit.removeEventListener("click", open);
        back.hidden = false;
        if (now !== LOCKED) {
          submit.hidden = true;
          back.textContent = t("back");
          dialog.querySelector("#nulavio-unlock-headline").textContent = t("unread-headline");
          say(`${t("open-unread")} ${t(note)}${unrecorded}`, "error");
          back.focus();
          return;
        }
        submit.type = "submit";
        firstStep();
        say(`${t("locked-again")} ${t(note)}${unrecorded}`, "warn");
      };
      submit.addEventListener("click", open);
      say(`${t(note)}${unrecorded}`, "warn");
      submit.focus();
    };
    const attempt = async (method, input = null) => {
      say(t("unlocking"), "progress");
      const request = { op: "unlock", path: profile.path, method };
      if (input) {
        request.secret = input.value;
      }
      busy(true);
      try {
        const answer = await helper(request);
        if (input) {
          input.value = "";
        }
        opened(answer);
      } catch (e) {
        busy(false);
        const code = e?.code ?? String(e?.message ?? e);
        if (code === "keyring-missing" || code === "keyring-unavailable") {
          say(t("keyring-unavailable"), "error");
          dialog.querySelector(kinds.has("password") ? "#nulavio-unlock-password" : "#nulavio-unlock-recovery")?.focus();
        } else if (code === "wrong-secret" || code === "wrong-key") {
          say(t(method === "recovery-code" ? "wrong-recovery" : "wrong-password"), "error");
          refused(input);
        } else if (code === "recovery-code-malformed") {
          say(t("recovery-malformed"), "error");
          input.setAttribute("aria-invalid", "true");
          input.focus();
        } else if (UNAVAILABLE.has(code)) {
          say(t("storage-missing"), "error");
        } else if (code.endsWith("-left-open")) {
          // Refused, and the clean-up left the volume mounted (#1570): said as left unlocked, not as unexpected. One notice
          // for every code, which names no check: after storage-failed none may have run (#1571 review).
          console.error("Nulavio chooser: unlock", e);
          say(t("left-open"), "error");
        } else if (STAGING.has(code)) {
          // Refused for what is at the staging path (written there while this step was up): no secret helps, so the
          // step closes and the notice that says what to do replaces it (#1132).
          console.error("Nulavio chooser: unlock", e);
          finish(code);
        } else {
          console.error("Nulavio chooser: unlock", e);
          say(t("unexpected"), "error");
        }
      }
    };

    passwordForm.addEventListener("submit", event => {
      event.preventDefault();
      attempt("password", dialog.querySelector("#nulavio-unlock-password"));
    });
    recoveryForm.addEventListener("submit", event => {
      event.preventDefault();
      attempt("recovery-code", dialog.querySelector("#nulavio-unlock-recovery"));
    });
    for (const input of dialog.querySelectorAll("input")) {
      input.addEventListener("input", () => {
        input.removeAttribute("aria-invalid");
        if (statusLine.dataset.level === "error") {
          say("");
        }
      });
    }
    back.addEventListener("click", () => {
      if (!recoveryForm.hidden && (kinds.has("password") || kinds.has("os-keyring"))) {
        showRecovery(false);
      } else {
        finish(false);
      }
    });
    dialog.addEventListener("cancel", event => {
      event.preventDefault(); // Escape: the same as the button, never in the middle of an unlock
      if (!back.disabled) {
        finish(false);
      }
    });
    if (kinds.has("os-keyring")) {
      alternatives.append(el(document, "button", { type: "button", id: "nulavio-unlock-keyring", text: t("use-keyring"), onclick: () => attempt("os-keyring") }));
    }
    if (kinds.has("recovery-code") && (kinds.has("password") || kinds.has("os-keyring"))) {
      alternatives.append(el(document, "button", { type: "button", id: "nulavio-unlock-use-recovery", class: "ghost-button text-link", text: t("use-recovery"), onclick: () => showRecovery(true) }));
    }

    document.body.append(dialog);
    dialog.showModal();
    firstStep();
  });
}

/**
 * A step that only says something (the Vault is missing, the profile is gone) and goes back. `path`: the text names a
 * path, drawn with every space it has and broken anywhere when it is longer than a line (#1121 review, round 2).
 * The text is the dialog's accessible description (#1146): it is there before the dialog opens, so its live region
 * announces nothing, and focus goes to "Back". Its id is not the unlock step's status line's, though only one of the
 * two dialogs is ever open.
 */
function noticeDialog(document, headline, text, { path = false, actions = [] } = {}) {
  stylesheet(document);
  const close = el(document, "button", { type: "button", class: "primary", id: "nulavio-unlock-cancel", text: t("back") });
  const dialog = el(document, "dialog", {
    class: "nulavio-unlock",
    id: "nulavio-unlock",
    "aria-labelledby": "nulavio-unlock-headline",
    "aria-describedby": "nulavio-unlock-notice",
  }, [
    el(document, "h2", { id: "nulavio-unlock-headline", text: headline }),
    el(document, "p", {
      class: path ? "nulavio-unlock__status nulavio-unlock__path" : "nulavio-unlock__status",
      id: "nulavio-unlock-notice",
      role: "status",
      "data-level": "error",
      text,
    }),
    el(document, "div", { class: "nulavio-unlock__actions" }, [close, ...actions]),
  ]);
  return new Promise(resolve => {
    const finish = () => {
      dialog.close();
      dialog.remove();
      resolve(false);
    };
    close.addEventListener("click", finish);
    dialog.addEventListener("cancel", event => {
      event.preventDefault();
      finish();
    });
    document.body.append(dialog);
    dialog.showModal();
    close.focus();
  });
}

// What the launcher's printable() (vault/core.py) writes out, str.isprintable() being false: every character in the
// Unicode categories Other (Cc, Cf, Cs, Co, Cn) and Separator (Zs, Zl, Zp) but the ASCII space. That is the C0 and C1
// controls, the line feed, U+0085, U+2028 and U+2029, the bidi controls (#1164), zero-width and other format characters
// (U+200B, U+00AD, U+FEFF, U+E0001), the other spaces (U+00A0, U+3000), surrogates, private-use and unassigned code
// points; and a backslash, which is doubled. With the `u` flag a code point beyond U+FFFF is one match, and a lone
// surrogate is matched as Cs. Unassigned (Cn) follows the Unicode version of the engine that runs it.
const UNPRINTABLE = /\\|(?! )[\p{C}\p{Z}]/gu;

/**
 * A path as a notice shows it, on one line and in printable characters only (#1164, #1310): each character that is not
 * printable written as `\u202e`, `\u000a` and the like, one beyond U+FFFF as `\u{e0001}`, and a backslash doubled, so
 * that the text `\u202e` in a folder's name reads `\\u202e`, never as the control. Drawn as it is, a bidi control in
 * the profile's parent folder (NULAVIO_HOME, XDG_DATA_HOME) draws the rest of the path, the entry's own name too, in
 * another order; a line feed, U+0085, U+2028 or U+2029 breaks the line, and a paragraph separator (a line feed,
 * U+0085, U+2029: lib/names.js) also ends Fluent's isolate early; a zero-width or other format character is not
 * seen at all. A person who looks for what they read would look for another name. Written out, as the launcher's vault lines write one in a name (printable()), never
 * removed: the path stays that path. Done to the value, before Fluent puts it into the sentence: Fluent's own
 * isolation of the placeable (U+2068 ... U+2069) is kept, and only the path's characters are written out.
 */
function visiblePath(path) {
  return String(path).replace(UNPRINTABLE, char => {
    if (char === "\\") {
      return "\\\\";
    }
    const code = char.codePointAt(0).toString(16);
    return code.length > 4 ? `\\u{${code}}` : `\\u${code.padStart(4, "0")}`;
  });
}

/**
 * The notice for an entry at `P.plaintext-migrating` that is not a protection's (#1069): which entry, and the steps
 * `nulavio run` gives for one no interrupted protection left (unmount first, then move it away and keep it, #1163). Or,
 * with `kind` "staging-unproven" (#1181), a folder whose records match this profile's protection beside a protected
 * copy that cannot be shown to be complete: keep both. Or, with `kind` "profile-folder-refused" (#1192), a folder there
 * beside a profile's folder that is a file, a link or another user's: that folder named too (`folder`, written out as
 * the entry is), and nothing to move. Or, with `kind` "staging-mounted-inside" (#1493), a folder there with a file system
 * mounted at a folder inside it, which may be the protection's own: nothing to move, the mount included, as `nulavio run`
 * says it. Every notice is given both paths; each uses the ones its words name.
 */
async function stagingRefused(document, profile, kind = "staging-refused") {
  const entry = PathUtils.join(PathUtils.parent(profile.path), `${PathUtils.filename(profile.path)}.plaintext-migrating`);
  const text = await l10n.formatValue(`nulavio-chooser-${kind}`, { entry: visiblePath(entry), folder: visiblePath(profile.path) });
  return noticeDialog(document, t(`${kind}-headline`), text, {
    path: true,
    actions: recoveryGuide(document, t("copy-guide"), t("guide-copied"), t("guide-copy-failed")),
  });
}

/**
 * Whether this is the chooser a plain start shows (the engine's startup dialog, given its return block as its first
 * argument, as profile-selector.mjs's isStartupUI reads it): the engine then starts the profile chosen itself, once the
 * window closes, with nothing of the Shell in between.
 */
function atStartup(document) {
  const block = globalThis.Ci?.nsIDialogParamBlock;
  return Boolean(block) && document.defaultView?.arguments?.[0] instanceof block;
}

/**
 * Before the engine starts on a profile read as unlocked (#1108): the Vault's tools hold it (NulavioVault's
 * holdForStart, under the profile's state lock) until that engine has it, so its auto-lock watcher, whose grace period
 * may end in that moment, does not unmount it under the starting engine, which would find the bare, read-only folder.
 * true once held, when the tools are not there (an unlocked profile never needed them to start), and from a running
 * profile's chooser, whose launch is held by the Shell's own check (atStartup). LOCKED when its
 * volume is gone by now: the caller asks for it as for a locked profile. Otherwise nothing is started, and a notice
 * says why (false): another change to the profile in progress ("hold-busy"), the tools not answering ("helper-failed":
 * they are there, since without them the profile starts unheld, so not the "missing" words, #1464), a file system
 * mounted inside the staged folder, which the hold meets as it settles the profile ("staging-mounted-inside": the notice
 * that names that folder, as for the same refusal met by `status`, #1493, #1532), or anything else.
 */
async function hold(document, profile) {
  if (!atStartup(document)) {
    // Opened from a running profile, the chooser hands the launch to the engine's launchInstance, which the Shell's
    // profile menus guard (NulavioProfiles' #launchChecked): that check holds the profile itself, just before it starts
    // the engine, and a hold here, kept until an engine has the profile, would keep that one from the lock.
    return true;
  }
  try {
    await holdForStart(profile.path);
    return true;
  } catch (e) {
    if (e?.code === "locked") {
      console.error("Nulavio chooser: locked before its start", e);
      return LOCKED;
    }
    console.error("Nulavio chooser: hold", e);
    await loadWords();
    if (e?.code === "hold-busy") {
      return await noticeDialog(document, t("busy-headline"), t("busy"));
    }
    if (e?.code === "helper-failed") {
      return await noticeDialog(document, t("helper-failed-headline"), t("helper-failed"));
    }
    if (e?.code === "staging-mounted-inside") {
      return await stagingRefused(document, profile, e.code);
    }
    if (UNAVAILABLE.has(e?.code ?? "")) {
      return await noticeDialog(document, t("unavailable-headline"), t("storage-missing"));
    }
    return await noticeDialog(document, t("unread-headline"), t("unexpected"));
  }
}

/**
 * hold() for a profile this window has just seen unlocked (its unlock step, or the helper's `status`): its volume gone
 * by now, it is said to have locked again, and the person chooses it again to unlock it.
 */
async function heldOrSaid(document, profile) {
  const held = await hold(document, profile);
  if (held !== LOCKED) {
    return held;
  }
  await loadWords();
  return await noticeDialog(document, t("headline"), t("locked-again"));
}

// One launch is asked about at a time in a chooser window: a second activation while the first is still
// reading the profile's state, or while its unlock step is up, does nothing.
const asking = new WeakSet();

/** Whether `profile` may be launched now: asks for its secret first when it is a locked protected profile. */
export async function beforeLaunch(document, profile) {
  if (asking.has(document)) {
    return false;
  }
  asking.add(document);
  try {
    if (NulavioAgentNetwork.driven()) {
      // An agent drives this engine: no profile is started or unlocked from here, whatever its lock state.
      console.error("Nulavio chooser: launch agent-window");
      await loadWords();
      return await noticeDialog(document, t("agent-headline"), t("agent-window"));
    }
    let staged;
    try {
      // Before the lock state: a protection that finishes while that is read is still seen as one (#1028 review).
      staged = staging(profile.path);
    } catch (e) {
      console.error("Nulavio chooser: lock state", e);
      await loadWords();
      return await noticeDialog(document, t("unread-headline"), t("unexpected"));
    }
    if (staged && (await running(profile.path)) && (await profileLockState(profile.path).catch(() => null)) !== UNLOCKED) {
      // Already open (the Shell's profile menus started it, say): reused as on main, never settled here. The helper's
      // undo would unmount and delete P under that engine and lose what the session wrote; the launcher refuses it then
      // too (#1033). The same reading as the Shell's own profile menus (NulavioProfiles' #settled). Not atomic with the
      // launch: it covers a profile that is open now. Except when it reads as unlocked: P is then the copy's volume, and
      // its lock may be a crashed engine's, copied in, whose PID another process got (#1052). Read as locked on main,
      // it went to the helper, which tells an engine from a reused PID: it still does (#1096 review, round 3). Kept with
      // NulavioEngineLock (#1052): it still takes for the engine what it cannot tell apart, and the launcher, under the
      // protection's lock, tells more (a file's identity); a wrong reuse here starts the engine on the unfinished
      // copy, while the helper only refuses (`in-use`) an open one.
      staged = null;
    }
    if (staged) {
      // A protection left unsettled beside it (#1023): the helper's `status` settles it first (the launcher's
      // recover_interrupted: undone, or finished) or refuses, as the launcher's own commands do. Never started meanwhile.
      await loadWords();
      if (staged === "other") {
        return await stagingRefused(document, profile); // not the helper's to undo: said which entry, to move away
      }
      if (staged !== "folder") {
        return await noticeDialog(document, t("migrating-headline"), t("migrating")); // not the helper's to undo
      }
      try {
        await status(profile);
      } catch (e) {
        console.error("Nulavio chooser: interrupted protection", e);
        if (UNAVAILABLE.has(e?.code ?? "")) {
          return await noticeDialog(document, t("unavailable-headline"), t("storage-missing"));
        }
        if (STAGING.has(e?.code)) {
          // "staging-refused": a folder of another user's, a mount (#1069), or one beside a P with files (#1131);
          // "staging-unproven": this profile's, beside an unproven protected copy (#1181); "profile-folder-refused": P
          // is a file, a link or another user's, and is named (#1192); "staging-mounted-inside": a folder with a file
          // system mounted inside it, which may be the protection's own (#991, #1493).
          return await stagingRefused(document, profile, e.code);
        }
        // It could not be settled (another file system at P, say).
        return await noticeDialog(document, t("migrating-headline"), t("migrating"));
      }
      let still;
      try {
        still = staging(profile.path);
      } catch {
        still = "other";
      }
      if (still) {
        // Still there after `status`: a protection is running now (its lock was held), or it was left as it was.
        // Started now, the engine would run on a folder or a half-copied volume that the protection is still to change.
        return await noticeDialog(document, t("migrating-headline"), t("migrating"));
      }
      // Settled: read now, as any profile (undone, it is plain; finished, it is locked and asked for below).
    }
    let state;
    try {
      state = await lockState(profile.path); // now, not as it was when the window opened
    } catch (e) {
      // Whether it is protected could not be read: not started, since it may be a locked one.
      console.error("Nulavio chooser: lock state", e);
      await loadWords();
      return await noticeDialog(document, t("unread-headline"), t("unexpected"));
    }
    if (state === PLAIN) {
      return true; // no password: nothing to ask, and nothing needed from the Vault's tools
    }
    if (state === UNLOCKED) {
      // Already unlocked: held until the engine has it (#1108), or, its volume gone meanwhile, asked for as locked.
      const held = await hold(document, profile);
      if (held !== LOCKED) {
        return held;
      }
    }
    await loadWords();
    let answer;
    try {
      answer = await status(profile);
    } catch (e) {
      // A protected profile cannot be opened without the tools, or without its key file being read: said,
      // never started on its locked folder.
      const code = e?.code ?? "";
      if (UNAVAILABLE.has(code)) {
        return await noticeDialog(document, t("unavailable-headline"), t("storage-missing"));
      }
      if (STAGING.has(code)) {
        // An entry at the staging path that came after the chooser's look above (a restore writing it meanwhile): the
        // same notice as for one it saw itself, never "unexpected" (#1132).
        return await stagingRefused(document, profile, code);
      }
      return await noticeDialog(document, t(code === "not-found" ? "gone-headline" : "unread-headline"), t(code === "not-found" ? "gone" : "unexpected"));
    }
    if (answer.other_mount) {
      // Another file system at its folder (SSHFS, a bind mount), alone or over the volume (#984): the helper's `unlock`
      // would check the secret and then refuse to mount, so none is asked for, and nothing is started (#1107).
      console.error("Nulavio chooser: launch other-mount");
      const text = await l10n.formatValue("nulavio-chooser-other-mount", { folder: visiblePath(profile.path) });
      return await noticeDialog(document, t("other-mount-headline"), text, { path: true });
    }
    if (!answer.encrypted || !answer.locked) {
      // The tools see it otherwise than its files did a moment ago (it was unlocked meanwhile, or asking
      // them undid an interrupted protection): read again, and start it only if it is not locked now.
      const now = await lockState(profile.path).catch(() => LOCKED);
      if (now === PLAIN) {
        return true;
      }
      if (now === UNLOCKED) {
        return await heldOrSaid(document, profile);
      }
      return await noticeDialog(document, t("unread-headline"), t("unexpected"));
    }
    const { methods } = answer;
    const texts = { explain: await named("explain", profile), open: await named("open", profile) };
    const unlocked = await unlockDialog(document, profile, { methods }, texts);
    // The unlock was refused at the staging path: its dialog is closed, and the notice takes its place (#1132).
    if (STAGING.has(unlocked)) {
      return await stagingRefused(document, profile, unlocked);
    }
    // Unlocked here: held until the engine has it too (#1108).
    return unlocked === true ? await heldOrSaid(document, profile) : unlocked;
  } finally {
    asking.delete(document);
  }
}
