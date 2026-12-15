// Runs the Shell's check in front of the engine's own profile launches (NulavioProfiles.guardLaunches, in
// browser/shell/modules/NulavioProfiles.sys.mjs) against stand-ins for the engine's profile service, the lock
// state, the Vault helper and the agent's environment, and prints, as JSON, what each case did: whether the engine's
// own launchInstance ran (never under the check: since #1334 the Shell sends or starts a profile's window too), which
// command lines went to a running instance or started a new one, whether the unlock page opened, what the Vault
// helper was asked, which error code was logged, and the bars shown in the window the menus were used from (#1464: a
// refused launch says why, in the words of the panel's error). The profile panel's switchTo() runs
// against the same stand-ins: what it answered, or the code it failed with. A profile can have an interrupted
// protection's staged files beside it (#1023, #1033), and the helper's `status` then settles it (the launcher's
// recover_interrupted), leaves it (a protection still running), or refuses. Used by
// tests/unit/test_profiles_launch.py; the real engine is exercised by tests/integration/test_vault_profiles.py
// and tests/integration/test_routing.py.
//
//     node tests/lib/profiles_launch_driver.mjs <NulavioProfiles module> <routed flag> <route-by flag>

import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { makeCmdlineStreamStandIns } from "./cmdline_stream_standin.mjs";

const flush = () => new Promise(resolve => setTimeout(resolve, 0));

// -- stand-ins for what the engine and the other Shell modules give the module ------------------------

// running: an instance of the profile answers the remote service. files: path -> "folder", "file" or "link" (a link
// to a folder), and "/proc/<pid>" for a process that is there; targets: a link's path -> what it points to (the
// engine's lock, "<ip>:+<pid>"); settle: what the helper's `status` does, once.
// exitOnSend: the profile's engine exits as a command line is sent to it (it does not answer, and its process is gone).
// processes: pid -> what /proc says of it (see PROCESSES), read by the real NulavioEngineLock.
// answersAfter (#1093): an engine started on the profile answers the remote service once this many more command lines
// sent to it have failed (its start-up); null, it never does. booting: the sends it still fails; up: it answers now.
// failMs: how long each of those failed sends takes on the Shell's clock (a loaded bus), 0 by default.
// stalls (#1093 review): the engine started on the profile has taken its bus name and never answers, so every command
// line sent to it holds the Shell until D-Bus's timeout (STALL_MS on the Shell's clock) and then fails; stalling: it
// is up. blocked: the Shell's clock at each such send.
// deletes (#1093 review): what the group's list says of the profile once the launches of a case have begun: null when
// it is deleted meanwhile (its engine exited without answering, so its lock no longer kept it), or the directory of a
// new profile that got its id; undefined, it stays. removed: true from then on.
// mounts (#1086): the mount table's lines after the root file system's (a local one); null, it cannot be read. hung: a
// folder on a mount whose server no longer answers: a look at it or below it, or through a link that leads there, would
// not return in the engine, and here is recorded in hungLooks (and fails).
const STALL_MS = 25000;
const state = { driven: false, lock: "plain", running: true, exitOnSend: false, files: new Map(), targets: new Map(), processes: new Map(), lockAges: new Map(), settle: null, answersAfter: null, booting: null, up: false, failMs: 0, stalls: false, stalling: false, blocked: [], locks: [], lockReads: 0, mounts: [], hung: null, hungLooks: [] };

const service = {
  currentProfile: { id: "current" },
  isEnabled: true,
  getProfile: async id => {
    if (state.lookupFails) {
      throw new Error("the profiles database could not be read");
    }
    if (!state.removed) {
      return { id, path: PROFILE };
    }
    return state.deletes ? { id, path: state.deletes } : null;
  },
  // The engine's own SelectableProfileService.launchInstance, which the Shell's check replaces: it runs only if a launch
  // gets through to it (`launched`). With no instance answering, it starts an engine on the profile (#1093): in the
  // cases that say when that engine answers (answersAfter), it does so as execProcess's.
  launchInstance(profile, urls) {
    state.launched.push({ id: profile.id, urls });
    if (state.stalling) {
      // Its own send first (Firefox 161's launchInstance asks a running instance through the remote service before
      // it starts one): an engine that holds the bus name and does not answer holds the Shell until D-Bus gives up.
      state.blocked.push(clock.now);
      clock.now += STALL_MS;
    }
    if (state.answersAfter !== null && !state.running && !state.up && state.booting === null) {
      state.booting = state.answersAfter;
    }
    state.stalling ||= state.stalls && !state.running;
  },
  // nsIRemoteService.sendCommandLine: throws when no instance runs with that profile.
  sendCommandLine(path, args, activate) {
    if (state.stalling) {
      state.blocked.push(clock.now);
      clock.now += STALL_MS; // the call is synchronous: nothing else runs meanwhile
      throw new Error("no reply"); // D-Bus's timeout
    }
    if (state.booting !== null) {
      if (state.booting > 0) {
        state.booting -= 1;
        clock.now += state.failMs;
        throw new Error("no running instance yet"); // started, its remote service not answering yet
      }
      state.booting = null;
      state.up = true;
    }
    if (state.up) {
      state.sent.push({ path, args, activate });
      return;
    }
    if (state.exitOnSend) {
      state.files.delete("/proc/4242");
      state.processes.delete(4242);
    }
    if (state.unmountOnSend) {
      // #1108: the profile's auto-lock watcher unmounts it now, after the Shell read it as unlocked and before an engine
      // is started on it (its grace period ended, or it was closing the profile whose engine had just exited).
      state.unmountOnSend = false;
      state.lock = "locked";
    }
    if (!state.running) {
      throw new Error("no running instance");
    }
    state.sent.push({ path, args, activate });
  },
  execProcess(args) {
    state.started.push(args);
    if (state.answersAfter !== null) {
      state.booting = state.answersAfter;
    }
    state.stalling ||= state.stalls;
  },
};

// The Shell's timers (lazy.setTimeout: how long a start stays in flight, and how often a launch that waits for it
// sends again, #1093) run on a clock of the driver's own: nothing fires until a case moves it on (tick).
const clock = { now: 0, next: 1, timers: new Map() };

/** Moves the Shell's clock on by `ms`: each timer that falls due fires in order, and what it starts runs meanwhile. */
async function tick(ms) {
  const end = clock.now + ms;
  for (;;) {
    for (let i = 0; i < 20; i++) {
      await new Promise(resolve => setImmediate(resolve)); // what the last timer started runs on, as far as it can
    }
    let due = null;
    for (const [id, timer] of clock.timers) {
      if (timer.at <= end && (!due || timer.at < due.at)) {
        due = { id, ...timer };
      }
    }
    if (!due) {
      break;
    }
    clock.timers.delete(due.id);
    clock.now = Math.max(clock.now, due.at); // a send that blocked moved it on already
    due.callback();
  }
  clock.now = Math.max(clock.now, end);
}

// The menus' reading of the engine's lock is the Shell's own module (#1052), run as it is against /proc below.
const { engineOnProfile } = await import(new URL("NulavioEngineLock.sys.mjs", pathToFileURL(process.argv[2])).href);

const stand = {
  setTimeout(callback, ms) {
    const id = clock.next++;
    clock.timers.set(id, { at: clock.now + ms, callback });
    return id;
  },
  clearTimeout(id) {
    clock.timers.delete(id);
  },
  engineOnProfile,
  NulavioAgentNetwork: { driven: () => state.driven },
  // locks (#1062): what the reads of the lock state find, one after the other, before state.lock again (the profile
  // locked between two reads). lockReads: how many reads there were.
  profileLockState: async () => {
    state.lockReads += 1;
    if (state.locks.length) {
      state.lock = state.locks.shift();
    }
    if (state.lock === "unreadable") {
      throw new Error("unreadable");
    }
    return state.lock;
  },
  NulavioVault: {
    // unlockGone: the profile was deleted (or its id given to a new one) while its lock was read, so the Vault
    // refuses a page with the link for the directory checked ("not-found").
    openUnlockPage: async (id, url, source = null, expected = null) => {
      state.unlockCalls.push([id, url, expected]);
      if (url && state.unlockGone) {
        throw Object.assign(new Error("not-found"), { code: "not-found" });
      }
      state.unlockPages.push({ id, url });
    },
  },
  // NulavioVault's holdForStart (#1108), as the Vault's tools answer it: "held" while the volume is open (read here as
  // the profile's files reading unlocked), "locked" once it is gone; holdFails: the refusal it throws, by its code
  // ("hold-busy", the helper's "busy": a change, or the watcher's own unmount, holds the state lock; #1464);
  // noTools: no tools there, "unheld". holds: each hold asked, and how many engines had been started by then.
  holdForStart: async path => {
    state.holds.push({ path, started: state.started.length });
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
  vaultHelper: async request => {
    state.helper.push(request.op);
    if (request.op === "status" && state.settle) {
      const settle = state.settle;
      state.settle = null; // once: a later `status` sees the profile as it is then
      return settle();
    }
    throw Object.assign(new Error("not here"), { code: "helper-failed" });
  },
  SelectableProfileService: service,
  ROUTED_FLAG: process.argv[3],
  ROUTE_BY_FLAG: process.argv[4],
};

globalThis.ChromeUtils = {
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
  generateQI: () => () => {},
  now: () => clock.now,
  importESModule(url) {
    if (url !== "resource://gre/modules/ctypes.sys.mjs") {
      throw new Error(`no stand-in for ${url}`);
    }
    return { ctypes };
  },
};

// #1464: the browser window used last, where a refused launch from the menus says why (null: none is open). Its
// notification box as the engine's: appendNotification puts the bar in place only after a wait (at a window's first
// bar the engine defines the bar's element first), and getNotificationWithValue sees a bar once it is there.
// bars: each bar appended in a case, with its words, and whether it is still open at the case's end.
const notificationBox = (bars = state.bars) => ({
  PRIORITY_WARNING_MEDIUM: "warning-medium",
  getNotificationWithValue: value => bars.find(bar => bar.value === value && bar.open) ?? null,
  async appendNotification(value, { label, priority }, buttons) {
    await flush();
    const bar = { value, label, priority, buttons: buttons.length, open: true };
    bar.close = () => (bar.open = false);
    bars.push(bar);
    return bar;
  },
});
const mainThread = { name: "main" };
globalThis.Services = {
  prefs: { getBoolPref: () => true, getIntPref: () => 0 },
  tm: { currentThread: mainThread },
  wm: {
    getMostRecentWindow: type => (type === "navigator:browser" ? state.window : null),
  },
};
// The Shell's own messages (its _locales), as the extension gives them to its modules: "" for a key it has none for.
const MESSAGES = JSON.parse(readFileSync(new URL("../_locales/en/messages.json", pathToFileURL(process.argv[2])), "utf8"));
globalThis.WebExtensionPolicy = {
  getByID: id =>
    id === "shell@nulavio.net" ? { extension: { localizeMessage: key => MESSAGES[key]?.message ?? "" } } : null,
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
globalThis.IOUtils = {
  exists: async path => state.files.has(path),
  readUTF8: async path => {
    if (path.startsWith("/proc/") && path !== "/proc/self/mountinfo") {
      return ""; // /proc's files stat as empty, and the engine reads no more than that without maxBytes
    }
    throw new Error(`no stand-in for ${path}`);
  },
  // /proc/uptime, /proc/<pid>/stat and /proc/<pid>/cmdline, as bytes. They stat as empty, as in the engine: read
  // without maxBytes, nothing comes back; with it, up to that many bytes.
  read: async (path, { maxBytes } = {}) => {
    let text;
    if (path === "/proc/self/mountinfo") {
      if (state.mounts === null) {
        throw new Error("Could not open the file at /proc/self/mountinfo");
      }
      text = ["22 1 8:2 / / rw,relatime shared:1 - ext4 /dev/sda2 rw", ...state.mounts].map(line => `${line}\n`).join("");
    } else if (path === "/proc/uptime") {
      text = `${BOOT_AGE / 1000} 1234.5\n`;
    } else {
      const { held, what } = proc(path);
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
  },
};
// A look at `path` that would not return in the engine (#1086): at or below the hung folder, or, when the look
// follows a link (`follows`), at a link that leads there. A process's executable (/proc/<pid>/exe) leads to its
// program's file (#1448).
function hangs(path, follows) {
  const under = at => state.hung !== null && (at === state.hung || at.startsWith(`${state.hung}/`));
  const exe = /^\/proc\/\d+\/exe$/.test(path) ? proc(path).held.exe : null;
  const leads = follows && state.files.get(path) === "link" ? (state.targets.get(path) ?? "") : exe;
  if (under(path) || (follows && leads !== null && under(leads))) {
    state.hungLooks.push(path);
    throw new Error(`a look at ${path} that does not return`);
  }
}
// readlink(2) from the C library through js-ctypes (#1448), as NulavioEngineLock declares it: a link's text, with no
// look at where it leads (the kernel gives /proc/<pid>/exe's from the process). A ssize_t comes back as a
// ctypes.Int64, which reads as a number through its text.
const ctypes = {
  default_abi: "default_abi",
  ssize_t: "ssize_t",
  size_t: "size_t",
  char: { ptr: "char.ptr" },
  open(name) {
    if (name !== "a.out") {
      throw new Error(`no stand-in for the library ${name}`);
    }
    return {
      declare(symbol, ...types) {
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
};
const cmdlineStreams = makeCmdlineStreamStandIns({
  mainThread,
  readBytes: path => {
    const { held } = proc(path);
    return new TextEncoder().encode(held.argv.map(arg => `${arg}\0`).join(""));
  },
});
// A name over 255 bytes (NAME_MAX), which lstat refuses (ENAMETOOLONG) before it looks for it, as access(F_OK) does
// (#1448).
const tooLong = path => new TextEncoder().encode(path.split("/").pop()).length > 255;
globalThis.Ci = { nsIFile: {}, ...cmdlineStreams.ci };
globalThis.Cr = { NS_ERROR_FILE_NAME_TOO_LONG: 0x80520011, NS_ERROR_FILE_NOT_FOUND: 0x80520012, ...cmdlineStreams.cr };
globalThis.Cc = {
  ...cmdlineStreams.cc,
  "@mozilla.org/timer;1": {
    createInstance: () => ({
      id: null,
      initWithCallback(cb, ms) {
        this.id = stand.setTimeout(typeof cb === "function" ? cb : () => cb.notify(this), ms);
      },
      cancel() {
        if (this.id !== null) {
          stand.clearTimeout(this.id);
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
      // As the engine's nsLocalFileUnix: exists() is access(F_OK), which follows a link (one that leads nowhere is
      // not found); isSymlink() is lstat, which reads the link itself and throws when nothing is there.
      // "unreadable": an entry whose look-up fails otherwise (EIO, a FUSE mount whose daemon is gone), access(F_OK) and
      // lstat alike.
      exists() {
        hangs(this.path, true);
        return state.files.has(this.path) && !["dangling", "unreadable"].includes(state.files.get(this.path));
      },
      isSymlink() {
        hangs(this.path, false); // lstat: the link itself
        state.onLook?.(this.path);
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
        hangs(this.path, true);
        return ["folder", "link"].includes(state.files.get(this.path));
      },
      normalize() {
        hangs(this.path, true);
      },
      get target() {
        hangs(this.path, true); // the engine's GetNativeTarget looks where it leads too (lstat), /proc/<pid>/exe's too
        if (this.path.startsWith("/proc/")) {
          return proc(this.path).held.exe;
        }
        return state.targets.get(this.path) ?? "";
      },
      get lastModifiedTimeOfLink() {
        hangs(this.path, false);
        return FIXTURE_NOW - (state.lockAges.get(this.path) ?? LOCK_AGE);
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

const { NulavioProfiles } = await import(pathToFileURL(process.argv[2]).href);
NulavioProfiles.guardLaunches();
NulavioProfiles.ensureStore = async () => {}; // the group's store is the engine's: nothing to set up here

const PROFILE = "/profiles/other";
const switchTo = () => NulavioProfiles.switchTo(7);
const STAGING = `${PROFILE}.plaintext-migrating`;

// What can hold the PID the profile's lock names (#1052). age: how long ago it started, in ms (the lock was made
// LOCK_AGE ago). The engine made the lock after it started; every other one started after the lock.
const ENGINE = "/usr/lib64/nulavio/nulavio-bin";
const NAS_ENGINE = "/mnt/nas/nulavio/nulavio-bin";
const WHOLE_TITLE = [
  `${ENGINE} -contentproc -isForBrowser -prefsHandle 0:27109 -prefMapHandle 1:301886 -jsInitHandle 2:161360`,
  "-parentBuildID 20261127145149 -sandboxReporter 3 -chrootClient 4 -ipcHandle 5",
  "-initialChannelId {cba1cac4-5f0e-4d1b-9a43-2c7e8b6d1f20} -parentPid 14362 -greomni /usr/lib64/nulavio/omni.ja",
  "-appomni /usr/lib64/nulavio/browser/omni.ja -appDir /usr/lib64/nulavio/browser 2 tab",
].join(" ");
const later = LOCK_AGE - 60e3;
const PROCESSES = {
  running: { comm: "nulavio-bin", state: "S", threads: 60, age: LOCK_AGE + 5e3, exe: ENGINE, argv: [ENGINE, "--profile", PROFILE] },
  // Crashed, not reaped yet; a leader whose first thread ended while the others run shows Z too, and is not gone.
  zombie: { comm: "nulavio-bin", state: "Z", threads: 1, age: LOCK_AGE + 5e3, exe: ENGINE, argv: [] },
  zombie_leader: { comm: "nulavio-bin", state: "Z", threads: 59, age: LOCK_AGE + 5e3, exe: ENGINE, argv: [ENGINE, "--profile", PROFILE] },
  // Later processes that got the crashed engine's PID: no engine, another profile's engine, a browser's child.
  reused: { comm: "python3", state: "S", threads: 1, age: later, exe: "/usr/bin/python3.14", argv: ["python3", "-m", "http.server"] },
  // holds: the other profile folder whose own lock names this process (it is that profile's engine), made after it
  // started.
  other_profile: {
    comm: "firefox",
    state: "S",
    threads: 60,
    age: later,
    exe: "/usr/lib64/firefox/firefox",
    argv: ["firefox", "--profile", "/profiles/personal"],
    holds: "/profiles/personal",
  },
  // #1086: the engine of a profile whose folder is on a network mount, named directly or through a link to it there.
  other_profile_nas: { comm: "firefox", state: "S", threads: 60, age: later, exe: "/usr/lib64/firefox/firefox", argv: ["firefox", "--profile", "/mnt/nas/personal"], holds: "/mnt/nas/personal" },
  other_profile_via_nas: { comm: "firefox", state: "S", threads: 60, age: later, exe: "/usr/lib64/firefox/firefox", argv: ["firefox", "--profile", "/profiles/to-nas"], holds: "/mnt/nas/personal" },
  // A fork server's child: retitled, forked with no exec since (flags: PF_FORKNOEXEC).
  content: { comm: "Isolated Web Co", state: "S", threads: 30, age: later, exe: ENGINE, argv: [`${ENGINE} -contentproc -isForBrowser 4000 tab`], flags: 0x40 },
  // #1448 review: one with a whole title, as the engine gives it. From the executable's name to the next "/" (in
  // -greomni's value) it is one entry of 268 bytes, too long to be a file's name.
  content_whole_title: { comm: "Isolated Web Co", state: "S", threads: 30, age: later, exe: ENGINE, argv: [WHOLE_TITLE], flags: 0x40 },
  // #1448: the engine program installed on a network mount: a fork server's child of it, and another profile's engine
  // (its profile's folder on the root file system).
  content_nas: { comm: "Isolated Web Co", state: "S", threads: 30, age: later, exe: NAS_ENGINE, argv: [`${NAS_ENGINE} -contentproc -isForBrowser 4000 tab`], flags: 0x40 },
  other_profile_nas_engine: { comm: "firefox", state: "S", threads: 60, age: later, exe: NAS_ENGINE, argv: ["firefox", "--profile", "/profiles/personal"], holds: "/profiles/personal" },
  // Later ones that may be on this profile stay its engine: one started without its profile in the command line
  // (the engine's start-up chooser).
  unnamed: { comm: "nulavio-bin", state: "S", threads: 60, age: later, exe: ENGINE, argv: [ENGINE] },
};

// #1086: an NFS mount, and a gocryptfs volume at the other profile's folder whose encrypted folder is `source`.
const NAS = "40 22 0:52 / /mnt/nas rw,relatime shared:30 - nfs4 nas:/export rw,vers=4.2,hard";
const volume = source => `41 22 0:53 / /profiles/personal rw,nosuid,nodev,relatime shared:31 - fuse.gocryptfs ${source} rw,user_id=1000`;

/** A launch through the engine's own path (its menus call service.launchInstance), in the given conditions. */
// staged: true (a folder), "file" or "link" at P.plaintext-migrating. engine: "running" when an engine has the
// profile open (its lock names a process that is there), "gone" when the lock was left by a crash, or another name
// of PROCESSES for what holds that PID.
function prepare(conditions) {
  const { driven = false, lock = "plain", running = true, exitOnSend = false, staged = false, settle = null, engine = null } = conditions;
  const unlockGone = Boolean(conditions.unlockGone);
  // A start an earlier case left in flight ends with that case (#1093): its timers fire now.
  for (const [id, timer] of [...clock.timers]) {
    clock.timers.delete(id);
    timer.callback();
  }
  const { answersAfter = null, failMs = 0, stalls = false } = conditions;
  Object.assign(state, { driven, lock, running, exitOnSend, settle, unlockGone, answersAfter, booting: null, up: false });
  Object.assign(state, { failMs, stalls, stalling: false, blocked: [], deletes: conditions.deletes, removed: false });
  Object.assign(state, { launched: [], sent: [], started: [], unlockPages: [], logged: [], helper: [] });
  state.unlockCalls = [];
  Object.assign(state, { holds: [], holdFails: conditions.holdFails ?? null, noTools: Boolean(conditions.noTools) });
  state.bars = [];
  state.window = conditions.noWindow ? null : { closed: false, gNotificationBox: notificationBox() };
  state.unmountOnSend = Boolean(conditions.unmountOnSend);
  Object.assign(state, { locks: [...(conditions.locks ?? [])], lockReads: 0, lookupFails: false, onLook: conditions.onLook ?? null });
  Object.assign(state, { mounts: conditions.mounts === undefined ? [] : conditions.mounts, hung: conditions.hung ?? null, hungLooks: [] });
  state.files = new Map(staged ? [[STAGING, staged === true ? "folder" : staged]] : []);
  state.targets = new Map();
  state.processes = new Map();
  state.lockAges = new Map();
  state.files.set("/profiles", "folder");
  state.files.set("/profiles/personal", "folder"); // another profile's folder
  state.files.set(PROFILE, "folder");
  // #1086: a network mount's folders, a link to one of them, and volumes' encrypted folders.
  for (const folder of ["/mnt", "/mnt/nas", "/mnt/nas/personal", "/mnt/nas/personal.cipher", "/profiles/personal.cipher"]) {
    state.files.set(folder, "folder");
  }
  state.files.set("/profiles/to-nas", "link");
  state.targets.set("/profiles/to-nas", "/mnt/nas/personal");
  // The engine program's folders (#1448: a fork server's child's title is looked up one entry at a time).
  for (const folder of ["/usr", "/usr/lib64", "/usr/lib64/nulavio"]) {
    state.files.set(folder, "folder");
  }
  if (engine) {
    state.files.set(`${PROFILE}/lock`, "link");
    state.targets.set(`${PROFILE}/lock`, "127.0.1.1:+4242");
    if (engine !== "gone") {
      state.files.set("/proc/4242", "folder");
      state.processes.set(4242, PROCESSES[engine]);
      const { holds, age } = PROCESSES[engine];
      if (holds) {
        state.files.set(`${holds}/lock`, "link");
        state.targets.set(`${holds}/lock`, "127.0.1.1:+4242");
        state.lockAges.set(`${holds}/lock`, age - 30e3);
      }
    }
  }
}

async function launch(conditions = {}, start = () => service.launchInstance({ id: "other", path: PROFILE }, conditions.urls ?? [])) {
  prepare(conditions);
  const outcome = {};
  try {
    const answer = await start();
    if (answer !== undefined) {
      outcome.answer = answer;
    }
  } catch (e) {
    outcome.error = e.code ?? String(e);
  }
  for (let i = 0; i < 10; i++) {
    await flush();
  }
  return {
    ...outcome,
    launched: state.launched.length,
    sent: state.sent,
    started: state.started,
    unlockPages: state.unlockPages.length,
    unlockCalls: state.unlockCalls,
    logged: state.logged,
    helper: state.helper,
    staged: state.files.has(STAGING),
    ...(conditions.locks ? { lockReads: state.lockReads } : {}),
    ...(conditions.lock === "unlocked" || conditions.holds ? { holds: state.holds } : {}),
    ...(conditions.hung ? { hungLooks: state.hungLooks } : {}),
    ...(state.bars.length ? { bars: shownBars() } : {}),
  };
}

/** The bars a case appended: their words, and whether each is still open. */
const shownBars = () =>
  state.bars.map(({ value, label, priority, buttons, open }) => ({ value, label, priority, buttons, open }));

// What the launcher's `status` does with a staged protection: undone (the files back at P, no P.vault), finished (the
// staged copy deleted, the profile locked), left as it is (another run holds the protection's lock), or refused
// (another file system at P; or "in-use", an engine has the profile open, #1033).
const undone = () => {
  state.files.delete(STAGING);
  state.lock = "plain";
  return { encrypted: false };
};
const finished = () => {
  state.files.delete(STAGING);
  state.lock = "locked";
  return { encrypted: true, locked: true, methods: [] };
};
const left = () => ({ encrypted: state.lock !== "plain", locked: state.lock === "locked", methods: [] });
const refused = () => {
  throw Object.assign(new Error("another file system is mounted at the profile's folder"), { code: "storage-failed" });
};
// Refused by the helper as no protection's (#1069, #1186): another user's folder or a mount at the staging path, or a
// folder there beside a P that holds files (#1131); a folder whose records match beside a protected copy that cannot be
// shown to be complete (#1181); a folder there beside a profile folder that is a file, a link or another user's (#1192).
const helperRefuses = code => () => {
  throw Object.assign(new Error("refused at the staging path"), { code });
};
// The helper's `status` fails (another file system at P) and a link is left at the staging path when it returns: the
// helper's code decides, not a second look at the entry afterwards (#1132).
const refusedThenLink = () => {
  state.files.set(STAGING, "link");
  return refused();
};
// While the profile's lock is looked at (#settled asks whether an engine has it open), the file at the staging path is
// moved away: what #settled read decides, not a second look after it (#1132).
const movedAwayWhileLooked = path => {
  if (path === `${PROFILE}/lock`) {
    state.files.delete(STAGING);
  }
};
// The person deleted the profile in Settings while `status` ran (#1062, as #1066 review, round 3 for routing), or
// deleted it and made another that got its id (`heir`, its directory): `status` then refused, or finished.
const gone = (then, heir = null) => () => {
  Object.assign(state, { removed: true, deletes: heir });
  return then();
};

// #1093: launches of the closed profile at once through the menus. `launches` are begun one after the other (with
// `between` ms of the Shell's clock after each but the last, if given), then the clock moves on by each of `steps`.
// started_at: how many engines had been started after the launches began, and after each step.
const moveTab = () => service.launchInstance({ id: "other", path: PROFILE }, ["https://example.org/moved"]);
const profileWindow = () => service.launchInstance({ id: "other", path: PROFILE }, []);
async function together(conditions, launches, { steps = [1000], between = null } = {}) {
  prepare(conditions);
  const answers = launches.map(() => null);
  for (const [i, begin] of launches.entries()) {
    Promise.resolve()
      .then(begin)
      .then(
        answer => (answers[i] = answer ?? "launched"),
        e => (answers[i] = { error: e?.code ?? String(e) })
      );
    if (between !== null && i < launches.length - 1) {
      await tick(between);
    }
  }
  await tick(0);
  state.removed = state.deletes !== undefined;
  const startedAt = [state.started.length];
  for (const ms of steps) {
    await tick(ms);
    startedAt.push(state.started.length);
  }
  const { launched, sent, started, logged, blocked } = state;
  return { answers, started_at: startedAt, launched: launched.length, sent, started, logged, blocked, now: clock.now };
}

const cases = {
  plain: () => launch(),
  // "Move tab to profile" (the engine's openTabsInProfile): the person chose that profile for these addresses.
  moved_running: () => launch({ urls: ["https://example.org/a", "https://example.org/b"] }),
  moved_cold: () => launch({ running: false, urls: ["https://example.org/moved"] }),
  moved_unlocked: () => launch({ lock: "unlocked", urls: ["https://example.org/moved"] }),
  // #1108: an unlocked profile that is not running. Held by the Vault's tools before its engine is started; its volume
  // unmounted by the watcher between the menus' look and that start, it is not started, and the launch is an unlock;
  // the hold refused otherwise, nothing is started; without the tools, it starts unheld, as before. A plain one is never
  // held.
  unlocked_cold: () => launch({ lock: "unlocked", running: false }),
  moved_unlocked_cold: () => launch({ lock: "unlocked", running: false, urls: ["https://example.org/moved"] }),
  unlocked_unmounted_before_start: () => launch({ lock: "unlocked", running: false, unmountOnSend: true }),
  moved_unlocked_unmounted_before_start: () => launch({ lock: "unlocked", running: false, unmountOnSend: true, urls: ["https://example.org/moved"] }),
  switch_unlocked_unmounted_before_start: () => launch({ lock: "unlocked", running: false, unmountOnSend: true }, switchTo),
  unlocked_hold_busy: () => launch({ lock: "unlocked", running: false, holdFails: "hold-busy" }),
  switch_unlocked_hold_busy: () => launch({ lock: "unlocked", running: false, holdFails: "hold-busy" }, switchTo),
  switch_unlocked_hold_failed: () => launch({ lock: "unlocked", running: false, holdFails: "helper-failed" }, switchTo),
  unlocked_no_tools: () => launch({ lock: "unlocked", running: false, noTools: true }),
  // #1464: each refusal of the hold from the menus, which said nothing before; a code the Shell has no words for; and
  // a refusal with no browser window to say it in.
  unlocked_hold_storage_failed: () => launch({ lock: "unlocked", running: false, holdFails: "storage-failed" }),
  unlocked_hold_hold_failed: () => launch({ lock: "unlocked", running: false, holdFails: "hold-failed" }),
  unlocked_hold_helper_failed: () => launch({ lock: "unlocked", running: false, holdFails: "helper-failed" }),
  unlocked_hold_unknown_code: () => launch({ lock: "unlocked", running: false, holdFails: "no-such-refusal" }),
  unlocked_hold_busy_no_window: () => launch({ lock: "unlocked", running: false, holdFails: "hold-busy", noWindow: true }),
  switch_unlocked_hold_storage_failed: () => launch({ lock: "unlocked", running: false, holdFails: "storage-failed" }, switchTo),
  switch_unlocked_hold_hold_failed: () => launch({ lock: "unlocked", running: false, holdFails: "hold-failed" }, switchTo),
  // #1532: the hold met a file system mounted inside the staged folder, which NulavioVault's helper says as
  // "staging-mounted-inside" from what the helper says beside "storage-failed".
  unlocked_hold_mounted_inside: () => launch({ lock: "unlocked", running: false, holdFails: "staging-mounted-inside" }),
  switch_unlocked_hold_mounted_inside: () =>
    launch({ lock: "unlocked", running: false, holdFails: "staging-mounted-inside" }, switchTo),
  plain_cold: () => launch({ running: false, holds: true }),
  locked: () => launch({ lock: "locked", urls: ["https://example.org/moved"] }),
  locked_gone: () => launch({ lock: "locked", urls: ["https://example.org/moved"], unlockGone: true }),
  unreadable: () => launch({ lock: "unreadable" }),
  agent_plain: () => launch({ driven: true }),
  agent_unlocked: () => launch({ driven: true, lock: "unlocked", urls: ["https://example.org/moved"] }),
  agent_locked: () => launch({ driven: true, lock: "locked", urls: ["https://example.org/moved"] }),
  // #1033: a protection left unsettled beside the profile. Window 1 (#1023): stopped before P.vault was written, the
  // profile reads as plain; window 2: a launcher killed during the copy, the volume still mounted, it reads as unlocked.
  // Settled by the helper's `status` first, then read again; never started while the staged files are there.
  staged_plain_undone: () => launch({ staged: true, settle: undone }),
  staged_unlocked_undone: () => launch({ lock: "unlocked", staged: true, settle: undone }),
  staged_unlocked_finished: () => launch({ lock: "unlocked", staged: true, settle: finished }),
  staged_unreadable_undone: () => launch({ lock: "unreadable", staged: true, settle: undone }),
  staged_plain_left: () => launch({ staged: true, settle: left }),
  staged_unlocked_left: () => launch({ lock: "unlocked", staged: true, settle: left }),
  staged_plain_refused: () => launch({ staged: true, settle: refused }),
  staged_tools_missing: () => launch({ staged: true }),
  // "Move tab to profile" to a staged profile: no command line is sent or started before it is settled.
  staged_moved_cold_left: () => launch({ running: false, staged: true, settle: left, urls: ["https://example.org/moved"] }),
  staged_moved_cold_undone: () => launch({ running: false, staged: true, settle: undone, urls: ["https://example.org/moved"] }),
  // Not a folder at P.plaintext-migrating: not a protection's, and not handed to the helper's undo (#1032).
  staged_file: () => launch({ staged: "file" }),
  staged_link: () => launch({ staged: "link", lock: "unlocked" }),
  // A link that leads nowhere is an entry there too, read with lstat as the launcher reads it (#1032).
  staged_dangling: () => launch({ staged: "dangling" }),
  // An entry whose look-up fails (EIO): refused, as the launcher refuses it, never taken for nothing (#1068 review).
  staged_unreadable: () => launch({ staged: "unreadable" }),
  // The profile panel and Settings (switchTo) say which of those is refused for the person to move away (#1069): a
  // file or a link; an entry that cannot be looked up may be the protection's own folder, and stays "migrating".
  switch_staged_link: () => launch({ staged: "link" }, switchTo),
  switch_staged_dangling: () => launch({ staged: "dangling" }, switchTo),
  switch_staged_unreadable: () => launch({ staged: "unreadable" }, switchTo),
  // #1186: a folder there that the helper refuses for what it is: said with that code, as the chooser says it, never
  // "migrating" (try again in a moment), which no wait helps. Locked or plain, through the panel or the menus.
  switch_staged_folder_refused: () => launch({ staged: true, settle: helperRefuses("staging-refused") }, switchTo),
  switch_staged_folder_unproven: () => launch({ staged: true, settle: helperRefuses("staging-unproven") }, switchTo),
  switch_staged_profile_folder_refused: () => launch({ staged: true, settle: helperRefuses("profile-folder-refused") }, switchTo),
  // #1493: a file system mounted inside the staged folder, the helper's "storage-failed" that NulavioVault's helper says
  // as "staging-mounted-inside": said with that code too, never "migrating".
  switch_staged_mounted_inside: () => launch({ staged: true, settle: helperRefuses("staging-mounted-inside") }, switchTo),
  switch_staged_locked_folder_refused: () => launch({ lock: "locked", staged: true, settle: helperRefuses("staging-refused") }, switchTo),
  staged_folder_refused: () => launch({ staged: true, settle: helperRefuses("staging-refused") }),
  // #1464: the menus say each of these, and a profile deleted while `status` ran ("not-found"), in the panel's words.
  staged_folder_unproven: () => launch({ staged: true, settle: helperRefuses("staging-unproven") }),
  staged_profile_folder_refused: () => launch({ staged: true, settle: helperRefuses("profile-folder-refused") }),
  staged_mounted_inside: () => launch({ staged: true, settle: helperRefuses("staging-mounted-inside") }),
  staged_deleted_refused: () => launch({ staged: true, settle: gone(refused) }),
  // Two refusals from the menus at once: the later one's bar takes the place of the first, which the engine was still
  // putting in place when it came (one bar, not two).
  refused_twice: () => launch({ staged: true, settle: left }, () => {
    service.launchInstance({ id: "other", path: PROFILE }, []);
    service.launchInstance({ id: "other", path: PROFILE }, []);
  }),
  // #1464 review: focus moves to another window while the async check runs — the bar still lands in the window where
  // the menu was used, and falls back to the newer window only if the initiating window closed meanwhile.
  refused_after_focus_change: async () => {
    const otherBars = [];
    const otherWin = { closed: false, gNotificationBox: notificationBox(otherBars) };
    const r = await launch({ staged: true, settle: left }, () => {
      service.launchInstance({ id: "other", path: PROFILE }, []);
      state.window = otherWin;
    });
    return { ...r, otherBars: otherBars.map(({ value, label, priority, buttons, open }) => ({ value, label, priority, buttons, open })) };
  },
  refused_after_origin_closed: async () => {
    const otherBars = [];
    const otherWin = { closed: false, gNotificationBox: notificationBox(otherBars) };
    const r = await launch({ staged: true, settle: left }, () => {
      const origin = state.window;
      service.launchInstance({ id: "other", path: PROFILE }, []);
      origin.closed = true;
      state.window = otherWin;
    });
    return { ...r, otherBars: otherBars.map(({ value, label, priority, buttons, open }) => ({ value, label, priority, buttons, open })) };
  },
  // Any other code of the helper's is no word for the person to act on: "migrating", as before.
  switch_staged_other_code: () => launch({ staged: true, settle: helperRefuses("in-use") }, switchTo),
  // #1132: #settled's own reading, or the helper's code, decides; a second look-up after it does not.
  switch_staged_refused_then_link: () => launch({ staged: true, settle: refusedThenLink }, switchTo),
  switch_staged_file_moved_meanwhile: () => launch({ staged: "file", onLook: movedAwayWhileLooked }, switchTo),
  // Already open (an earlier launch from these menus, say): reused as on main, as the chooser does (#1028), so the
  // helper's undo never runs under its engine. A lock left by a crash is no engine: that profile is settled as any.
  staged_plain_open: () => launch({ staged: true, settle: undone, engine: "running" }),
  staged_moved_open: () => launch({ lock: "unlocked", staged: true, settle: undone, engine: "running", urls: ["https://example.org/moved"] }),
  staged_file_open: () => launch({ staged: "file", engine: "running" }),
  staged_unreadable_open: () => launch({ staged: "unreadable", engine: "running" }),
  staged_plain_stale_lock: () => launch({ staged: true, settle: undone, engine: "gone" }),
  // #1043 review: open when it was looked at, its engine does not answer when it is reached (it exited, or its remote
  // service is not there). Nothing is started beside a lock that still names a live process; once the process is
  // gone, the profile is settled as any.
  staged_plain_open_silent: () => launch({ staged: true, settle: undone, engine: "running", running: false }),
  staged_moved_open_silent: () => launch({ lock: "unlocked", staged: true, settle: undone, engine: "running", running: false, urls: ["https://example.org/moved"] }),
  staged_plain_open_exits: () => launch({ staged: true, settle: undone, engine: "running", running: false, exitOnSend: true }),
  staged_moved_open_exits_left: () => launch({ staged: true, settle: left, engine: "running", running: false, exitOnSend: true, urls: ["https://example.org/moved"] }),
  // #1043 review, round 3: a lock that names a live process beside a profile that reads as locked or cannot be read
  // is no engine on it; no unlock page opens either, whose `status` would reach the undo (#1032).
  staged_file_open_locked: () => launch({ lock: "locked", staged: "file", engine: "running" }),
  staged_plain_open_locked: () => launch({ lock: "locked", staged: true, settle: undone, engine: "running" }),
  staged_plain_open_unreadable: () => launch({ lock: "unreadable", staged: true, settle: undone, engine: "running" }),
  // #1052: the lock names a live process that is not the profile's engine (no instance answers for the profile):
  // settled as a lock left by a crash, then started.
  staged_plain_reused_pid: () => launch({ staged: true, settle: undone, engine: "reused", running: false }),
  staged_plain_other_profile: () => launch({ staged: true, settle: undone, engine: "other_profile", running: false }),
  staged_plain_content_process: () => launch({ staged: true, settle: undone, engine: "content", running: false }),
  staged_plain_content_whole_title: () => launch({ staged: true, settle: undone, engine: "content_whole_title", running: false }),
  staged_plain_zombie: () => launch({ staged: true, settle: undone, engine: "zombie", running: false }),
  staged_moved_reused_pid: () => launch({ lock: "unlocked", staged: true, settle: undone, engine: "reused", running: false, urls: ["https://example.org/moved"] }),
  staged_locked_reused_pid: () => launch({ lock: "locked", staged: true, settle: finished, engine: "reused", urls: ["https://example.org/moved"] }),
  // #1086: another profile's folder on a network mount whose server no longer answers is not looked at (a look would
  // hold the Shell's main thread), named directly, through a link, or as a volume's encrypted folder: the process is
  // kept for the engine. One on a volume whose encrypted folder is local is looked at, and is another profile's engine;
  // so is one in a folder of that name on the root file system (no mount there). A mount table that cannot be read
  // keeps it.
  staged_plain_other_profile_hung_mount: () => launch({ staged: true, settle: undone, engine: "other_profile_nas", running: false, mounts: [NAS], hung: "/mnt/nas" }),
  staged_plain_other_profile_link_to_hung_mount: () => launch({ staged: true, settle: undone, engine: "other_profile_via_nas", running: false, mounts: [NAS], hung: "/mnt/nas" }),
  staged_plain_other_profile_on_hung_volume: () => launch({ staged: true, settle: undone, engine: "other_profile", running: false, mounts: [NAS, volume("/mnt/nas/personal.cipher")], hung: "/mnt/nas" }),
  staged_plain_other_profile_on_volume: () => launch({ staged: true, settle: undone, engine: "other_profile", running: false, mounts: [volume("/profiles/personal.cipher")] }),
  staged_plain_other_profile_on_local_folder: () => launch({ staged: true, settle: undone, engine: "other_profile_nas", running: false }),
  staged_plain_other_profile_no_table: () => launch({ staged: true, settle: undone, engine: "other_profile", running: false, mounts: null }),
  // #1448: the engine program itself on a network mount whose server no longer answers. Its path is read from
  // /proc/<pid>/exe with no look at its file, and a fork server's child's title, which starts with it, is not looked
  // up there: the child is kept for the engine, as it is on a mount that answers but is not local, and when the mount
  // table cannot be read. Another profile's engine run from there, whose profile's folder is local, is still told apart.
  staged_plain_content_on_hung_mount: () => launch({ staged: true, settle: undone, engine: "content_nas", running: false, mounts: [NAS], hung: "/mnt/nas" }),
  staged_plain_content_on_network_mount: () => launch({ staged: true, settle: undone, engine: "content_nas", running: false, mounts: [NAS] }),
  staged_plain_content_no_table: () => launch({ staged: true, settle: undone, engine: "content", running: false, mounts: null }),
  staged_plain_other_profile_engine_on_hung_mount: () => launch({ staged: true, settle: undone, engine: "other_profile_nas_engine", running: false, mounts: [NAS], hung: "/mnt/nas" }),
  // ...and one that may be its engine still holds it back when it does not answer.
  staged_plain_zombie_leader: () => launch({ staged: true, settle: undone, engine: "zombie_leader", running: false }),
  staged_plain_unnamed_engine: () => launch({ staged: true, settle: undone, engine: "unnamed", running: false }),
  // The profile panel and Settings (switchTo): settled before the lock state is read, and a refusal is an error they
  // show, not "launched" (#1043 review).
  switch_plain: () => launch({}, switchTo),
  switch_locked: () => launch({ lock: "locked" }, switchTo),
  switch_staged_locked_undone: () => launch({ lock: "locked", staged: true, settle: undone }, switchTo),
  switch_staged_left: () => launch({ staged: true, settle: left }, switchTo),
  switch_staged_tools_missing: () => launch({ staged: true }, switchTo),
  switch_staged_file: () => launch({ staged: "file" }, switchTo),
  switch_staged_open_silent: () => launch({ staged: true, settle: undone, engine: "running", running: false }, switchTo),
  switch_staged_reused_pid: () => launch({ staged: true, settle: undone, engine: "reused", running: false }, switchTo),
  switch_staged_zombie: () => launch({ staged: true, settle: undone, engine: "zombie", running: false }, switchTo),
  // #1062: what switchTo() answers is what was done. The profile locked between its look and the launch: one reading
  // decides, and the panel is told "locked" rather than "launched" beside an unlock page it did not ask for.
  switch_locks_meanwhile: () => launch({ locks: ["plain", "locked"] }, switchTo),
  switch_unreadable: () => launch({ lock: "unreadable" }, switchTo),
  // A staged profile whose lock names a live process and that reads as locked or cannot be read: the guard's refusal
  // ("migrating", no unlock page), not "locked" or the lock state's own error (#1043 review, round 3).
  switch_staged_open_locked: () => launch({ lock: "locked", staged: true, settle: undone, engine: "running" }, switchTo),
  switch_staged_open_unreadable: () => launch({ lock: "unreadable", staged: true, settle: undone, engine: "running" }, switchTo),
  // Deleted (or its id given to a new profile) while the helper's `status` ran: "not-found", not "migrating" or
  // "locked" (#1062, comments).
  switch_staged_deleted_refused: () => launch({ staged: true, settle: gone(refused) }, switchTo),
  switch_staged_heir_refused: () => launch({ staged: true, settle: gone(refused, "/profiles/new") }, switchTo),
  switch_staged_deleted_finished: () => launch({ staged: true, settle: gone(finished) }, switchTo),
  // The group's list cannot be read after a refusal: nothing confirms the profile is gone, and the refusal stays.
  switch_staged_refused_lookup_fails: () => launch({ staged: true, settle: () => ((state.lookupFails = true), refused()) }, switchTo),
  // Its engine exits as it is reached, and `status` then finishes the protection: read again, the profile is locked,
  // and the panel is told so, with no unlock page, on that second reading too.
  switch_staged_open_exits_finished: () =>
    launch({ staged: true, settle: finished, engine: "running", running: false, exitOnSend: true }, switchTo),
  // #1093: "Move tab to profile" twice while the profile is closed: one engine, and the second tab waits for it.
  moved_twice: () => together({ running: false, answersAfter: 1 }, [moveTab, moveTab]),
  // Its engine never answers (it exited at start-up): the second waits until the deadline, then starts one itself.
  moved_twice_never_answers: () => together({ running: false }, [moveTab, moveTab], { steps: [14000, 2000] }),
  // Its window, from the menus or the profile panel (switchTo), while a moved tab is starting it: not started again,
  // but asked for once the engine answers.
  window_while_starting: () => together({ running: false, answersAfter: 1 }, [moveTab, profileWindow], { between: 0 }),
  switch_while_starting: () => together({ running: false, answersAfter: 1 }, [moveTab, switchTo], { between: 0 }),
  // #1093 review: the other way round. Its window starts the engine (the Shell's own start since #1334), and a moved
  // tab, its window again or the profile panel's "Open" meanwhile waits for it instead of starting a second one.
  moved_while_window_starts: () => together({ running: false, answersAfter: 1 }, [profileWindow, moveTab], { between: 0 }),
  window_twice: () => together({ running: false, answersAfter: 1 }, [profileWindow, profileWindow]),
  switch_twice: () => together({ running: false, answersAfter: 1 }, [switchTo, switchTo]),
  // The engine it started never answers: the moved tab waits until the deadline, then starts one itself.
  moved_while_window_never_answers: () =>
    together({ running: false }, [profileWindow, moveTab], { between: 0, steps: [14000, 2000] }),
  // #1106: a launch that checks the profile before it starts an engine (routing reads its lock state again there),
  // while a tab moved meanwhile starts it: no second start after the check, and that launch is sent to the engine.
  checked_while_moved_starts: () =>
    together(
      { running: false, answersAfter: 1 },
      [() => NulavioProfiles.sendOrStart(PROFILE, ["--checked"], true, () => new Promise(resolve => stand.setTimeout(resolve, 100))), moveTab],
      { between: 0 }
    ),
  // Its engine running already: the window is brought forward, and the moved tab is sent there at once.
  moved_after_window_running: () => together({ running: true }, [profileWindow, moveTab], { between: 0, steps: [] }),
  // #1334: its window brought forward from the menus or the profile panel (its engine running), the profile then
  // closed within the 15 s, and launched again: its window, a moved tab or the panel's "Open" starts it at once.
  window_forward_then_closed: () => forwardThenClosed(profileWindow, profileWindow),
  window_forward_then_moved: () => forwardThenClosed(profileWindow, moveTab),
  switch_forward_then_closed: () => forwardThenClosed(switchTo, switchTo),
  // #1093 review: the engine it started has taken its bus name and never answers, so each send holds the Shell for
  // D-Bus's timeout. Three tabs moved there: the two that wait for the start do not each send to it again and again.
  moved_thrice_stalls: () => together({ running: false, stalls: true }, [moveTab, moveTab, moveTab], { steps: [200000] }),
  // A send that failed slowly on a loaded bus (300 ms, twice) while the engine starts: the second tab still waits for
  // that engine, and is sent there once it answers.
  // #1093 review: the profile is deleted (or its id given to a new profile elsewhere) while the second tab waits for its
  // first engine, which exited without answering. Read again at the deadline, nothing is started at the old directory,
  // where the engine would make a new, empty profile.
  moved_twice_deleted: () => together({ running: false, deletes: null }, [moveTab, moveTab], { steps: [16000] }),
  moved_twice_heir: () => together({ running: false, deletes: "/profiles/new" }, [moveTab, moveTab], { steps: [16000] }),
  switch_while_starting_deleted: () =>
    together({ running: false, deletes: null }, [moveTab, switchTo], { between: 0, steps: [16000] }),
  moved_twice_slow_bus: () => together({ running: false, answersAfter: 2, failMs: 300 }, [moveTab, moveTab], { steps: [5000] }),
  // #1093 review, round 2: the mark a slow send leaves (STALL_FACTOR) outlived the engine that did not answer. Kept
  // last: the module's marks are not reset between cases, and each of these ends past any it left.
  // That engine went away; a launch found nothing at the name at once and started a healthy one; a second launch
  // stayed quiet for the old mark and was told "waited" at the 15 s deadline, its engine having answered long before.
  stalled_then_healthy: () =>
    afterStall(async () => {
      Object.assign(state, { stalls: false, stalling: false, answersAfter: 2, booting: null, up: false });
      const c = begin(["--c"]);
      await tick(0);
      return [c, begin(["--d"])];
    }),
  // That engine answers again, and its window from the menus reaches it (the Shell's own send since #1334, which holds
  // nothing): a tab moved there meanwhile is sent there, not held until the deadline.
  stalled_then_window: () =>
    afterStall(async () => {
      Object.assign(state, { stalls: false, stalling: false, running: true });
      profileWindow();
      await tick(0);
      return [begin(["--moved"])];
    }),
  // It still does not answer: its window's send blocks and the Shell starts another engine, held as a start in flight,
  // and the tab moved there meanwhile sends nothing more to it.
  stalled_window_still_stalls: () =>
    afterStall(async () => {
      profileWindow();
      await tick(0);
      return [begin(["--moved"])];
    }),
};

/**
 * #1334: `first` brings the running profile's window forward; its engine then exits (its last window closed) and,
 * a second later, `next` launches the profile again. forward: what `first` sent and started; started_at: how many
 * engines had been started once `next` began, and a second after that. The clock then moves on far past the 15 s, so
 * nothing this case left waiting runs into the next one.
 */
async function forwardThenClosed(first, next) {
  prepare({ running: true });
  const answers = [null, null];
  const answered = i => [a => (answers[i] = a ?? "launched"), e => (answers[i] = { error: e?.code ?? String(e) })];
  Promise.resolve().then(first).then(...answered(0));
  await tick(0);
  const forward = { sent: structuredClone(state.sent), started: structuredClone(state.started) };
  state.running = false; // closed: nothing answers for the profile now
  await tick(1000);
  Promise.resolve().then(next).then(...answered(1));
  await tick(0);
  const startedAt = [state.started.length];
  await tick(1000);
  startedAt.push(state.started.length);
  const { launched, sent, started, logged } = state;
  const result = { answers, forward, started_at: startedAt, launched: launched.length, sent, started, logged };
  const recorded = structuredClone(result);
  await tick(200000);
  return recorded;
}

/** sendOrStart(PROFILE, args) begun now: what it answered, and how long after it began (the Shell's clock). */
function begin(args) {
  const began = clock.now;
  const record = { args, answer: null, after: null };
  NulavioProfiles.sendOrStart(PROFILE, args).then(answer => Object.assign(record, { answer, after: clock.now - began }));
  return record;
}

// An engine started on the profile that holds its bus name and never answers: a launch starts it, a second one's send
// blocks for D-Bus's timeout (the mark) and it waits until the deadline. Then `then` changes the engine and begins the
// launches the case looks at; the clock moves on 20 s, then far past any mark.
async function afterStall(then) {
  prepare({ running: false, stalls: true });
  const a = begin(["--a"]);
  await tick(0);
  const stalled = [a, begin(["--b"])];
  await tick(1000);
  const looked = await then();
  await tick(20000);
  const { sent, started, launched, blocked, logged } = state;
  const result = { stalled, looked, sent, started: started.length, launched: launched.length, blocked, logged };
  await tick(200000);
  return structuredClone(result);
}

const results = {};
const wallClock = Date.now;
// The reader converts the synthetic start ticks to wall time using Date.now(). Keep that clock with the lock ages.
Date.now = () => FIXTURE_NOW;
try {
  for (const [name, run] of Object.entries(cases)) {
    results[name] = await run();
  }
} finally {
  Date.now = wallClock;
}
process.stdout.write(JSON.stringify(results));
