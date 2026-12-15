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

import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { makeCmdlineStreamStandIns } from "./cmdline_stream_standin.mjs";

// files: path -> "folder", "file" or "link" (a link to a folder), and "/proc/<pid>" for a process that is there.
// targets: a link's path -> what it points to (the engine's lock, "<ip>:+<pid>"). onRead: run once, just after the
// mount table is read. filler: how many bytes of other mounts come before the profile's in the mount table. at: the
// file system types mounted at the profile's folder, in the table's order (the last one is the one seen there); null for
// a gocryptfs volume while the profile's files read as unlocked, and nothing otherwise. A type alone is served from the
// profile's own P.vault/cipher; [type, source] names its source (another encrypted folder's, #1455), and [type, source,
// root] the folder of its file system it serves (a bind mount of one of the volume's folders, #1495; a null source is
// the profile's own). Each row at P is mounted over the one before it, or, with peers, each on a mount of its own (a
// folder above P bind-mounted over itself on a shared mount tree). above: a file system mounted over the profile's
// parent folder, which hides P. reached: the id of the mount a handle on P is on, as /proc/self/fdinfo gives it (by
// default the last row at P, or the parent's mount with none; "above" for the one over the parent folder; null for an
// fdinfo with no mnt_id); noHandle: open(2) fails. layout: one of tests/lib/mount_layouts.json's layouts, whose
// rows are the table's rows at P and whose `reached` is the handle's mount, as written there (#1513). realPaths: a path
// -> where it leads with its links followed (nsIFile's normalize), for a profile whose parent folder is a link; the
// mount table names the profile's folder there. twin: the types mounted at the
// profile's path with its U+FFFD written as the byte 0xFF, which is not UTF-8 (another folder). unreadable: the mount
// table's read fails. processes: pid -> what /proc says of it (see PROCESSES), read by the real NulavioEngineLock.
const state = {
  driven: false,
  lock: "plain",
  reads: 0,
  tables: 0,
  helper: [],
  dialogs: [],
  described: [],
  formatted: [],
  logged: [],
  files: new Map(),
  targets: new Map(),
  processes: new Map(),
  lockAges: new Map(),
  settle: null,
  onRead: null,
  filler: 0,
  at: null,
  realPaths: new Map(),
  twin: [],
  unreadable: false,
  above: false,
  peers: false,
  reached: undefined,
  noHandle: false,
  layout: null,
  handles: [],
  fds: new Set(),
  events: [],
  unlock: null,
  reopen: null,
  reopened: [],
  beneath: [],
  leftOpen: [],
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
    this.dispatch("click");
  }
  dispatch(type) {
    for (const listener of this.listeners.get(type) ?? []) {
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

/** What an unlock step shows: its headline, its status line and which of its parts are not hidden. */
function shown(dialog) {
  const status = dialog.querySelector("#nulavio-unlock-status");
  const visible = id => {
    const node = dialog.querySelector(`#${id}`);
    return Boolean(node) && !node.hidden;
  };
  return {
    headline: dialog.querySelector("h2")?.textContent ?? null,
    status: status?.textContent ?? null,
    level: status?.dataset.level ?? null,
    password: visible("nulavio-unlock-password-form"),
    recovery: visible("nulavio-unlock-recovery-form"),
    submit: visible("nulavio-unlock-submit"),
    back: visible("nulavio-unlock-cancel"),
  };
}

function makeDocument() {
  const document = new Node("#document");
  document.head = new Node("head");
  document.body = new Node("body");
  document.append(document.head, document.body);
  document.createElement = tag => new Node(tag);
  // A dialog shown: recorded, then its cancel button pressed (the person goes back), so beforeLaunch can answer. With
  // `unlock` set for the case, the unlock step's password is sent instead (#1132): what the helper's `unlock` then
  // does is that stand-in's; a step still up after it is recorded (leftOpen) and then cancelled. With `reopen` set too,
  // a step still up after the unlock (the note of a settled recovery code replacement, #187) has its "Open" pressed
  // after `reopen` ran (the profile as it is by then), and what the step shows then is recorded (reopened, #1099).
  // beneath: for each dialog shown, the headlines of the dialogs still in the document then.
  // described: its first status line's text, and its accessible description as aria-describedby gives it, each id
  // in it read from the document (#1146); ids that name no element, or more than one, are kept as they are.
  const append = document.body.append.bind(document.body);
  document.body.append = (...nodes) => {
    append(...nodes);
    for (const dialog of nodes) {
      state.beneath.push(document.body.children.filter(node => node !== dialog).map(node => node.querySelector("h2")?.textContent ?? null));
      const password = Boolean(dialog.querySelector("#nulavio-unlock-password"));
      state.dialogs.push({ headline: dialog.querySelector("h2")?.textContent ?? null, password });
      const ids = (dialog.getAttribute("aria-describedby") ?? "").split(" ").filter(Boolean);
      const found = ids.map(id => document.querySelectorAll(`#${id}`));
      state.described.push({
        headline: dialog.querySelector("h2")?.textContent ?? null,
        password,
        status: [...dialog.all()].find(node => node.getAttribute("role") === "status")?.textContent ?? null,
        description: ids.length ? found.map((nodes, i) => (nodes.length === 1 ? nodes[0].textContent : `<${ids[i]}: ${nodes.length}>`)).join(" ") : null,
      });
      if (password && state.unlock) {
        setTimeout(() => {
          dialog.querySelector("#nulavio-unlock-password").value = "a password";
          dialog.querySelector("#nulavio-unlock-password-form").dispatch("submit");
          setTimeout(async () => {
            if (state.reopen && document.body.children.includes(dialog)) {
              const { reopen, reopened } = state; // this case's, even once its launch has answered
              state.reopen = null;
              reopen();
              dialog.querySelector("#nulavio-unlock-submit").click();
              await new Promise(resolve => setTimeout(resolve, 0));
              if (document.body.children.includes(dialog)) {
                reopened.push(shown(dialog)); // still up: what it shows now (opened, it is gone)
              }
            }
            if (document.body.children.includes(dialog)) {
              state.leftOpen.push(dialog.querySelector("h2")?.textContent ?? null);
              dialog.querySelector("#nulavio-unlock-cancel")?.click();
            }
          }, 0);
        }, 0);
        continue;
      }
      setTimeout(() => dialog.querySelector("#nulavio-unlock-cancel")?.click(), 0);
    }
  };
  return document;
}

// -- stand-ins for what the engine and the Shell's modules give the chooser ---------------------------------------

// The chooser's reading of the engine's lock is the Shell's own module (#1052), run as it is against /proc below.
const engineLock = await import(new URL("../modules/NulavioEngineLock.sys.mjs", pathToFileURL(process.argv[2])).href);

const modules = {
  "resource://builtin-addons/nulavio-shell/modules/NulavioEngineLock.sys.mjs": engineLock,
  // readlink(2) from the C library through js-ctypes, as NulavioEngineLock declares it (#1448): /proc/<pid>/exe's
  // text. A ssize_t comes back as a ctypes.Int64, which reads as a number through its text.
  "resource://gre/modules/ctypes.sys.mjs": {
    ctypes: {
      default_abi: "default_abi",
      int: "int",
      ssize_t: "ssize_t",
      size_t: "size_t",
      char: { ptr: "char.ptr" },
      open(name) {
        if (name !== "a.out") {
          throw new Error(`no stand-in for the library ${name}`);
        }
        return {
          declare(symbol, ...types) {
            // open(2) and close(2), as the chooser declares them (#1495): a handle on P, its path and flags kept, and
            // every one let go again (fds: those still open).
            if (symbol === "open" && types.join() === "default_abi,int,char.ptr,int,int") {
              return (path, flags, mode) => {
                state.events.push("open");
                state.handles.push({ path, flags, mode });
                if (state.noHandle) {
                  return -1;
                }
                const fd = 100 + state.handles.length;
                state.fds.add(fd);
                return fd;
              };
            }
            if (symbol === "close" && types.join() === "default_abi,int,int") {
              return fd => {
                state.events.push("close");
                return state.fds.delete(fd) ? 0 : -1;
              };
            }
            if (symbol !== "readlink" || types.join() !== "default_abi,ssize_t,char.ptr,char.ptr,size_t") {
              throw new Error(`no stand-in for ${symbol}(${types})`);
            }
            return (path, buffer, size) => {
              const text = new TextEncoder().encode(proc(path).held.exe);
              new Uint8Array(buffer).set(text.subarray(0, size));
              return { toString: () => String(Math.min(text.length, size)) };
            };
          },
        };
      },
    },
  },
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
      if (request.op === "unlock" && state.unlock) {
        return state.unlock();
      }
      throw Object.assign(new Error("not here"), { code: "helper-failed" });
    },
    // holdForStart (#1108), as the Vault's tools answer it: held while the volume is open (here, while the profile's
    // files read as unlocked), "locked" once it is gone; holdFails: the refusal it throws, by its code ("hold-busy" for
    // the helper's "busy", #1464); noTools: no tools there, "unheld". holds: how many were asked.
    holdForStart: async () => {
      state.holds += 1;
      if (state.holdFails) {
        throw Object.assign(new Error(state.holdFails), { code: state.holdFails });
      }
      if (state.noTools) {
        return "unheld";
      }
      if (state.lock !== "unlocked") {
        throw Object.assign(new Error("the profile is locked"), { code: "locked" });
      }
      return "held";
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
// Each message is its id; what a message with arguments was given is kept in `formatted` (#1164).
globalThis.Localization = class {
  async formatValues(ids) {
    return ids.map(({ id }) => id);
  }
  async formatValue(id, args) {
    if (args) {
      state.formatted.push({ id, args });
    }
    return id;
  }
};
// /proc as the engine's lock reader sees it: booted BOOT_AGE ms ago, the lock made LOCK_AGE ms ago; a process's
// start is given in ms before now.
const FIXTURE_NOW = 1_800_000_000_000;
const BOOT_AGE = 1e7;
const LOCK_AGE = 6e5;
const proc = path => {
  const [, pid, what] = /^\/proc\/(\d+)\/(\w+)$/.exec(path) ?? [];
  const held = state.processes.get(Number(pid));
  if (!held) {
    throw new Error(`no such file: ${path}`);
  }
  return { held, what };
};
// /proc/uptime, /proc/<pid>/stat and /proc/<pid>/cmdline, as bytes, up to maxBytes (none without it, as for any file of
// /proc in the engine).
async function procFile(path, maxBytes) {
  let text;
  if (path === "/proc/uptime") {
    text = `${BOOT_AGE / 1000} 1234.5\n`;
  } else {
    const { held, what } = proc(path);
    if (held.reaped) {
      // Reaped while it was read: its /proc files go with it.
      state.files.delete("/proc/4242");
      state.processes.delete(4242);
      throw new Error(`no such file: ${path}`);
    }
    if (what === "cmdline" && held.cmdline) {
      return held.cmdline.slice(0, maxBytes ?? 0); // raw bytes (not UTF-8, say)
    }
    if (what === "stat") {
      const ticks = Math.round((BOOT_AGE - held.age) / 10);
      const after = Array.from({ length: 16 }, () => "0"); // fields 4 to 19
      after[5] = String(held.flags ?? 0); // field 9, the flags: PF_FORKNOEXEC (0x40) for a fork server's child
      text = `4242 (${held.comm}) ${held.state} ${after.join(" ")} ${held.threads} 0 ${ticks} 0 0\n`;
    } else if (what === "cmdline") {
      text = held.argv.map(arg => `${arg}\0`).join("");
    } else {
      throw new Error(`no stand-in for ${path}`);
    }
  }
  return new TextEncoder().encode(text).slice(0, maxBytes ?? 0);
}
// The root file system, a local one: the engine's lock reader looks at another profile's folder there (#1086).
const ROOT_MOUNT = "22 1 8:2 / / rw,relatime shared:1 - ext4 /dev/sda2 rw\n";
const ABOVE = 80; // the id of a file system mounted over the profile's parent folder (above)
/** The file system types mounted at the profile's folder (state.at), a gocryptfs volume while it reads as unlocked. */
const mountsAtP = () => state.at ?? (state.lock === "unlocked" ? ["fuse.gocryptfs"] : []);
/** The id of the mount a handle on P is on (state.reached), as a lookup of P reaches it, or null when not given. */
function reachedMount() {
  if (state.layout) {
    return state.layout.reached;
  }
  if (state.reached !== undefined) {
    return state.reached === "above" ? String(ABOVE) : state.reached;
  }
  if (state.above) {
    return String(ABOVE);
  }
  const at = mountsAtP();
  return String(at.length ? 36 + at.length - 1 : 22);
}
globalThis.IOUtils = {
  exists: async path => state.files.has(path),
  // The mount table, as bytes: a volume at the profile's folder while its state is "unlocked", after `filler` bytes of
  // other mounts; /proc/uptime, /proc/<pid>/stat and /proc/<pid>/cmdline otherwise (procFile). /proc's files stat as
  // empty, as in the engine: read without maxBytes, nothing comes back (#1080); with it, up to that many bytes.
  read: async (path, { maxBytes } = {}) => {
    const fd = /^\/proc\/self\/fdinfo\/(\d+)$/.exec(path)?.[1];
    if (fd) {
      // The mount a handle on P is on (#1495), as the kernel writes a handle's fdinfo.
      state.events.push("fdinfo");
      if (!state.fds.has(Number(fd))) {
        throw new Error(`no such file: ${path}`);
      }
      const reached = reachedMount();
      const text = `pos:\t0\nflags:\t012000000\n${reached === null ? "" : `mnt_id:\t${reached}\n`}ino:\t2\n`;
      return new TextEncoder().encode(text).slice(0, maxBytes ?? 0);
    }
    if (path !== "/proc/self/mountinfo") {
      return procFile(path, maxBytes);
    }
    state.events.push("table");
    state.tables += 1;
    if (state.unreadable) {
      throw new Error("Could not open the file at /proc/self/mountinfo"); // as the engine's rejection, with no flag
    }
    const line = "37 25 0:41 / /mnt/other rw - tmpfs tmpfs rw\n";
    const other = line.repeat(Math.ceil(state.filler / line.length));
    const at = mountsAtP();
    // The mount point and the source escaped as the kernel writes them (show_path, mangle: a space, tab, newline or
    // backslash as \ooo). The mount point is the profile's folder with its links followed, as the kernel has it.
    const escape = name => name.replace(/[ \t\n\\]/g, c => `\\${c.charCodeAt(0).toString(8).padStart(3, "0")}`);
    const point = escape(state.realPaths.get(profile.path) ?? profile.path);
    // A gocryptfs volume is served from the profile's own P.vault/cipher unless the case names another source.
    const served = kind => (Array.isArray(kind) ? kind : [kind, kind === "fuse.gocryptfs" ? `${profile.path}.vault/cipher` : "/x"]);
    const own = `${profile.path}.vault/cipher`;
    const parent = (from, i) => (state.peers ? 25 + i : i ? from - 1 + i : 25);
    const rows = (kinds, from) =>
      kinds
        .map(served)
        .map(([kind, source, root = "/"], i) => `${from + i} ${parent(from, i)} 0:${from + 4 + i} ${root} ${point} rw - ${kind} ${escape(source ?? own)} rw\n`);
    const twin = rows(state.twin, 60).flatMap(row => row.split("\uFFFD").flatMap((part, i) => [...(i ? [0xff] : []), ...new TextEncoder().encode(part)]));
    // A file system mounted over the profile's parent folder after the volume: its row comes last.
    const cover = state.above ? `${ABOVE} 22 0:90 / ${escape(PathUtils.parent(state.realPaths.get(profile.path) ?? profile.path))} rw - tmpfs tmpfs rw\n` : "";
    // A layout of tests/lib/mount_layouts.json: its rows at P as they are written there, in place of `at` (#1513).
    const source = row => (row.source === "own" ? own : LAYOUTS.other_source);
    const laid = (state.layout?.rows ?? []).map(
      row => `${row.mount} ${row.parent} 0:${row.mount} ${row.root} ${point} rw - ${row.type} ${escape(source(row))} rw\n`
    );
    const atP = state.layout ? laid.join("") : rows(at, 36).join("");
    const head = new TextEncoder().encode(ROOT_MOUNT + other + atP + cover);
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
// A link replaced just after its first read of `what` ("target" or "time"): another target and time from then on.
function replaceAfter(path, what) {
  const replace = state.replaced.get(path);
  if (replace?.after === what) {
    state.replaced.delete(path);
    state.targets.set(path, replace.target);
    state.lockAges.set(path, replace.age);
  }
}
const mainThread = { name: "main" };
globalThis.Services = { tm: { currentThread: mainThread } };
const cmdlineStreams = makeCmdlineStreamStandIns({
  mainThread,
  readBytes: path => {
    const { held } = proc(path);
    if (held.reaped) {
      state.files.delete("/proc/4242");
      state.processes.delete(4242);
      throw new Error(`no such file: ${path}`);
    }
    if (held.cmdline) {
      return held.cmdline;
    }
    return new TextEncoder().encode(held.argv.map(arg => `${arg}\0`).join(""));
  },
});
globalThis.Ci = { nsIFile: {}, nsIDialogParamBlock: class {}, ...cmdlineStreams.ci };
// A name over 255 bytes (NAME_MAX), which lstat refuses (ENAMETOOLONG) before it looks for it, as access(F_OK) does
// (#1448).
const tooLong = path => new TextEncoder().encode(path.split("/").pop()).length > 255;
globalThis.Cr = { NS_ERROR_FILE_NAME_TOO_LONG: 0x80520011, NS_ERROR_FILE_NOT_FOUND: 0x80520012, ...cmdlineStreams.cr };
globalThis.Cc = {
  ...cmdlineStreams.cc,
  "@mozilla.org/timer;1": {
    createInstance: () => ({
      id: null,
      initWithCallback(cb, ms) {
        this.id = setTimeout(typeof cb === "function" ? cb : () => cb.notify(this), ms);
      },
      cancel() {
        if (this.id !== null) {
          clearTimeout(this.id);
          this.id = null;
        }
      },
    }),
  },
  "@mozilla.org/file/local;1": {
    createInstance: () => ({
      initWithPath(path) {
        this.path = path;
      },
      normalize() {
        this.path = state.realPaths.get(this.path) ?? this.path;
      },
      // As the engine's nsLocalFileUnix: exists() is access(F_OK), which follows a link (one that leads nowhere is
      // not found); isSymlink() is lstat, which reads the link itself and throws when nothing is there.
      // "unreadable": an entry whose look-up fails otherwise (EIO, a FUSE mount whose daemon is gone), access(F_OK) and
      // lstat alike.
      exists() {
        return state.files.has(this.path) && !["dangling", "unreadable"].includes(state.files.get(this.path));
      },
      isSymlink() {
        if (tooLong(this.path)) {
          throw Object.assign(new Error("NS_ERROR_FILE_NAME_TOO_LONG"), { result: 0x80520011 });
        }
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
        if (this.path.startsWith("/proc/")) {
          return proc(this.path).held.exe;
        }
        const target = state.targets.get(this.path) ?? "";
        replaceAfter(this.path, "target");
        return target;
      },
      get lastModifiedTimeOfLink() {
        if (state.lockTimeFails) {
          throw new Error("an I/O error");
        }
        const made = FIXTURE_NOW - (state.lockAges.get(this.path) ?? LOCK_AGE);
        replaceAfter(this.path, "time");
        return made;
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
async function cards({ lock = "plain", filler = 0, at = null, unreadable = false, layout = null } = {}) {
  Object.assign(state, { driven: false, lock, reads: 0, tables: 0, helper: [], dialogs: [], formatted: [], logged: [], settle: null, onRead: null, filler, at, twin: [], unreadable });
  Object.assign(state, { above: false, peers: false, reached: undefined, noHandle: false, layout, handles: [], fds: new Set(), events: [] });
  state.realPaths = new Map();
  profile.path = PATH;
  state.files = new Map();
  state.targets = new Map();
  const states = await lockStates([profile]);
  return {
    states: Object.fromEntries(states),
    mustChoose: mustChoose([profile], states),
    reads: state.reads,
    tables: state.tables,
    logged: state.logged,
    leaked: state.fds.size,
  };
}

// What can hold the PID the profile's lock names (#1052). age: how long ago it started, in ms (the lock was made
// LOCK_AGE ago). The engine made the lock after it started; every other one started after the lock.
const ENGINE = "/usr/lib64/nulavio/nulavio-bin";
const later = LOCK_AGE - 60e3;
// holds: the other profile folder whose own lock names this process (it is that profile's engine); that lock was made
// after the process started, or holdsAge ms ago when given.
const INSTALLED = "/opt/my -contentproc build/nulavio-bin";
const REMOVED = "/opt/old -contentproc build/nulavio-bin"; // an engine's executable that an update removed
const TITLE = `${ENGINE} -contentproc -isForBrowser -prefsHandle 0:27103 -parentBuildID 20261127145149 4000 tab`;
// #1448 review: a whole title, as the engine gives it. From the executable's name to the next "/" (in -greomni's value)
// it is one entry of 268 bytes, too long to be a file's name.
const WHOLE_TITLE = [
  `${ENGINE} -contentproc -isForBrowser -prefsHandle 0:27109 -prefMapHandle 1:301886 -jsInitHandle 2:161360`,
  "-parentBuildID 20261127145149 -sandboxReporter 3 -chrootClient 4 -ipcHandle 5",
  "-initialChannelId {cba1cac4-5f0e-4d1b-9a43-2c7e8b6d1f20} -parentPid 14362 -greomni /usr/lib64/nulavio/omni.ja",
  "-appomni /usr/lib64/nulavio/browser/omni.ja -appDir /usr/lib64/nulavio/browser 2 tab",
].join(" ");
const PERSONAL_LOSSY = "/profiles/personal\uFFFD";
const RENAMED = "/opt/custom/mybrowser"; // an engine built or installed under another executable name
const BIDI_PATH = "/home/me/data\u202eatad/other"; // a right-to-left override in the parent folder (#1164)
// #1310: a line separator, a zero-width space and a backslash in the parent folder, with the text `\u202e` written
// literally, and other characters that are not printable: a line feed, U+0085, a C1 control, a soft hyphen, a
// no-break space, a byte order mark and an astral format character (U+E0001 LANGUAGE TAG).
const INVISIBLE_PATH = "/home/me/a\u2028b\u200bc\\d\\u202ee/f\ng\u0085h\u009bi\u00adj\u00a0k\ufeffl\u{e0001}m/other";
// What stays as it is: a space, an accented letter, an emoji, a character from another script.
const PRINTABLE_PATH = "/home/me/caf\u00e9 \u{1f600} \u05d0/other";
// A lone high and a lone low surrogate (Cs), then a low one before a high one, which is no pair either: each is
// written as its own value, not as the launcher's \xNN for a PEP 383 byte.
const SURROGATE_PATH = "/home/me/a\ud800b\udc80c\udfff\udbffd/other";
const LINK_TO_PATH = "/home/me/work-profile"; // a link to the profile's folder
// #1455: a gocryptfs volume of another encrypted folder, its source as the mount table has it.
const FOREIGN_VOLUME = ["fuse.gocryptfs", "/home/me/Private.vault/cipher"];
// #1495: a bind mount of one of the profile's own volume's folders: its type and source, the folder as its root.
const FOLDER_BIND = ["fuse.gocryptfs", null, "/Default"];
// #1513: the mount table layouts at P that the launcher's own_volume_refusal() is checked against too.
const LAYOUTS = JSON.parse(readFileSync(new URL("./mount_layouts.json", import.meta.url), "utf8"));
// A profile under a parent folder that is a link (/home/me/profiles -> /data/profiles).
const LINKED_PARENT = {
  path: "/home/me/profiles/other",
  realPaths: [
    ["/home/me/profiles", "/data/profiles"],
    ["/home/me/profiles/other", "/data/profiles/other"],
  ],
};
const PROCESSES_OTHER = () => ({
  comm: "nulavio-bin",
  state: "S",
  threads: 60,
  age: later,
  exe: ENGINE,
  argv: [ENGINE, "--profile", "/profiles/personal"],
  holds: "/profiles/personal",
});
const PROCESSES = {
  running: { comm: "nulavio-bin", state: "S", threads: 60, age: LOCK_AGE + 5e3, exe: ENGINE, argv: [ENGINE, "--profile", profile.path] },
  // Crashed, not reaped yet; a leader whose first thread ended while the others run shows Z too, and is not gone.
  zombie: { comm: "nulavio-bin", state: "Z", threads: 1, age: LOCK_AGE + 5e3, exe: ENGINE, argv: [] },
  zombie_leader: { comm: "nulavio-bin", state: "Z", threads: 59, age: LOCK_AGE + 5e3, exe: ENGINE, argv: [ENGINE, "--profile", profile.path] },
  // Later processes that got the crashed engine's PID: no engine, another profile's engine, a browser's child.
  reused: { comm: "python3", state: "S", threads: 1, age: later, exe: "/usr/bin/python3.14", argv: ["python3", "-m", "http.server"] },
  other_profile: PROCESSES_OTHER(),
  content: { comm: "Isolated Web Co", state: "S", threads: 30, age: later, exe: ENGINE, argv: [ENGINE, "-contentproc", "-isForBrowser", "4000", "tab"] },
  // Later ones that may be on this profile stay its engine: one started without its profile in the command line
  // (the engine's start-up chooser), and a wrapper on this profile.
  unnamed: { comm: "nulavio-bin", state: "S", threads: 60, age: later, exe: ENGINE, argv: [ENGINE] },
  wrapper: { comm: "nulavio", state: "S", threads: 1, age: later, exe: "/usr/bin/python3.14", argv: ["python3", "-I", "nulavio", "--profile", profile.path] },
  // #1074 review. Its command line names another profile whose lock does not name it: a link it was started through
  // that leads elsewhere now, or a restart (XRE_PROFILE_PATH) onto this profile. It may be this profile's engine.
  retargeted: { comm: "nulavio-bin", state: "S", threads: 60, age: later, exe: ENGINE, argv: [ENGINE, "--profile", "/profiles/personal"] },
  // An engine installed in a folder whose name holds " -contentproc ": no child process.
  install_path: { comm: "nulavio-bin", state: "S", threads: 60, age: later, exe: INSTALLED, argv: [INSTALLED, "--profile", profile.path] },
  // An executable whose own name ends in " (deleted)" (it is there). The Shell cannot tell it from an engine that a
  // package update replaced beside such a file (#1074 round 2, deleted_beside_literal), and keeps it.
  literal_deleted: { comm: "firefox (delet", state: "S", threads: 1, age: later, exe: "/opt/tools/firefox (deleted)", argv: ["firefox (deleted)"] },
  // A wrapper on this profile whose command line is longer than the reader's bound: cut, it would not show the profile.
  long_wrapper: {
    comm: "nulavio",
    state: "S",
    threads: 1,
    age: later,
    exe: "/usr/bin/python3.14",
    argv: ["python3", "-I", "nulavio", "-x".padEnd(70000, "x"), "--profile", profile.path],
  },
  // An engine whose profile argument is not UTF-8 (byte 0xFF): decoded with a stand-in character, it named a folder
  // "/profiles/personal\uFFFD" (there, its lock naming this PID) that is not what it opens.
  lossy: {
    comm: "nulavio-bin",
    state: "S",
    threads: 60,
    age: later,
    exe: ENGINE,
    argv: [],
    cmdline: new Uint8Array([...new TextEncoder().encode(`${ENGINE}\0--profile\0/profiles/personal`), 0xff, 0]),
    holds: PERSONAL_LOSSY,
  },
  // #1074 round 2. A fork server's child, retitled to its command line as one string that starts with its own
  // executable's path, forked with no exec since (flags: PF_FORKNOEXEC): a browser's child. The same string that is a
  // file: an engine run by that path, kept.
  fork_child: { comm: "Isolated Web Co", state: "S", threads: 30, age: later, exe: ENGINE, argv: [TITLE], flags: 0x40 },
  fork_child_whole_title: { comm: "Isolated Web Co", state: "S", threads: 30, age: later, exe: ENGINE, argv: [WHOLE_TITLE], flags: 0x40 },
  title_file: { comm: "nulavio-bin", state: "S", threads: 60, age: later, exe: ENGINE, argv: [TITLE], flags: 0x40 },
  // #1074 round 3. The same string, no file now (an engine run with no argument by a file of that name, removed
  // since), from a process that ran exec: an engine, kept.
  title_exec: { comm: "nulavio-bin -co", state: "S", threads: 60, age: later, exe: ENGINE, argv: [TITLE] },
  // An engine run with no argument by a path holding " -contentproc " that is not its executable's: a relative one, and
  // one whose executable an update removed since. No child: kept.
  relative_title: { comm: "nulavio-bin", state: "S", threads: 60, age: later, exe: INSTALLED, argv: ["./my -contentproc build/nulavio-bin"] },
  removed_title: { comm: "nulavio-bin", state: "S", threads: 60, age: later, exe: `${REMOVED} (deleted)`, argv: [REMOVED] },
  // Another profile's folder whose lock names this PID, but was made before this process started: a stale lock of the
  // crashed process that had the PID before, not this one's. It may be this profile's engine: kept.
  stale_other: { ...PROCESSES_OTHER(), holdsAge: LOCK_AGE + 60e3 },
  // #1074 round 3. That stale lock replaced just after its PID is read by its own engine's, recent and naming another
  // PID. Neither passes alone; the PID of the one with the time of the other did. Kept.
  replaced_other: { ...PROCESSES_OTHER(), holdsAge: LOCK_AGE + 60e3, replacedBy: "127.0.1.1:+5353" },
  // #1074 round 4. The other way round: a recent lock naming another PID, replaced just after its time is read by a
  // stale one naming this PID. The time is read again after the PID, and differs: kept.
  replaced_early_other: { ...PROCESSES_OTHER(), holdsPid: "127.0.1.1:+5353", replacedOnTime: "127.0.1.1:+4242" },
  // Another executable name, on this profile by `--profile=<folder>`: kept.
  custom_inline: { comm: "mybrowser", state: "S", threads: 60, age: later, exe: "/opt/custom/mybrowser", argv: ["mybrowser", `--profile=${profile.path}`] },
  // A Firefox on its default profile whose executable an update replaced, beside a file named "firefox (deleted)":
  // the Shell cannot tell it from that file's own process, and keeps it for the engine.
  deleted_beside_literal: { comm: "firefox", state: "S", threads: 60, age: later, exe: "/opt/tools/firefox (deleted)", argv: ["firefox"] },
  // #1074 review, round 4. Another executable (a renamed engine) stays the engine unless it shows it is not P's: as on
  // main, which kept any live process. Kept: an argument that is not UTF-8 (here its profile's, an alias of P whose
  // name has the byte 0xFF), P spelled another way (`P/.`, `P/`, a link to P), P as a bare argument, another profile Q
  // named. Not kept: no profile named, every argument decoded, a dangling `--profile` included (it names none).
  renamed_lossy: {
    comm: "mybrowser",
    state: "S",
    threads: 60,
    age: later,
    exe: RENAMED,
    argv: [],
    cmdline: new Uint8Array([...new TextEncoder().encode("mybrowser\0--profile\0/profiles/caf"), 0xff, 0]),
  },
  renamed_dot: { comm: "mybrowser", state: "S", threads: 60, age: later, exe: RENAMED, argv: ["mybrowser", `--profile=${profile.path}/.`] },
  renamed_slash: { comm: "mybrowser", state: "S", threads: 60, age: later, exe: RENAMED, argv: ["mybrowser", "--profile", `${profile.path}/`] },
  renamed_link: { comm: "mybrowser", state: "S", threads: 60, age: later, exe: RENAMED, argv: ["mybrowser", "-profile", LINK_TO_PATH] },
  renamed_other: { comm: "mybrowser", state: "S", threads: 60, age: later, exe: RENAMED, argv: ["mybrowser", "--profile", "/profiles/personal"] },
  renamed_positional: { comm: "mybrowser", state: "S", threads: 60, age: later, exe: RENAMED, argv: ["mybrowser", profile.path] },
  renamed_no_profile: { comm: "mybrowser", state: "S", threads: 60, age: later, exe: RENAMED, argv: ["mybrowser", "--new-window", "https://example.org"] },
  renamed_dangling: { comm: "mybrowser", state: "S", threads: 60, age: later, exe: RENAMED, argv: ["mybrowser", "--profile"] },
  // An engine whose second argument is U+FEFF then "-contentproc": no child process (decoded, the mark was dropped).
  bom: { comm: "nulavio-bin", state: "S", threads: 60, age: later, exe: ENGINE, argv: [ENGINE, "\uFEFF-contentproc", "4000", "tab"] },
  // The engine itself, reaped while its /proc files are read (they are gone by then).
  reaped: { comm: "nulavio-bin", state: "S", threads: 60, age: LOCK_AGE + 5e3, exe: ENGINE, argv: [ENGINE, "--profile", profile.path], reaped: true },
};

/** One launch from the chooser, in the given conditions. */
// engine: "running" when an engine has the profile open (its lock names a process that is there), "gone" when the
// lock was left by a crash (it names a process that is not), or another name of PROCESSES for what holds that PID.
// path: the profile's folder, when not the usual one; realPaths, twin and unreadable as in `state` (realPaths as entries).
async function launch({
  driven = false,
  lock = "plain",
  staged = false,
  settle = null,
  onRead = null,
  keyless = false,
  engine = null,
  lockTimeFails = false,
  filler = 0,
  at = null,
  path = PATH,
  realPaths = [],
  twin = [],
  unreadable = false,
  unlock = null,
  reopen = null,
  startup = false,
  holdFails = null,
  noTools = false,
  above = false,
  peers = false,
  reached = undefined,
  noHandle = false,
} = {}) {
  Object.assign(state, { driven, lock, reads: 0, helper: [], dialogs: [], described: [], formatted: [], logged: [], settle, onRead, lockTimeFails, filler, at, twin, unreadable });
  Object.assign(state, { unlock, reopen, reopened: [], tables: 0, beneath: [], leftOpen: [], holds: 0, holdFails, noTools });
  Object.assign(state, { realPaths: new Map(realPaths) });
  Object.assign(state, { above, peers, reached, noHandle, layout: null, handles: [], fds: new Set(), events: [] });
  profile.path = path;
  state.files = new Map(staged ? [[staging(), staged === true ? "folder" : staged]] : []);
  state.targets = new Map();
  state.processes = new Map();
  state.lockAges = new Map();
  state.replaced = new Map();
  state.files.set("/profiles", "folder");
  state.files.set("/profiles/personal", "folder"); // another profile's folder
  state.files.set(PERSONAL_LOSSY, "folder"); // and one whose name ends in U+FFFD
  state.files.set("/opt/tools/firefox (deleted)", "file");
  state.files.set(INSTALLED, "file");
  state.files.set(LINK_TO_PATH, "link");
  state.files.set(profile.path, "folder");
  if (keyless) {
    state.files.set(`${profile.path}.vault`, "folder"); // P.vault made, its key file not written yet
  }
  if (engine) {
    state.files.set(`${profile.path}/lock`, "link");
    state.targets.set(`${profile.path}/lock`, "127.0.1.1:+4242");
    if (engine !== "gone") {
      state.files.set("/proc/4242", "folder");
      state.processes.set(4242, PROCESSES[engine]);
      const { holds, holdsAge, holdsPid, age, replacedBy, replacedOnTime } = PROCESSES[engine];
      if (holds) {
        state.files.set(`${holds}/lock`, "link");
        state.targets.set(`${holds}/lock`, holdsPid ?? "127.0.1.1:+4242");
        state.lockAges.set(`${holds}/lock`, holdsAge ?? age - 30e3);
        if (replacedBy) {
          state.replaced.set(`${holds}/lock`, { after: "target", target: replacedBy, age: age - 30e3 });
        }
        if (replacedOnTime) {
          state.replaced.set(`${holds}/lock`, { after: "time", target: replacedOnTime, age: LOCK_AGE + 60e3 });
        }
      }
      // The engine program's folders (#1448: a fork server's child's title is looked up one entry at a time), and
      // a file named as its title.
      for (const folder of ["/usr", "/usr/lib64", "/usr/lib64/nulavio"]) {
        state.files.set(folder, "folder");
      }
      if (engine === "title_file") {
        state.files.set(TITLE, "file");
      }
    }
  }
  const document = makeDocument();
  if (startup) {
    // The chooser a plain start shows: the engine's startup dialog, given its return block (#1108).
    document.defaultView = { arguments: [new Ci.nsIDialogParamBlock()] };
  }
  const answer = await beforeLaunch(document, profile);
  return {
    answer,
    holds: state.holds,
    reads: state.reads,
    helper: state.helper,
    dialogs: state.dialogs,
    described: state.described,
    formatted: state.formatted,
    logged: state.logged,
    staged: state.files.has(staging()),
    beneath: state.beneath,
    leftOpen: state.leftOpen,
    reopened: state.reopened,
    tables: state.tables,
    handles: state.handles,
    leaked: state.fds.size,
    events: state.events,
  };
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
// Refused because the profile's own folder is a file, a link or another user's empty folder, which no protection
// leaves there (#1184): moving the staging entry away is no fix (#1192), so its own code and words.
const profileFolderRefused = () => {
  throw Object.assign(new Error("a link"), { code: "profile-folder-refused" });
};
// Refused although the staged folder's records match this profile's protection: the protected copy cannot be shown to
// be complete (#1181), so the staged folder may be the only copy that opens.
const unproven = () => {
  throw Object.assign(new Error("a folder without a matching completion record"), { code: "staging-unproven" });
};
// Refused because a file system is mounted at a folder inside the staged folder (#991): the helper's "storage-failed",
// which NulavioVault's helper says as "staging-mounted-inside" from what the helper says beside it (#1493).
const mountedInside = () => {
  throw Object.assign(new Error("a folder with a file system mounted inside it"), { code: "staging-mounted-inside" });
};

// An unlock that settled a recovery code replacement left unfinished (#187): the step shows its note, and its "Open"
// reads the lock state again. The volume is mounted now, so the profile's files read as unlocked.
// settled: what it answers of the replacement; unrecorded too: the change could not be recorded inside the profile.
const settled = (recovery_code, unrecorded = false) => () => {
  state.lock = "unlocked";
  return { recovery_code, ...(unrecorded ? { warning: "not-recorded" } : {}) };
};
const settledReplacement = settled("finished");
// What the helper's `status` answers for a profile with another file system at its folder (#984): locked with nothing
// else there, or unlocked with the volume under it; `other_mount` either way.
const otherMount = locked => () => ({ encrypted: true, locked, other_mount: true, methods: [{ method: "password" }] });

const cases = {
  plain: () => launch(),
  locked: () => launch({ lock: "locked" }),
  // The helper's `status` finds no profile there any more (deleted after the window opened): "gone" (#1146).
  locked_gone: () => launch({ lock: "locked", settle: () => { throw Object.assign(new Error("gone"), { code: "not-found" }); } }),
  // #1132: a locked profile whose `status` the helper refuses at the staging path, an entry that came after the
  // chooser's own look (a restore writing it meanwhile): the notice of that code, as for one the chooser saw itself.
  locked_staging_refused: () => launch({ lock: "locked", settle: notAProtections }),
  locked_staging_unproven: () => launch({ lock: "locked", settle: unproven }),
  locked_profile_folder_refused: () => launch({ lock: "locked", settle: profileFolderRefused }),
  locked_staging_mounted_inside: () => launch({ lock: "locked", settle: mountedInside }),
  // ...and its unlock step's `unlock`, refused so while the step is up: the notice replaces the step.
  unlock_staging_refused: () => launch({ lock: "locked", unlock: notAProtections }),
  unlock_staging_unproven: () => launch({ lock: "locked", unlock: unproven }),
  unlock_profile_folder_refused: () => launch({ lock: "locked", unlock: profileFolderRefused }),
  unlock_staging_mounted_inside: () => launch({ lock: "locked", unlock: mountedInside }),
  // Any other refusal of the unlock stays in the step, under its field, as before.
  unlock_refused_otherwise: () => launch({ lock: "locked", unlock: refused }),
  // #1099: the note's "Open" after an unlock that settled a recovery code replacement. Still unlocked: opened. Locked
  // again meanwhile (the auto-lock): the step is offered again, with the note after its words (#1398). A lock state
  // that cannot be read (a mount table that cannot be read, fills its bound, or has another file system at the
  // folder): an error, never the step again.
  note_open: () => launch({ lock: "locked", unlock: settledReplacement, reopen: () => {} }),
  note_locked_again: () => launch({ lock: "locked", unlock: settledReplacement, reopen: () => (state.lock = "locked") }),
  // ...and with its "not recorded" part too, the step to record the change (#1398).
  note_undone_unrecorded_locked_again: () => launch({ lock: "locked", unlock: settled("undone", true), reopen: () => (state.lock = "locked") }),
  note_table_unreadable: () => launch({ lock: "locked", unlock: settledReplacement, reopen: () => (state.unreadable = true) }),
  note_table_past_bound: () => launch({ lock: "locked", unlock: settledReplacement, reopen: () => (state.filler = 4 * 1024 * 1024) }),
  note_foreign: () => launch({ lock: "locked", unlock: settledReplacement, reopen: () => (state.at = ["fuse.sshfs"]) }),
  note_foreign_volume: () => launch({ lock: "locked", unlock: settledReplacement, reopen: () => (state.at = [FOREIGN_VOLUME]) }),
  // Its files read as plain by then (the protection removed meanwhile): not locked either, so no step to unlock it again.
  note_plain: () => launch({ lock: "locked", unlock: settledReplacement, reopen: () => (state.lock = "plain") }),
  // The note stays after that error, with what it says of the replacement and of its record (#1099 review): what
  // it says of the replacement still holds.
  note_undone_unrecorded_unread: () => launch({ lock: "locked", unlock: settled("undone", true), reopen: () => (state.unreadable = true) }),
  // #1107: `status` says another file system is at the folder of a profile whose files read as locked: refused before
  // any secret is asked, alone at P or over the volume.
  locked_other_mount: () => launch({ lock: "locked", settle: otherMount(true) }),
  locked_other_mount_over_volume: () => launch({ lock: "locked", settle: otherMount(false) }),
  // A profile whose files read as locked never has the mount table read for it: one that cannot be read does not keep
  // it from being asked for (#1107).
  locked_table_unreadable: () => launch({ lock: "locked", unreadable: true }),
  cards_locked_table_unreadable: () => cards({ lock: "locked", unreadable: true }),
  agent_plain: () => launch({ driven: true }),
  agent_locked: () => launch({ driven: true, lock: "locked" }),
  unlocked: () => launch({ lock: "unlocked" }),
  // #1108: the chooser a plain start shows, where the engine starts the profile chosen itself. An unlocked profile is
  // held by the Vault's tools before it answers; one the auto-lock watcher unmounts just after the chooser's look (its
  // read of the mount table) is asked for as a locked one, and held once unlocked here; a hold refused says why; without
  // the tools it starts unheld; a profile unlocked here and gone again by its hold is said to have locked again.
  startup_unlocked: () => launch({ lock: "unlocked", startup: true }),
  startup_unlocked_unmounted: () => launch({ lock: "unlocked", startup: true, onRead: () => (state.lock = "locked") }),
  startup_unlocked_unmounted_unlocked_again: () =>
    launch({ lock: "unlocked", startup: true, onRead: () => (state.lock = "locked"), unlock: () => ((state.lock = "unlocked"), {}) }),
  startup_unlocked_busy: () => launch({ lock: "unlocked", startup: true, holdFails: "hold-busy" }),
  // #1464: the tools are there (without them the profile starts unheld) and did not answer: not the "missing" words.
  startup_unlocked_helper_failed: () => launch({ lock: "unlocked", startup: true, holdFails: "helper-failed" }),
  startup_unlocked_failed: () => launch({ lock: "unlocked", startup: true, holdFails: "storage-failed" }),
  // #1532: the hold met a file system mounted inside the staged folder, which NulavioVault's helper says as
  // "staging-mounted-inside" from what the helper says beside "storage-failed".
  startup_unlocked_mounted_inside: () => launch({ lock: "unlocked", startup: true, holdFails: "staging-mounted-inside" }),
  startup_unlocked_no_tools: () => launch({ lock: "unlocked", startup: true, noTools: true }),
  startup_plain: () => launch({ startup: true }),
  startup_locked_unlocked: () => launch({ lock: "locked", startup: true, unlock: () => ((state.lock = "unlocked"), {}) }),
  startup_locked_unlocked_gone_again: () => launch({ lock: "locked", startup: true, unlock: () => ({}) }),
  // A busy mount table (#1080): read up to its bound, the profile's volume is found; past it, the state is not known.
  unlocked_busy_table: () => launch({ lock: "unlocked", filler: 1024 * 1024 }),
  unlocked_table_past_bound: () => launch({ lock: "unlocked", filler: 4 * 1024 * 1024 }),
  // Another file system at the profile's folder (SSHFS, a bind mount), with a copy of the volume's record in it: alone,
  // over the volume or under it. Never the profile's open volume, as the launcher's mount_kinds has it (#1096 review).
  unlocked_foreign: () => launch({ lock: "unlocked", at: ["fuse.sshfs"] }),
  unlocked_foreign_over_volume: () => launch({ lock: "unlocked", at: ["fuse.gocryptfs", "fuse.sshfs"] }),
  unlocked_foreign_under_volume: () => launch({ lock: "unlocked", at: ["fuse.sshfs", "fuse.gocryptfs"] }),
  // #1495: the profile's own volume bind-mounted over itself at its folder (two rows of the whole volume, one over
  // the other): covered, as the launcher reads it since #992, so not the open profile: not started, not handed to the
  // helper. So too a bind mount of one of the volume's folders, alone at P or over the volume, and the volume whose
  // row is at P while a file system mounted over the profile's parent folder hides it (a lookup of P reaches that).
  unlocked_volume_over_itself: () => launch({ lock: "unlocked", at: ["fuse.gocryptfs", "fuse.gocryptfs"] }),
  unlocked_folder_bind: () => launch({ lock: "unlocked", at: [FOLDER_BIND] }),
  unlocked_folder_bind_over_volume: () => launch({ lock: "unlocked", at: ["fuse.gocryptfs", FOLDER_BIND] }),
  unlocked_hidden_above: () => launch({ lock: "unlocked", above: true }),
  cards_volume_over_itself: () => cards({ lock: "unlocked", at: ["fuse.gocryptfs", "fuse.gocryptfs"] }),
  // A handle on P that reached a row there that another row covers (covered after the handle was taken), one whose
  // mount cannot be read (no mnt_id) and one that cannot be taken: none is the volume.
  unlocked_reached_covered: () => launch({ lock: "unlocked", at: ["fuse.gocryptfs", "fuse.gocryptfs"], reached: "36" }),
  unlocked_reach_unread: () => launch({ lock: "unlocked", reached: null }),
  unlocked_no_handle: () => launch({ lock: "unlocked", noHandle: true }),
  // Two peers of the volume at P, each on a mount of its own (a folder above P bind-mounted over itself on a shared
  // mount tree): neither is under the other, and the one a lookup of P reaches is open, even when it is not the
  // table's last row, as the launcher's _reached_row() reads it.
  unlocked_volume_peers: () => launch({ lock: "unlocked", at: ["fuse.gocryptfs", "fuse.gocryptfs"], peers: true, reached: "36" }),
  // #1455: a volume of another encrypted folder at the profile's folder, with a copy of the volume's record in it: alone,
  // over the profile's own volume (seen there) or under it (the profile's own seen there). As the launcher's
  // own_volume_refusal (#801) and mount_kinds (#1438): only the volume seen at P, served from P.vault/cipher, is open.
  unlocked_foreign_volume: () => launch({ lock: "unlocked", at: [FOREIGN_VOLUME] }),
  unlocked_foreign_volume_over_own: () => launch({ lock: "unlocked", at: ["fuse.gocryptfs", FOREIGN_VOLUME] }),
  unlocked_foreign_volume_under_own: () => launch({ lock: "unlocked", at: [FOREIGN_VOLUME, "fuse.gocryptfs"] }),
  // Another profile's, beside it: a name that only starts as this one's P.vault/cipher.
  unlocked_sibling_volume: () => launch({ lock: "unlocked", at: [["fuse.gocryptfs", `${PATH}2.vault/cipher`]] }),
  cards_foreign_volume: () => cards({ lock: "unlocked", at: [FOREIGN_VOLUME] }),
  // The profile's own volume named through a link in its parent folder, as given or resolved (gocryptfs keeps the
  // path it was given): open either way. Another folder's volume there is not, whichever name it has.
  unlocked_linked_parent_as_given: () => launch({ lock: "unlocked", ...LINKED_PARENT }),
  unlocked_linked_parent_resolved: () => launch({ lock: "unlocked", ...LINKED_PARENT, at: [["fuse.gocryptfs", "/data/profiles/other.vault/cipher"]] }),
  unlocked_linked_parent_foreign: () => launch({ lock: "unlocked", ...LINKED_PARENT, at: [["fuse.gocryptfs", "/data/profiles/other2.vault/cipher"]] }),
  // A source whose name has a space, escaped in the table (\040): read back before it is compared.
  unlocked_spaced_foreign_volume: () => launch({ lock: "unlocked", path: "/profiles/my other", at: [["fuse.gocryptfs", "/profiles/my other2.vault/cipher"]] }),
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
  staged_folder_unproven: () => launch({ staged: true, settle: unproven }),
  // A folder there beside a profile folder that is a file, a link or another user's (#1192): said with both paths.
  staged_folder_profile_folder_refused: () => launch({ staged: true, settle: profileFolderRefused }),
  staged_folder_profile_folder_refused_bidi: () => launch({ staged: true, settle: profileFolderRefused, path: BIDI_PATH }),
  // A folder there with a file system mounted inside it (#991, #1493): named, with nothing to move, the mount included.
  staged_folder_mounted_inside: () => launch({ staged: true, settle: mountedInside }),
  // #1164: a right-to-left override in the profile's parent folder (NULAVIO_HOME, XDG_DATA_HOME), for both notices.
  staged_file_bidi: () => launch({ staged: "file", path: BIDI_PATH }),
  staged_folder_unproven_bidi: () => launch({ staged: true, settle: unproven, path: BIDI_PATH }),
  // #1310: every other character that is not printable, and a backslash doubled, for both notices.
  staged_file_invisible: () => launch({ staged: "file", path: INVISIBLE_PATH }),
  staged_folder_unproven_invisible: () => launch({ staged: true, settle: unproven, path: INVISIBLE_PATH }),
  staged_file_printable: () => launch({ staged: "file", path: PRINTABLE_PATH }),
  staged_file_surrogates: () => launch({ staged: "file", path: SURROGATE_PATH }),
  // Already open (the Shell's menus started it, #1033): reused as on main, and the helper's undo never runs under its
  // engine (#1028 review, round 2). A lock left by a crash is no engine: that profile is settled as any.
  staged_plain_open: () => launch({ staged: true, settle: undone, engine: "running" }),
  // Read as unlocked beside staging, with a lock that names a live process: the copy's volume, which only the helper
  // can tell apart (round 3). It refuses while that process is an engine, and undoes it when the PID went to another.
  // Merged with #1074: that one is a later process, and one the Shell keeps for the engine where the launcher does not
  // (an executable whose own name ends in " (deleted)": an engine here, so only the #1096 rule sends it to the helper).
  staged_unlocked_open: () => launch({ lock: "unlocked", staged: true, settle: inUse, engine: "running" }),
  staged_unlocked_reused_pid: () => launch({ lock: "unlocked", staged: true, settle: undone, engine: "reused" }),
  staged_unlocked_kept_by_the_shell: () => launch({ lock: "unlocked", staged: true, settle: undone, engine: "literal_deleted" }),
  staged_plain_stale_lock: () => launch({ staged: true, settle: undone, engine: "gone" }),
  // Read as locked beside a lock naming its live engine: read as on main, so `status` and the unlock step.
  staged_locked_open: () => launch({ lock: "locked", staged: true, engine: "running" }),
  // A file at the staging path beside a running profile: reused as on main, never handed to the helper.
  staged_file_open: () => launch({ staged: "file", engine: "running" }),
  // #1052: the lock names a live process that is not the profile's engine: settled as a lock left by a crash.
  staged_plain_reused_pid: () => launch({ staged: true, settle: undone, engine: "reused" }),
  staged_plain_other_profile: () => launch({ staged: true, settle: undone, engine: "other_profile" }),
  staged_plain_content_process: () => launch({ staged: true, settle: undone, engine: "content" }),
  staged_plain_zombie: () => launch({ staged: true, settle: undone, engine: "zombie" }),
  staged_unlocked_zombie: () => launch({ lock: "unlocked", staged: true, settle: undone, engine: "zombie" }),
  // ...and one that may be its engine is still reused as it is, without the helper.
  staged_plain_zombie_leader: () => launch({ staged: true, settle: undone, engine: "zombie_leader" }),
  staged_plain_unnamed_engine: () => launch({ staged: true, settle: undone, engine: "unnamed" }),
  staged_plain_wrapper: () => launch({ staged: true, settle: undone, engine: "wrapper" }),
  // #1074 review: what the command line alone cannot tell, and what cannot be read about a live process, keeps it for
  // the engine, a literal " (deleted)" name included (the Shell cannot tell it apart); only a process reaped meanwhile
  // does not.
  staged_plain_retargeted: () => launch({ staged: true, settle: undone, engine: "retargeted" }),
  staged_plain_install_path: () => launch({ staged: true, settle: undone, engine: "install_path" }),
  staged_plain_long_wrapper: () => launch({ staged: true, settle: undone, engine: "long_wrapper" }),
  staged_plain_lossy: () => launch({ staged: true, settle: undone, engine: "lossy" }),
  staged_plain_lock_time_unread: () => launch({ staged: true, settle: undone, engine: "reused", lockTimeFails: true }),
  staged_plain_literal_deleted: () => launch({ staged: true, settle: undone, engine: "literal_deleted" }),
  staged_plain_reaped: () => launch({ staged: true, settle: undone, engine: "reaped" }),
  // #1074 round 2.
  staged_plain_fork_child: () => launch({ staged: true, settle: undone, engine: "fork_child" }),
  staged_plain_fork_child_whole_title: () => launch({ staged: true, settle: undone, engine: "fork_child_whole_title" }),
  staged_plain_title_file: () => launch({ staged: true, settle: undone, engine: "title_file" }),
  staged_plain_title_exec: () => launch({ staged: true, settle: undone, engine: "title_exec" }),
  staged_plain_relative_title: () => launch({ staged: true, settle: undone, engine: "relative_title" }),
  staged_plain_removed_title: () => launch({ staged: true, settle: undone, engine: "removed_title" }),
  staged_plain_stale_other: () => launch({ staged: true, settle: undone, engine: "stale_other" }),
  staged_plain_replaced_other: () => launch({ staged: true, settle: undone, engine: "replaced_other" }),
  staged_plain_replaced_early_other: () => launch({ staged: true, settle: undone, engine: "replaced_early_other" }),
  staged_plain_custom_inline: () => launch({ staged: true, settle: undone, engine: "custom_inline" }),
  staged_plain_deleted_beside_literal: () => launch({ staged: true, settle: undone, engine: "deleted_beside_literal" }),
  staged_plain_bom: () => launch({ staged: true, settle: undone, engine: "bom" }),
  // #1074 review, round 4.
  staged_plain_renamed_lossy: () => launch({ staged: true, settle: undone, engine: "renamed_lossy" }),
  staged_plain_renamed_dot: () => launch({ staged: true, settle: undone, engine: "renamed_dot" }),
  staged_plain_renamed_slash: () => launch({ staged: true, settle: undone, engine: "renamed_slash" }),
  staged_plain_renamed_link: () => launch({ staged: true, settle: undone, engine: "renamed_link" }),
  staged_plain_renamed_other: () => launch({ staged: true, settle: undone, engine: "renamed_other" }),
  staged_plain_renamed_positional: () => launch({ staged: true, settle: undone, engine: "renamed_positional" }),
  staged_plain_renamed_no_profile: () => launch({ staged: true, settle: undone, engine: "renamed_no_profile" }),
  staged_plain_renamed_dangling: () => launch({ staged: true, settle: undone, engine: "renamed_dangling" }),
  staged_unreadable_open: () => launch({ staged: "unreadable", engine: "running" }),
};

const results = {};
const wallClock = Date.now;
// The reader converts the synthetic start ticks to wall time using Date.now(). Keep that clock with the lock ages.
Date.now = () => FIXTURE_NOW;
try {
  for (const [name, run] of Object.entries(cases)) {
    results[name] = await run();
  }
  // Each layout of tests/lib/mount_layouts.json, as the cards read it for a profile whose files read as unlocked: its
  // state is from mounted() (open, false, or an error), kept apart from the cases (#1513).
  results.layouts = {};
  // reason: what mounted() threw, which the chooser logs as the cause of its own error.
  const logError = console.error;
  for (const layout of LAYOUTS.layouts) {
    let reason = null;
    console.error = (...args) => {
      reason = args.find(arg => arg?.cause)?.cause.message ?? reason;
      logError(...args);
    };
    results.layouts[layout.name] = { ...(await cards({ lock: "unlocked", layout })), reason };
  }
  console.error = logError;
} finally {
  Date.now = wallClock;
}
process.stdout.write(JSON.stringify(results));
