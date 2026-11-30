// Runs the chooser's check before a launch (beforeLaunch, in browser/shell/chooser/chooser.mjs, which engine patch
// 0011 calls before every launch from about:profilemanager) against stand-ins for the engine, the Vault helper, the
// profile's lock state, the agent's environment and the chooser's document, and prints, as JSON, what each case did:
// what beforeLaunch answered, which dialog it showed, whether the profile's lock state was read and what the Vault
// helper was asked. A profile can have an interrupted protection's staged files beside it (#1023), and the helper's
// `status` then settles it (the launcher's recover_interrupted), leaves it (a protection still running), or refuses.
// Used by tests/unit/test_profiles_launch.py; the real chooser is exercised by
// tests/integration/test_profile_chooser.py.
//
//     node tests/lib/chooser_launch_driver.mjs <chooser.mjs>

import { pathToFileURL } from "node:url";

// files: path -> "folder", "file" or "link" (a link to a folder), and "/proc/<pid>" for a process that is there.
// targets: a link's path -> what it points to (the engine's lock, "<ip>:+<pid>"). onRead: run once, just after the
// mount table is read. filler: how many bytes of other mounts come before the profile's in the mount table. at: the
// file system types mounted at the profile's folder, in the table's order (the last one is the one seen there); null for
// a gocryptfs volume while the profile's files read as unlocked, and nothing otherwise. twin: the types mounted at the
// profile's path with its U+FFFD written as the byte 0xFF, which is not UTF-8 (another folder). unreadable: the mount
// table's read fails.
const state = {
  driven: false,
  lock: "plain",
  reads: 0,
  helper: [],
  dialogs: [],
  logged: [],
  files: new Map(),
  targets: new Map(),
  settle: null,
  onRead: null,
  filler: 0,
  at: null,
  twin: [],
  unreadable: false,
};

// -- a document just large enough for the chooser's dialogs ------------------------------------------------------

class Node {
  constructor(tag) {
    this.tagName = tag;
    this.attributes = new Map();
    this.children = [];
    this.listeners = new Map();
    this.dataset = {};
    this.style = {};
    this.textContent = "";
    this.value = "";
    this.disabled = false;
    this.parent = null;
  }
  get id() {
    return this.attributes.get("id") ?? "";
  }
  get hidden() {
    return this.attributes.has("hidden");
  }
  set hidden(on) {
    if (on) {
      this.attributes.set("hidden", "");
    } else {
      this.attributes.delete("hidden");
    }
  }
  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }
  getAttribute(name) {
    return this.attributes.get(name) ?? null;
  }
  removeAttribute(name) {
    this.attributes.delete(name);
  }
  append(...nodes) {
    for (const node of nodes) {
      if (node instanceof Node) {
        node.parent = this;
        this.children.push(node);
      }
    }
  }
  addEventListener(type, listener) {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }
  removeEventListener(type, listener) {
    this.listeners.set(type, (this.listeners.get(type) ?? []).filter(l => l !== listener));
  }
  click() {
    for (const listener of this.listeners.get("click") ?? []) {
      listener({ preventDefault() {} });
    }
  }
  *all() {
    for (const child of this.children) {
      yield child;
      yield* child.all();
    }
  }
  matches(selector) {
    return selector.split(",").some(one => {
      const s = one.trim();
      return s.startsWith("#") ? this.id === s.slice(1) : this.tagName === s;
    });
  }
  querySelector(selector) {
    return [...this.all()].find(node => node.matches(selector)) ?? null;
  }
  querySelectorAll(selector) {
    return [...this.all()].filter(node => node.matches(selector));
  }
  getElementById(id) {
    return this.querySelector(`#${id}`);
  }
  showModal() {
    this.open = true;
  }
  close() {
    this.open = false;
  }
  remove() {
    if (this.parent) {
      this.parent.children = this.parent.children.filter(node => node !== this);
    }
  }
  focus() {}
}

function makeDocument() {
  const document = new Node("#document");
  document.head = new Node("head");
  document.body = new Node("body");
  document.append(document.head, document.body);
  document.createElement = tag => new Node(tag);
  // A dialog shown: recorded, then its cancel button pressed (the person goes back), so beforeLaunch can answer.
  const append = document.body.append.bind(document.body);
  document.body.append = (...nodes) => {
    append(...nodes);
    for (const dialog of nodes) {
      state.dialogs.push({
        headline: dialog.querySelector("h2")?.textContent ?? null,
        password: Boolean(dialog.querySelector("#nulavio-unlock-password")),
      });
      setTimeout(() => dialog.querySelector("#nulavio-unlock-cancel")?.click(), 0);
    }
  };
  return document;
}

// -- stand-ins for what the engine and the Shell's modules give the chooser ---------------------------------------

const modules = {
  "resource://builtin-addons/nulavio-shell/modules/NulavioVault.sys.mjs": {
    helper: async request => {
      state.helper.push(request.op);
      if (request.op === "status" && state.settle) {
        const settle = state.settle;
        state.settle = null; // once: a later `status` sees the profile as it is then
        return settle();
      }
      if (request.op === "status") {
        return { encrypted: true, locked: true, methods: [{ method: "password" }, { method: "recovery-code" }] };
      }
      throw Object.assign(new Error("not here"), { code: "helper-failed" });
    },
  },
  "resource://builtin-addons/nulavio-shell/modules/NulavioVaultState.sys.mjs": {
    PLAIN: "plain",
    LOCKED: "locked",
    UNLOCKED: "unlocked",
    profileLockState: async () => {
      state.reads += 1;
      return state.lock;
    },
  },
  "resource://builtin-addons/nulavio-shell/modules/NulavioAgentNetwork.sys.mjs": {
    NulavioAgentNetwork: { driven: () => state.driven },
  },
};

globalThis.ChromeUtils = {
  importESModule(url) {
    if (!(url in modules)) {
      throw new Error(`no stand-in for ${url}`);
    }
    return modules[url];
  },
};
globalThis.L10nRegistry = { getInstance: () => ({ hasSource: () => true, registerSources() {} }) };
globalThis.L10nFileSource = class {};
globalThis.Localization = class {
  async formatValues(ids) {
    return ids.map(({ id }) => id);
  }
  async formatValue(id) {
    return id;
  }
};
globalThis.IOUtils = {
  exists: async path => state.files.has(path),
  // The mount table, as bytes: a volume at the profile's folder while its state is "unlocked", after `filler` bytes of
  // other mounts. /proc's files stat as empty, as in the engine: read without maxBytes, nothing comes back (#1080);
  // with it, up to that many bytes.
  read: async (path, { maxBytes } = {}) => {
    if (path !== "/proc/self/mountinfo") {
      throw new Error(`no stand-in for ${path}`);
    }
    if (state.unreadable) {
      throw new Error("Could not open the file at /proc/self/mountinfo"); // as the engine's rejection, with no flag
    }
    const line = "37 25 0:41 / /mnt/other rw - tmpfs tmpfs rw\n";
    const other = line.repeat(Math.ceil(state.filler / line.length));
    const at = state.at ?? (state.lock === "unlocked" ? ["fuse.gocryptfs"] : []);
    // The mount point escaped as the kernel writes it (show_path: a space, tab, newline or backslash as \ooo).
    const point = profile.path.replace(/[ \t\n\\]/g, c => `\\${c.charCodeAt(0).toString(8).padStart(3, "0")}`);
    const rows = (kinds, from) => kinds.map((kind, i) => `${from + i} ${i ? from - 1 + i : 25} 0:${from + 4 + i} / ${point} rw - ${kind} /x rw\n`);
    const twin = rows(state.twin, 60).flatMap(row => row.split("\uFFFD").flatMap((part, i) => [...(i ? [0xff] : []), ...new TextEncoder().encode(part)]));
    const head = new TextEncoder().encode(other + rows(at, 36).join(""));
    const table = new Uint8Array(head.length + twin.length);
    table.set(head);
    table.set(twin, head.length);
    const after = state.onRead;
    state.onRead = null;
    after?.();
    return table.slice(0, maxBytes ?? 0);
  },
  readUTF8: async path => {
    if (path.startsWith("/proc/")) {
      return ""; // its size, as stat gives it: nothing
    }
    throw new Error(`no stand-in for ${path}`);
  },
};
globalThis.Ci = { nsIFile: {} };
globalThis.Cr = { NS_ERROR_FILE_NOT_FOUND: 0x80520012 };
globalThis.Cc = {
  "@mozilla.org/file/local;1": {
    createInstance: () => ({
      initWithPath(path) {
        this.path = path;
      },
      normalize() {},
      // As the engine's nsLocalFileUnix: exists() is access(F_OK), which follows a link (one that leads nowhere is
      // not found); isSymlink() is lstat, which reads the link itself and throws when nothing is there.
      // "unreadable": an entry whose look-up fails otherwise (EIO, a FUSE mount whose daemon is gone), access(F_OK) and
      // lstat alike.
      exists() {
        return state.files.has(this.path) && !["dangling", "unreadable"].includes(state.files.get(this.path));
      },
      isSymlink() {
        if (!state.files.has(this.path)) {
          throw Object.assign(new Error("NS_ERROR_FILE_NOT_FOUND"), { result: 0x80520012 });
        }
        if (state.files.get(this.path) === "unreadable") {
          throw Object.assign(new Error("NS_ERROR_FAILURE"), { result: 0x80004005 });
        }
        return ["link", "dangling"].includes(state.files.get(this.path));
      },
      isDirectory() {
        return ["folder", "link"].includes(state.files.get(this.path));
      },
      get target() {
        return state.targets.get(this.path) ?? "";
      },
    }),
  },
};
globalThis.PathUtils = {
  join: (...parts) => parts.join("/"),
  parent: path => path.split("/").slice(0, -1).join("/"),
  filename: path => path.split("/").pop(),
};
console.error = (...args) => {
  state.logged.push(args.map(a => a?.code ?? String(a)).join(" "));
};

const { beforeLaunch, lockStates, mustChoose } = await import(pathToFileURL(process.argv[2]).href);

const PATH = "/profiles/other";
const profile = {
  id: "other",
  name: "Other",
  path: PATH,
  theme: {},
  getAvatarURL: async () => "chrome://avatar",
};

/** Beside the profile's folder, wherever that is in the case (#1096 review, round 3). */
const staging = () => `${profile.path}.plaintext-migrating`;

/** The cards of a group whose one profile is this one (lockStates), and what the chooser says of its checkbox. */
async function cards({ lock = "plain", filler = 0, at = null, unreadable = false } = {}) {
  Object.assign(state, { driven: false, lock, reads: 0, helper: [], dialogs: [], logged: [], settle: null, onRead: null, filler, at, twin: [], unreadable });
  profile.path = PATH;
  state.files = new Map();
  state.targets = new Map();
  const states = await lockStates([profile]);
  return { states: Object.fromEntries(states), mustChoose: mustChoose([profile], states), reads: state.reads, logged: state.logged };
}

/** One launch from the chooser, in the given conditions. */
// engine: "running" when an engine has the profile open (its lock names a process that is there), "gone" when the
// lock was left by a crash (it names a process that is not).
// path: the profile's folder, when not the usual one; twin and unreadable as in `state`.
async function launch({ driven = false, lock = "plain", staged = false, settle = null, onRead = null, keyless = false, engine = null, filler = 0, at = null, path = PATH, twin = [], unreadable = false } = {}) {
  Object.assign(state, { driven, lock, reads: 0, helper: [], dialogs: [], logged: [], settle, onRead, filler, at, twin, unreadable });
  profile.path = path;
  state.files = new Map(staged ? [[staging(), staged === true ? "folder" : staged]] : []);
  state.targets = new Map();
  if (keyless) {
    state.files.set(`${profile.path}.vault`, "folder"); // P.vault made, its key file not written yet
  }
  if (engine) {
    state.files.set(`${profile.path}/lock`, "link");
    state.targets.set(`${profile.path}/lock`, "127.0.1.1:+4242");
    if (engine === "running") {
      state.files.set("/proc/4242", "folder");
    }
  }
  const answer = await beforeLaunch(makeDocument(), profile);
  return { answer, reads: state.reads, helper: state.helper, dialogs: state.dialogs, logged: state.logged, staged: state.files.has(staging()) };
}

// What the launcher's `status` does with a staged protection: undone (the files back at P, nothing mounted, no
// P.vault), or left as it is (another run holds the protection's lock), or refused (another file system at P).
const undone = () => {
  state.files.delete(staging());
  state.files.delete(`${profile.path}.vault`);
  state.lock = "plain";
  return { encrypted: false };
};
// Finished while `status` ran (the protection's own run, once its lock was free): staging removed, the volume
// unmounted, so the profile is locked now; the answer was read before that, with the volume still mounted.
const finishedMeanwhile = () => {
  state.files.delete(staging());
  state.lock = "locked";
  return { encrypted: true, locked: false, methods: [] };
};
// Finished while the lock state was read: the volume unmounted and staging removed just after the mount table's read.
const finishOnRead = () => {
  state.files.delete(staging());
  state.lock = "locked";
};
const running = () => ({ encrypted: state.lock !== "plain", locked: state.lock === "locked", methods: [] });
const refused = () => {
  throw Object.assign(new Error("another file system is mounted at the profile's folder"), { code: "storage-failed" });
};
// Refused because an engine has the profile open: its lock names a live process that is an engine (#1033).
const inUse = () => {
  throw Object.assign(new Error("an engine has the profile open"), { code: "in-use" });
};
const missing = () => {
  throw Object.assign(new Error("no tools"), { code: "storage-unavailable" });
};
// Refused because what is at the staging path is no protection's although the chooser reads a folder there: another
// user's, or a file system mounted there (#1069).
const notAProtections = () => {
  throw Object.assign(new Error("a mounted file system is where its files were set aside"), { code: "staging-refused" });
};

const cases = {
  plain: () => launch(),
  locked: () => launch({ lock: "locked" }),
  agent_plain: () => launch({ driven: true }),
  agent_locked: () => launch({ driven: true, lock: "locked" }),
  unlocked: () => launch({ lock: "unlocked" }),
  // A busy mount table (#1080): read up to its bound, the profile's volume is found; past it, the state is not known.
  unlocked_busy_table: () => launch({ lock: "unlocked", filler: 1024 * 1024 }),
  unlocked_table_past_bound: () => launch({ lock: "unlocked", filler: 4 * 1024 * 1024 }),
  // Another file system at the profile's folder (SSHFS, a bind mount), with a copy of the volume's record in it: alone,
  // over the volume or under it. Never the profile's open volume, as the launcher's mount_kinds has it (#1096 review).
  unlocked_foreign: () => launch({ lock: "unlocked", at: ["fuse.sshfs"] }),
  unlocked_foreign_over_volume: () => launch({ lock: "unlocked", at: ["fuse.gocryptfs", "fuse.sshfs"] }),
  unlocked_foreign_under_volume: () => launch({ lock: "unlocked", at: ["fuse.sshfs", "fuse.gocryptfs"] }),
  // Two gocryptfs volumes at the folder, one over the other: open, as the launcher's mount_kinds and `status` have it
  // (#1096 review, round 3). Only the helper's undo of an interrupted protection asks for one volume alone.
  unlocked_two_volumes: () => launch({ lock: "unlocked", at: ["fuse.gocryptfs", "fuse.gocryptfs"] }),
  // A folder whose name has a space: the mount table escapes it (\040), and the chooser reads it back (round 3).
  unlocked_spaced: () => launch({ lock: "unlocked", path: "/profiles/my other" }),
  staged_spaced_refused: () => launch({ staged: true, settle: refused, path: "/profiles/my other" }),
  // The cards: a protected profile whose mount table cannot be read, or has another file system at its folder, is
  // still a protected one, without a lock on its card (#1096 review).
  cards_unlocked: () => cards({ lock: "unlocked" }),
  cards_table_past_bound: () => cards({ lock: "unlocked", filler: 4 * 1024 * 1024 }),
  cards_foreign: () => cards({ lock: "unlocked", at: ["fuse.sshfs"] }),
  // The mount table's read fails (the engine's rejection, with no word of the profile): still a protected one (round 2).
  unlocked_table_unreadable: () => launch({ lock: "unlocked", unreadable: true }),
  cards_table_unreadable: () => cards({ lock: "unlocked", unreadable: true }),
  // A folder whose name holds U+FFFD, beside one whose name has the byte 0xFF there, which is not UTF-8: a replacing
  // decoder reads both names alike. Compared byte for byte, as the launcher does (os.fsdecode), neither is the other
  // (round 2): a tmpfs at the other one is no foreign mount at P, and a volume there is not P's open volume.
  unlocked_twin_other: () => launch({ lock: "unlocked", path: "/profiles/caf\uFFFD", twin: ["tmpfs"] }),
  unlocked_twin_volume: () => launch({ lock: "unlocked", path: "/profiles/caf\uFFFD", at: [], twin: ["fuse.gocryptfs"] }),
  // #1023, window 1: stopped before P.vault was written, the profile reads as plain.
  staged_plain_undone: () => launch({ staged: true, settle: undone }),
  // #1023, window 2: a launcher killed during the copy, the volume still mounted at P, the profile reads as unlocked.
  staged_unlocked_undone: () => launch({ lock: "unlocked", staged: true, settle: undone }),
  staged_plain_running: () => launch({ staged: true, settle: running }),
  staged_unlocked_running: () => launch({ lock: "unlocked", staged: true, settle: running }),
  staged_plain_refused: () => launch({ staged: true, settle: refused }),
  staged_unlocked_refused: () => launch({ lock: "unlocked", staged: true, settle: refused }),
  staged_tools_missing: () => launch({ staged: true, settle: missing }),
  // Stopped after P.vault was made and before its key file was written: the lock state cannot be read (#1028 review).
  staged_keyless_undone: () => launch({ staged: true, keyless: true, settle: undone }),
  // The protection finishes while the chooser looks (#1028 review): never started on the locked folder it leaves.
  staged_unlocked_finished_on_read: () => launch({ lock: "unlocked", staged: true, settle: running, onRead: finishOnRead }),
  staged_unlocked_finished_meanwhile: () => launch({ lock: "unlocked", staged: true, settle: finishedMeanwhile }),
  // Not a folder at P.plaintext-migrating: not a protection's, and not handed to the helper's undo (#1028 review).
  staged_file: () => launch({ staged: "file" }),
  staged_link: () => launch({ staged: "link" }),
  // A link that leads nowhere is an entry there too, read with lstat as the launcher reads it (#1032).
  staged_dangling: () => launch({ staged: "dangling" }),
  // An entry whose look-up fails (EIO): refused, as the launcher refuses it, never taken for nothing (#1068 review).
  staged_unreadable: () => launch({ staged: "unreadable" }),
  // A folder there that the helper refuses as no protection's (another user's, a mount): said as the others (#1069).
  staged_folder_not_a_protections: () => launch({ staged: true, settle: notAProtections }),
  // Already open (the Shell's menus started it, #1033): reused as on main, and the helper's undo never runs under its
  // engine (#1028 review, round 2). A lock left by a crash is no engine: that profile is settled as any.
  staged_plain_open: () => launch({ staged: true, settle: undone, engine: "running" }),
  // Read as unlocked beside staging, with a lock that names a live process: the copy's volume, which only the helper
  // can tell apart (round 3). It refuses while that process is an engine, and undoes it when the PID went to another.
  staged_unlocked_open: () => launch({ lock: "unlocked", staged: true, settle: inUse, engine: "running" }),
  staged_unlocked_reused_pid: () => launch({ lock: "unlocked", staged: true, settle: undone, engine: "running" }),
  staged_plain_stale_lock: () => launch({ staged: true, settle: undone, engine: "gone" }),
  // Read as locked with an engine's lock (a stale pid reused, say): read as on main, so `status` and the unlock step.
  staged_locked_open: () => launch({ lock: "locked", staged: true, engine: "running" }),
  // A file at the staging path beside a running profile: reused as on main, never handed to the helper.
  staged_file_open: () => launch({ staged: "file", engine: "running" }),
  staged_unreadable_open: () => launch({ staged: "unreadable", engine: "running" }),
};

const results = {};
for (const [name, run] of Object.entries(cases)) {
  results[name] = await run();
}
process.stdout.write(JSON.stringify(results));
