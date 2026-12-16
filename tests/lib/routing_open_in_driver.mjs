// Runs NulavioRouting.openIn (browser/shell/modules/NulavioRouting.sys.mjs: the link menu's "Open link in profile",
// the ask and blocked pages' choices, the held-back address after an unlock) against stand-ins for the engine's
// profile service, the lock state and the agent's environment, and prints, as JSON, what each case did: the
// command lines it sent to a running instance or started a new engine with, and its answer or error code. Then the
// command line it sent is handed to the receiving side (NulavioRouting.handleCommandLine), to show whether that
// profile tracks the tab as a routed arrival (the band's "Aberto pela sua regra" notice, D-UX19) or not. Used by
// tests/unit/test_routing_open_in.py; the real engine is exercised by tests/integration/test_routing.py.
//
// A profile id can be reused: a profile deleted, and a new one that got its id (#1105). Rules carry the destination's
// path since then, openIn and the Vault's calls for the unlock page take the path the caller checked, and the unlock
// page's held link holds it: the real NulavioVault module runs here too, its helper played by `callTool`.
//
// A profile can have an interrupted protection's staged files beside it (#1023, #1040): openIn and a rule's launch
// (NulavioRouting.routeNavigation, the address bar's way to a rule) then read it through the real NulavioProfiles
// module (settledForLaunch, the menus' and the chooser's reading), whose Vault helper `status` settles it, leaves it or
// refuses, as tests/lib/profiles_launch_driver.mjs plays it for the menus. Each case also says what the helper was
// asked, which Nulavio pages opened (the unlock page, the blocked page) and what was logged.
//
//     node tests/lib/routing_open_in_driver.mjs <NulavioRouting module> <NulavioRouter module> <NulavioProfiles module>
//         <NulavioVault module> <what>
//
// <what>: the launcher's storage.MOUNTED_INSIDE, as the helper writes it beside "storage-failed" (#1493, #1532).

import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { makeCmdlineStreamStandIns } from "./cmdline_stream_standin.mjs";

// -- stand-ins for what the engine and the other Shell modules give the module ------------------------

// running: an instance of the profile answers the remote service. files: path -> "folder", "file" or "link" (a link
// to a folder), and "/proc/<pid>" for a process that is there; targets: a link's path -> what it points to (the
// engine's lock, "<ip>:+<pid>"); settle: what the helper's `status` does, once. exitOnSend: the profile's engine exits
// as a command line is sent to it (it does not answer, and its process is gone). runningPaths: when set, only the
// profiles at these paths answer the remote service (a command line with links for two destinations).
// processes: pid -> what /proc says of it (ENGINE below), read by the real NulavioEngineLock (#1052).
// answersAfter (#1093): an engine started on a profile answers the remote service once this many more command lines
// sent to it have failed (its start-up); null, it never does (the cases before #1093). booting: path -> the sends it
// still fails; up: the paths whose started engine answers now. lockOnSend (#1106): the profile's engine exits as a
// command line is sent to it, and its Vault locks the profile then (the lock state reads "locked" from that send on).
// onLockRead (#1106 review): called with the count of lock-state reads so far as each read is made, before it
// answers (a profile deleted in Settings while that read is pending); lockReads: that count.
const state = { driven: false, lock: "plain", running: true, exitOnSend: false, files: new Map(), targets: new Map(), processes: new Map(), settle: null, answersAfter: null, booting: new Map(), up: new Set() };

// The group's profiles, as each case starts with them (reset): a case's `status` may delete one meanwhile.
const PROFILES = [
  [1, { id: 1, path: "/profiles/current" }],
  [2, { id: 2, path: "/profiles/other" }],
  [3, { id: 3, path: "/profiles/third" }],
];
const profiles = new Map(PROFILES);

const service = {
  currentProfile: profiles.get(1),
  initialized: true,
  async init() {},
  async getProfile(id) {
    if (state.lookupFails) {
      throw new Error("the profiles database could not be read");
    }
    return profiles.get(id) ?? null;
  },
  // nsIRemoteService.sendCommandLine: throws when no instance runs with that profile.
  sendCommandLine(path, args, activate) {
    state.calls.push(`send ${path}`);
    if (state.lockOnSend) {
      state.lock = "locked";
    }
    if (state.booting.has(path)) {
      const left = state.booting.get(path);
      if (left > 0) {
        state.booting.set(path, left - 1);
        throw new Error("no running instance yet"); // started, its remote service not answering yet
      }
      state.booting.delete(path);
      state.up.add(path);
    }
    if (state.up.has(path)) {
      state.sent.push({ path, args, activate });
      return;
    }
    if (state.runningPaths) {
      if (!state.runningPaths.has(path)) {
        throw new Error("no running instance");
      }
      state.sent.push({ path, args, activate });
      return;
    }
    if (state.exitOnSend) {
      state.files.delete("/proc/4242");
      state.processes.delete(4242);
    }
    if (!state.running) {
      throw new Error("no running instance");
    }
    state.sent.push({ path, args, activate });
  },
  execProcess(args) {
    state.calls.push(`start ${args[1]}`);
    if (state.startFails) {
      throw new Error("could not start");
    }
    state.started.push(args);
    if (state.answersAfter !== null) {
      state.booting.set(args[1], state.answersAfter);
    }
  },
  // The engine's own launchInstance, under the Shell's check in front of it (NulavioProfiles.guardLaunches) once a
  // case turns it on: the menus' way of starting a profile, beside routing's (#1093). Under the check, the Shell sends
  // or starts every launch itself (a profile's window too since #1334), so this runs only if the check lets it through.
  // With no instance answering, it starts an engine on the profile: in the cases that say when that engine answers
  // (answersAfter), it does so as execProcess's.
  launchInstance(profile, urls) {
    state.calls.push(`launchInstance ${profile.path}`);
    state.launched.push({ path: profile.path, urls });
    const { path } = profile;
    const answering = state.runningPaths ? state.runningPaths.has(path) : state.running;
    if (state.answersAfter !== null && !answering && !state.booting.has(path) && !state.up.has(path)) {
      state.booting.set(path, state.answersAfter);
    }
  },
};

// The Shell's timers (NulavioProfiles' lazy.setTimeout: how long a start stays in flight, and how often a launch that
// waits for it sends again, #1093) run on a clock of the driver's own: nothing fires until a case moves it on (tick).
const clock = { now: 0, next: 1, timers: new Map() };

// The menus' reading of the engine's lock is the Shell's own module (#1052), run as it is against /proc below.
const { engineOnProfile } = await import(new URL("NulavioEngineLock.sys.mjs", pathToFileURL(process.argv[4])).href);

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
  // The engine's windows as BrowserContentHandler picks one for a link from the remote service (#1377): none unless a
  // case opens one (startingWindow below), so the other cases see the engine open their links at once, as before.
  BrowserWindowTracker: {
    getTopWindow: () => (state.topWindow && !state.topWindow.closed ? state.topWindow : null),
    getPendingWindow: () => state.pendingWindow,
  },
  NulavioAgentNetwork: { driven: () => state.driven },
  profileLockState: async () => {
    state.lockReads += 1;
    state.onLockRead?.(state.lockReads);
    return state.lock;
  },
  SelectableProfileService: service,
  PrivateBrowsingUtils: { permanentPrivateBrowsing: false },
  vaultHelper: async request => {
    state.helper.push(request.op);
    state.calls.push(`helper ${request.op}`);
    if (request.op === "status" && state.settle) {
      const settle = state.settle;
      state.settle = null; // once: a later `status` sees the profile as it is then
      return settle();
    }
    throw Object.assign(new Error("not here"), { code: "helper-failed" });
  },
  // The Vault module's own helper call (unlock, phone): `tool` says what it was asked; onTool plays the answer.
  callTool: async (_args, request) => {
    state.tool.push(request.op);
    return state.onTool ? state.onTool(request) : {};
  },
  // NulavioProfiles, NulavioRouting: the real modules, loaded below.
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
  now: () => clock.now, // the Shell's clock (NulavioProfiles times its sends to a profile's engine, #1093 review)
};

// What the receiving engine shows of its windows: one open window whose tab strip the arrival tracking listens to.
// tabOpen: the TabOpen listeners it holds, so that a case can open the routed tab (arrivedBy, the band's notice).
const tabOpen = new Set();
const tabStrip = {
  addEventListener(type, listener) {
    state.listened.push(type);
    if (type === "TabOpen") {
      tabOpen.add(listener);
    }
  },
  removeEventListener(type, listener) {
    tabOpen.delete(listener);
  },
};
const windows = [{ closed: false, gBrowser: { tabContainer: tabStrip } }];

class URI {
  constructor(spec) {
    const url = new URL(spec);
    this.scheme = url.protocol.slice(0, -1);
    this.spec = url.href;
    this.asciiHost = url.hostname;
    this.displayHost = url.hostname;
  }
}
const uri = spec => new URI(spec);

class FileURL {}

const mainThread = { name: "main" };
const cmdlineStreams = makeCmdlineStreamStandIns({
  mainThread,
  readBytes: path => {
    const { held } = proc(path);
    return new TextEncoder().encode(held.argv.map(arg => `${arg}\0`).join(""));
  },
});

globalThis.Ci = {
  nsIURI: URI,
  nsIFileURL: FileURL,
  nsIFile: {},
  nsITimer: { TYPE_ONE_SHOT: 0 },
  nsICommandLine: { STATE_INITIAL_LAUNCH: 0, STATE_REMOTE_AUTO: 1 },
  nsICommandLineHandler: {},
  nsIBrowserDOMWindow: { OPEN_NEWTAB: 3, OPEN_EXTERNAL: 2 },
  ...cmdlineStreams.ci,
};
globalThis.Cr = { NS_ERROR_FILE_NAME_TOO_LONG: 0x80520011, NS_ERROR_FILE_NOT_FOUND: 0x80520012, ...cmdlineStreams.cr };
// Cu.createCommandLine: the command line the module hands to the browser's own handler (#1377), as the engine makes it.
// engineDirs: the working directory it was given (its path), against which the engine resolves a relative value.
globalThis.Cu = {
  createCommandLine(args, workingDir, commandState) {
    state.engineLines.push([...args]);
    state.engineDirs.push(workingDir?.path ?? null);
    const made = commandLine(args, { initial: commandState === Ci.nsICommandLine.STATE_INITIAL_LAUNCH, dir: workingDir });
    made.QueryInterface = () => made;
    return made;
  },
};
globalThis.Cc = {
  ...cmdlineStreams.cc,
  "@mozilla.org/timer;1": { createInstance: () => ({ initWithCallback() {}, cancel() {} }) },
  // The browser's own command-line handler (BrowserContentHandler), handed a command line by the module alone (#1377).
  "@mozilla.org/browser/clh;1": { getService: () => ({ handle: cmdLine => engineHandles(cmdLine.left, "handler") }) },
  "@mozilla.org/file/local;1": {
    createInstance: () => ({
      initWithPath(path) {
        this.path = path;
      },
      exists() {
        return state.files.has(this.path);
      },
      // As the engine's nsLocalFileUnix: isSymlink() is lstat, which throws when nothing is there (#1068).
      isSymlink() {
        if (!state.files.has(this.path)) {
          throw Object.assign(new Error("NS_ERROR_FILE_NOT_FOUND"), { result: Cr.NS_ERROR_FILE_NOT_FOUND });
        }
        return state.files.get(this.path) === "link";
      },
      isDirectory() {
        return ["folder", "link"].includes(state.files.get(this.path));
      },
      normalize() {},
      get target() {
        if (this.path.startsWith("/proc/")) {
          return proc(this.path).held.exe;
        }
        return state.targets.get(this.path) ?? "";
      },
      get lastModifiedTimeOfLink() {
        return Date.now() - LOCK_AGE;
      },
    }),
  },
};
// /proc as the engine's lock reader sees it (as tests/lib/profiles_launch_driver.mjs plays it): booted BOOT_AGE ms
// ago, the lock made LOCK_AGE ms ago, and the profile's engine started before it, with the profile in its command line.
const BOOT_AGE = 1e7;
const LOCK_AGE = 6e5;
const ENGINE_EXE = "/usr/lib64/nulavio/nulavio-bin";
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
  // /proc/uptime, /proc/<pid>/stat and /proc/<pid>/cmdline, as bytes, up to maxBytes.
  read: async (path, { maxBytes } = {}) => {
    let text;
    if (path === "/proc/uptime") {
      text = `${BOOT_AGE / 1000} 1234.5\n`;
    } else {
      const { held, what } = proc(path);
      if (what === "stat") {
        const ticks = Math.round((BOOT_AGE - held.age) / 10);
        const after = Array.from({ length: 16 }, () => "0"); // fields 4 to 19
        text = `4242 (nulavio-bin) S ${after.join(" ")} 60 0 ${ticks} 0 0\n`;
      } else if (what === "cmdline") {
        text = held.argv.map(arg => `${arg}\0`).join("");
      } else {
        throw new Error(`no stand-in for ${path}`);
      }
    }
    return new TextEncoder().encode(text).slice(0, maxBytes ?? 0);
  },
};
globalThis.PathUtils = {
  join: (...parts) => parts.join("/"),
  parent: path => path.split("/").slice(0, -1).join("/"),
  filename: path => path.split("/").pop(),
};

// The rules: bank.example opens in the other profile (id 2), mail.example in the third (id 3). The address bar's
// navigations and the command lines from other apps are routed by them.
// These are rules from before #1105, with no path: they keep working as before. A case can give rules of its own.
const RULES = JSON.stringify([
  { id: "bank", match: "host", value: "bank.example", action: "open-in", profileId: 2 },
  { id: "mail", match: "host", value: "mail.example", action: "open-in", profileId: 3 },
]);
const PREFS = { "browser.profiles.created": true, "nulavio.routing.rules": RULES };

let uuids = 0;
// The window Nulavio pages open in: which of them opened (the unlock page, the blocked page), and every tab opened
// there in order (opened: a Nulavio page by its path, a site by its address).
const window = {
  delayedStartupPromise: Promise.resolve(),
  openTrustedLinkIn(url) {
    const page = new URL(url);
    state.opened.push(page.protocol === "moz-extension:" ? page.pathname.slice(1) : url);
    state.pages.push(page.pathname.slice(1));
    const id = page.searchParams.get("h"); // why the link is held there (the blocked page's reason), if it is
    const held = id ? NulavioRouting.held(id, page.pathname.slice(1)) : null;
    state.why.push(held?.why ?? null);
    state.codes.push(held?.code ?? null); // the refusal the blocked page says (#1389), if it holds one
    state.holds.push(held ? { p: held.p, path: held.path ?? null } : null); // the profile the page is bound to
  },
};
globalThis.WebExtensionPolicy = { getByID: () => ({ getURL: page => `moz-extension://shell/${page}` }) };

globalThis.Services = {
  tm: { currentThread: mainThread },
  io: { newURI: uri },
  scriptSecurityManager: { getSystemPrincipal: () => ({ system: true }) },
  // This instance's profile folder, as the new tab's "Você está em" line reads its protection (NulavioProfiles.here).
  dirsvc: { get: () => ({ path: service.currentProfile.path }) },
  eTLD: { getBaseDomainFromHost: host => host.split(".").slice(-2).join(".") },
  uriFixup: { FIXUP_FLAG_FIX_SCHEME_TYPOS: 0, getFixupURIInfo: value => ({ preferredURI: uri(value) }) },
  prefs: {
    getBoolPref: (name, fallback) => PREFS[name] ?? fallback,
    getIntPref: (name, fallback) => PREFS[name] ?? fallback,
    getStringPref: (name, fallback) => PREFS[name] ?? fallback,
  },
  // A new id each time: the held-link store keys its records by it (held_budget).
  uuid: { generateUUID: () => ({ toString: () => `{00000000-0000-0000-0000-${String(++uuids).padStart(12, "0")}}` }) },
  wm: {
    getMostRecentBrowserWindow: () => window,
    getEnumerator(type) {
      state.enumerated.push(type);
      return windows;
    },
  },
  obs: {
    addObserver(_observer, topic) {
      state.observed.push(topic);
    },
    removeObserver() {},
  },
};

/**
 * The engine's nsICommandLine for a command line the remote service delivered (or, with initial, the one that started
 * this instance), as far as the module uses it. `dir`: its working directory; with none, the getter throws, as the
 * engine's does.
 */
function commandLine(args, { initial = false, dir = null } = {}) {
  const list = [...args];
  const at = name => list.findIndex(a => a === `-${name}` || a === `--${name}`);
  return {
    state: initial ? Ci.nsICommandLine.STATE_INITIAL_LAUNCH : Ci.nsICommandLine.STATE_REMOTE_AUTO,
    get workingDirectory() {
      if (!dir) {
        throw new Error("NS_ERROR_NOT_INITIALIZED");
      }
      return dir;
    },
    get length() {
      return list.length;
    },
    getArgument: i => list[i],
    handleFlag(name) {
      const i = at(name);
      if (i < 0) {
        return false;
      }
      list.splice(i, 1);
      return true;
    },
    handleFlagWithParam(name) {
      const i = at(name);
      if (i < 0) {
        return null;
      }
      if (i + 1 >= list.length || list[i + 1].startsWith("-")) {
        throw new Error("missing parameter");
      }
      const [, value] = list.splice(i, 2);
      return value;
    },
    removeArguments(start, end) {
      list.splice(start, end - start + 1);
    },
    resolveURI: value => uri(value),
    left: list,
  };
}

// The module imports NulavioRouter by its resource:// address, which only the engine resolves: point that one
// import at the file and load the module from memory.
const source = readFileSync(process.argv[2], "utf-8");
const routerImport = 'from "resource://builtin-addons/nulavio-shell/modules/NulavioRouter.sys.mjs"';
if (source.split(routerImport).length !== 2) {
  throw new Error("NulavioRouting no longer imports NulavioRouter once by its resource:// address");
}
const routerUrl = pathToFileURL(process.argv[3]).href;
const loaded = source.replace(routerImport, `from ${JSON.stringify(routerUrl)}`);
const router = await import(routerUrl);
const { ROUTED_FLAG, ROUTE_BY_FLAG } = router;
// What NulavioProfiles reads of the router for the new tab's "Você está em" line (here()): the real module's.
// And the flags its guarded launches send the menus' addresses with (#launchChecked).
for (const name of ["ENABLED_PREF", "RULES_PREF", "parseRules", "normalizeHost", "namesProfile", "ROUTED_FLAG", "ROUTE_BY_FLAG"]) {
  if (name in router) {
    stand[name] = router[name];
  }
}
console.error = (...args) => {
  state.logged.push(args.map(a => a?.code ?? String(a)).join(" "));
};
// The real NulavioProfiles, so that routing reads an interrupted protection exactly as the menus do.
stand.NulavioProfiles = (await import(pathToFileURL(process.argv[4]).href)).NulavioProfiles;
let NulavioRouting;
let NulavioVault;
try {
  ({ NulavioRouting } = await import(`data:text/javascript;base64,${Buffer.from(loaded).toString("base64")}`));
  stand.NulavioRouting = NulavioRouting;
  // The Vault module has lazy imports only: loaded as it is, with the stand-ins above.
  const vaultModule = await import(`data:text/javascript;base64,${readFileSync(process.argv[5]).toString("base64")}`);
  ({ NulavioVault } = vaultModule);
  // Routing holds an unlocked profile through it before an engine is started (#1108): its helper is `callTool` too.
  stand.holdForStart = vaultModule.holdForStart;
} catch (e) {
  // A stack here would print the whole module as its address.
  process.stderr.write(`NulavioRouting or NulavioVault did not load: ${e?.name}: ${e?.message}\n`);
  process.exit(1);
}

const PROFILE = "/profiles/other";
// The new profile that got profile 2's id after it was deleted (#1105).
const HEIR = { id: 2, path: "/profiles/new" };
const STAGING = `${PROFILE}.plaintext-migrating`;
const flush = () => new Promise(resolve => setTimeout(resolve, 0));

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
    clock.now = due.at;
    due.callback();
  }
  clock.now = end;
}

// staged: true (a folder), "file" or "link" at P.plaintext-migrating. engine: "running" when an engine has the
// profile open (its lock names a process that is there), "gone" when the lock was left by a crash. rules: the stored
// rules (RULES by default). reused: profile 2 was deleted and a new profile at another path got its id (#1105).
function reset(conditions = {}) {
  const { staged = false, engine = null, rules = RULES, reused = false, ...rest } = conditions;
  // A start an earlier case left in flight ends with that case (#1093): its timers fire now.
  for (const [id, timer] of [...clock.timers]) {
    clock.timers.delete(id);
    timer.callback();
  }
  PREFS["nulavio.routing.rules"] = rules;
  const defaults = { driven: false, lock: "plain", running: true, exitOnSend: false, lockOnSend: false, settle: null, runningPaths: null, answersAfter: null };
  Object.assign(state, { topWindow: null, pendingWindow: null, engineLines: [], engineDirs: [], newWindows: [] });
  Object.assign(state, defaults, { startFails: false, onTool: null, lookupFails: false, onLockRead: null }, rest, {
    lockReads: 0,
    booting: new Map(),
    up: new Set(),
    launched: [],
    calls: [],
    opened: [],
    sent: [],
    started: [],
    enumerated: [],
    observed: [],
    listened: [],
    helper: [],
    pages: [],
    why: [],
    codes: [],
    holds: [],
    tool: [],
    logged: [],
  });
  profiles.clear();
  for (const [id, profile] of PROFILES) {
    profiles.set(id, profile);
  }
  if (reused) {
    profiles.set(2, HEIR);
  }
  state.files = new Map(staged ? [[STAGING, staged === true ? "folder" : staged]] : []);
  state.targets = new Map();
  state.processes = new Map();
  if (engine) {
    state.files.set(`${PROFILE}/lock`, "link");
    state.targets.set(`${PROFILE}/lock`, "127.0.1.1:+4242");
    if (engine === "running") {
      state.files.set("/proc/4242", "folder");
      state.processes.set(4242, { age: LOCK_AGE + 5e3, exe: ENGINE_EXE, argv: [ENGINE_EXE, "--profile", PROFILE] });
    }
  }
}

function outcome() {
  return {
    sent: state.sent,
    started: state.started,
    helper: state.helper,
    pages: state.pages,
    why: state.why,
    codes: state.codes,
    holds: state.holds,
    tool: state.tool,
    logged: state.logged,
    staged: state.files.has(STAGING),
  };
}

/** openIn in the given conditions (with the path its caller checked, if any): what it sent or started, and what it
answered. */
async function openIn(profileId, url, conditions = {}, path = undefined) {
  reset(conditions);
  let answer = null;
  let error = null;
  try {
    answer = await (path === undefined ? NulavioRouting.openIn(profileId, url) : NulavioRouting.openIn(profileId, url, path));
  } catch (e) {
    error = e?.code ?? String(e);
  }
  return { answer, error, ...outcome() };
}

/** A navigation typed in the address bar that the rule sends to the other profile, in the given conditions. */
async function routed(conditions = {}, url = "https://bank.example/page") {
  reset(conditions);
  const taken = NulavioRouting.routeNavigation({ url });
  for (let i = 0; i < 20; i++) {
    await flush();
  }
  return { taken, ...outcome() };
}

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
// Undone while the person deleted the profile in Settings (#1066 review, round 2), or deleted it and made another that
// got its id: the profile resolved before `status` is no longer in the group as it was.
const deleted = () => {
  profiles.delete(2);
  return undone();
};
const reused = () => {
  profiles.set(2, { id: 2, path: "/profiles/new" });
  return undone();
};
const refused = () => {
  throw Object.assign(new Error("another file system is mounted at the profile's folder"), { code: "storage-failed" });
};
// Refused by the helper for what is at the staging path (#1186): a folder of another user's or a mount there
// ("staging-refused"), a protected copy that cannot be shown complete ("staging-unproven"), a profile folder that is a
// file, a link or another user's ("profile-folder-refused").
const helperRefuses = code => () => {
  throw Object.assign(new Error("refused at the staging path"), { code });
};

/** A call to the Vault module in the given conditions: what it answered, asked its helper, sent, started or opened. */
async function vault(conditions, call) {
  reset(conditions);
  let answer = null;
  let error = null;
  try {
    answer = await call(NulavioVault);
  } catch (e) {
    error = e?.code ?? String(e);
  }
  return { answer, error, ...outcome() };
}

/** The receiving profile's handler for a command line: what it left for the browser, and whether it tracks arrivals. */
function receive(args) {
  reset();
  const cmdLine = commandLine(args);
  NulavioRouting.handleCommandLine(cmdLine);
  return {
    left: cmdLine.left,
    tracked: state.enumerated.length > 0 || state.observed.length > 0,
    listened: state.listened,
  };
}

// The Vault's tools as they answer the hold before an engine is started on an unlocked profile (#1108): held while the
// volume is open (here, while the profile's files read as unlocked), "locked" once it is gone. unmountedWhileHeldBack:
// the auto-lock watcher, which held the state lock the hold waits for, has unmounted the volume by the time the hold
// has it: after routing read the profile as unlocked, and before an engine is started on it.
const holdAnswers = request => {
  if (request.op === "hold-for-engine" && state.lock === "unlocked") {
    return { held: true };
  }
  throw Object.assign(new Error("the profile is locked"), { code: "locked" });
};
const unmountedWhileHeldBack = request => {
  state.lock = "locked";
  return holdAnswers(request);
};
// The helper refuses the hold (#1464): "busy" while another change holds the profile's state lock, which holdForStart
// says as "hold-busy"; any other refusal ("storage-failed" here) is passed on as the helper said it. `beside`: what the
// helper's answer says beside the code, which callTool keeps as the error's `what` (#1493): with "storage-failed" for a
// file system mounted inside the staged folder (#1532), which NulavioVault's helper says as "staging-mounted-inside".
const holdRefused = (code, beside = {}) => () => {
  throw Object.assign(new Error("the hold was refused"), { code, ...beside });
};
const MOUNTED_INSIDE = process.argv[6];
const mountedInside = holdRefused("storage-failed", { what: MOUNTED_INSIDE });
const otherWhat = holdRefused("storage-failed", { what: "a folder whose mounts cannot be checked (OSError)" });

const results = {
  running: await openIn(2, "https://bank.example/page"),
  // #1108: read as unlocked and not running: held by the Vault's tools before its engine is started; unmounted by the
  // watcher before that start, nothing is started, and the unlock page is offered.
  unlocked_cold: await openIn(2, "https://bank.example/page", { lock: "unlocked", running: false, onTool: holdAnswers }),
  unmounted_before_start: await openIn(2, "https://bank.example/page", { lock: "unlocked", running: false, onTool: unmountedWhileHeldBack }),
  hold_busy: await openIn(2, "https://bank.example/page", { lock: "unlocked", running: false, onTool: holdRefused("busy") }),
  hold_storage_failed: await openIn(2, "https://bank.example/page", { lock: "unlocked", running: false, onTool: holdRefused("storage-failed") }),
  hold_mounted_inside: await openIn(2, "https://bank.example/page", { lock: "unlocked", running: false, onTool: mountedInside }),
  hold_other_what: await openIn(2, "https://bank.example/page", { lock: "unlocked", running: false, onTool: otherWhat }),
  cold: await openIn(2, "https://bank.example/page", { running: false }),
  unlocked: await openIn(2, "https://bank.example/page", { lock: "unlocked" }),
  current: await openIn(1, "https://bank.example/page"),
  locked: await openIn(2, "https://bank.example/page", { lock: "locked" }),
  agent: await openIn(2, "https://bank.example/page", { driven: true }),
  not_web: await openIn(2, "file:///etc/passwd"),
  // #1106: read as unlocked, its engine exits as the link is sent and its Vault locks the profile: nothing answers,
  // and no engine is started on the locked folder.
  locks_on_send: await openIn(2, "https://bank.example/page", { lock: "unlocked", running: false, lockOnSend: true }),
  // #1106 review: read as plain, nothing answers, and the profile is deleted (or its id given to a new profile) while
  // the lock state is read again before the start (the second read): that read still says "plain".
  deleted_before_start: await openIn(2, "https://bank.example/page", { running: false, onLockRead: n => n === 2 && profiles.delete(2) }),
  id_reused_before_start: await openIn(2, "https://bank.example/page", { running: false, onLockRead: n => n === 2 && profiles.set(2, HEIR) }),
};
// #1040: "Open link in profile" (and the ask, blocked and unlock pages) to a profile with an interrupted protection
// beside it. Window 1 (#1023): stopped before P.vault was written, it reads as plain; window 2: a launcher killed
// during the copy, the volume still mounted, it reads as unlocked.
const bank = "https://bank.example/page";
Object.assign(results, {
  staged_plain_undone: await openIn(2, bank, { running: false, staged: true, settle: undone }),
  staged_unlocked_undone: await openIn(2, bank, { lock: "unlocked", staged: true, settle: undone }),
  staged_unlocked_finished: await openIn(2, bank, { lock: "unlocked", staged: true, settle: finished }),
  staged_plain_left: await openIn(2, bank, { running: false, staged: true, settle: left }),
  staged_unlocked_left: await openIn(2, bank, { lock: "unlocked", staged: true, settle: left }),
  staged_plain_refused: await openIn(2, bank, { staged: true, settle: refused }),
  staged_tools_missing: await openIn(2, bank, { staged: true }),
  staged_file: await openIn(2, bank, { staged: "file" }),
  staged_link: await openIn(2, bank, { staged: "link", lock: "unlocked" }),
  // A locked profile (its P.vault there, no engine) with a file or a link at the staging path: refused before its
  // lock is read, so the pages never take it for locked and open its unlock page, whose `status` reaches the undo.
  staged_file_locked: await openIn(2, bank, { staged: "file", lock: "locked" }),
  staged_link_locked: await openIn(2, bank, { staged: "link", lock: "locked" }),
  // #1186: a folder there that the helper refuses, said with its code (err_*), never "migrating"; locked or not, no
  // unlock page is offered for it.
  staged_folder_refused: await openIn(2, bank, { staged: true, settle: helperRefuses("staging-refused") }),
  staged_folder_unproven: await openIn(2, bank, { staged: true, settle: helperRefuses("staging-unproven") }),
  staged_profile_folder_refused: await openIn(2, bank, { staged: true, settle: helperRefuses("profile-folder-refused") }),
  // #1493: a file system mounted inside the staged folder, the helper's "storage-failed" that NulavioVault's helper says
  // as "staging-mounted-inside".
  staged_mounted_inside: await openIn(2, bank, { staged: true, settle: helperRefuses("staging-mounted-inside") }),
  staged_folder_refused_locked: await openIn(2, bank, { staged: true, lock: "locked", settle: helperRefuses("staging-refused") }),
  staged_folder_refused_deleted: await openIn(2, bank, { staged: true, settle: () => (profiles.delete(2), helperRefuses("staging-refused")()) }),
  staged_open: await openIn(2, bank, { lock: "unlocked", staged: true, settle: undone, engine: "running" }),
  staged_plain_stale_lock: await openIn(2, bank, { running: false, staged: true, settle: undone, engine: "gone" }),
  staged_open_silent: await openIn(2, bank, { staged: true, settle: undone, engine: "running", running: false }),
  staged_open_exits: await openIn(2, bank, { staged: true, settle: undone, engine: "running", running: false, exitOnSend: true }),
  staged_open_exits_left: await openIn(2, bank, { staged: true, settle: left, engine: "running", running: false, exitOnSend: true }),
  staged_open_locked: await openIn(2, bank, { lock: "locked", staged: true, settle: undone, engine: "running" }),
  staged_file_open_locked: await openIn(2, bank, { lock: "locked", staged: "file", engine: "running" }),
  staged_deleted: await openIn(2, bank, { running: false, staged: true, settle: deleted }),
  staged_id_reused: await openIn(2, bank, { running: false, staged: true, settle: reused }),
  staged_deleted_finished: await openIn(2, bank, { staged: true, settle: () => (profiles.delete(2), finished()) }),
  staged_open_exits_deleted: await openIn(2, bank, { staged: true, settle: deleted, engine: "running", running: false, exitOnSend: true }),
  // #1062 (#1066 review, round 3): deleted, or its id given to a new profile, while `status` ran, and `status` failed:
  // settledForLaunch() answers a refusal ("migrating", or since #1186 the helper's staging code), and that is no reason
  // to say it for a profile that is gone.
  staged_deleted_refused: await openIn(2, bank, { staged: true, settle: () => (profiles.delete(2), refused()) }),
  staged_id_reused_refused: await openIn(2, bank, { staged: true, settle: () => (profiles.set(2, { id: 2, path: "/profiles/new" }), refused()) }),
  // The group's list cannot be read after that refusal: nothing confirms the profile is gone, and it stays "migrating".
  staged_refused_lookup_fails: await openIn(2, bank, { staged: true, settle: () => ((state.lookupFails = true), refused()) }),
});
// The same through a rule (the address bar's navigation to bank.example): its launch, or the unlock page.
results.rule = {
  plain: await routed({ running: false }),
  locked: await routed({ lock: "locked" }),
  locks_on_send: await routed({ lock: "unlocked", running: false, lockOnSend: true }), // #1106
  unlocked_cold: await routed({ lock: "unlocked", running: false, onTool: holdAnswers }), // #1108
  unmounted_before_start: await routed({ lock: "unlocked", running: false, onTool: unmountedWhileHeldBack }),
  hold_storage_failed: await routed({ lock: "unlocked", running: false, onTool: holdRefused("storage-failed") }),
  hold_mounted_inside: await routed({ lock: "unlocked", running: false, onTool: mountedInside }), // #1532
  hold_other_what: await routed({ lock: "unlocked", running: false, onTool: otherWhat }),
  deleted_before_start: await routed({ running: false, onLockRead: n => n === 2 && profiles.delete(2) }), // #1106 review
  id_reused_before_start: await routed({ running: false, onLockRead: n => n === 2 && profiles.set(2, HEIR) }),
  staged_plain_undone: await routed({ running: false, staged: true, settle: undone }),
  staged_unlocked_undone: await routed({ lock: "unlocked", staged: true, settle: undone }),
  staged_unlocked_finished: await routed({ lock: "unlocked", staged: true, settle: finished }),
  staged_plain_left: await routed({ running: false, staged: true, settle: left }),
  staged_unlocked_left: await routed({ lock: "unlocked", staged: true, settle: left }),
  staged_tools_missing: await routed({ staged: true }),
  staged_file: await routed({ staged: "file" }),
  staged_link: await routed({ staged: "link", lock: "unlocked" }),
  staged_file_locked: await routed({ staged: "file", lock: "locked" }),
  staged_link_locked: await routed({ staged: "link", lock: "locked" }),
  staged_folder_refused: await routed({ staged: true, settle: helperRefuses("staging-refused") }),
  staged_folder_refused_locked: await routed({ staged: true, lock: "locked", settle: helperRefuses("staging-refused") }),
  staged_folder_unproven: await routed({ staged: true, settle: helperRefuses("staging-unproven") }),
  staged_profile_folder_refused: await routed({ staged: true, settle: helperRefuses("profile-folder-refused") }),
  staged_mounted_inside: await routed({ staged: true, settle: helperRefuses("staging-mounted-inside") }),
  staged_open: await routed({ lock: "unlocked", staged: true, settle: undone, engine: "running" }),
  staged_open_silent: await routed({ staged: true, settle: undone, engine: "running", running: false }),
  staged_open_exits_finished: await routed({ staged: true, settle: finished, engine: "running", running: false, exitOnSend: true }),
  staged_open_locked: await routed({ lock: "locked", staged: true, settle: undone, engine: "running" }),
  staged_deleted: await routed({ running: false, staged: true, settle: deleted }),
  staged_id_reused: await routed({ running: false, staged: true, settle: reused }),
  staged_deleted_finished: await routed({ staged: true, settle: () => (profiles.delete(2), finished()) }),
  staged_deleted_refused: await routed({ staged: true, settle: () => (profiles.delete(2), refused()) }),
  staged_id_reused_refused: await routed({ staged: true, settle: () => (profiles.set(2, { id: 2, path: "/profiles/new" }), refused()) }),
};
/**
 * A command line from another app with these links, received by this running instance (handleCommandLine), while the
 * helper's `status` for the staged protection beside profile 2 is held until the case lets it end: what was asked,
 * sent and started (in order) before it ended, and in all.
 */
async function commandLineWhileHeld(urls, conditions = {}, { initial = false } = {}) {
  let release;
  const gate = new Promise(resolve => (release = resolve));
  const settled = conditions.settle ?? undone;
  const settle = async () => {
    await gate;
    return settled();
  };
  reset({ ...conditions, staged: true, settle });
  NulavioRouting.handleCommandLine(commandLine(urls, { initial }));
  for (let i = 0; i < 40; i++) {
    await flush();
  }
  const whileHeld = [...state.calls];
  const openedWhileHeld = [...state.opened];
  release();
  for (let i = 0; i < 40; i++) {
    await flush();
  }
  // A link that waits for an engine its destination's earlier link started (#1093): until that engine answers, or
  // the start's deadline passes.
  await tick(20000);
  return { while_held: whileHeld, opened_while_held: openedWhileHeld, calls: state.calls, opened: state.opened, ...outcome() };
}

/** The command line that starts this instance, with these links, in the given conditions: every tab it opened here. */
async function startedWith(urls, conditions = {}, meanwhile = () => {}) {
  reset(conditions);
  NulavioRouting.handleCommandLine(commandLine(urls, { initial: true }));
  meanwhile();
  for (let i = 0; i < 60; i++) {
    await flush();
  }
  return { opened: state.opened, calls: state.calls, ...outcome() };
}

// #1066 review, F6: one command line with links for two destinations. Profile 2's protection is staged and its
// `status` slow; profile 3 is open. Profile 3's link is sent at once, as on main, not after profile 2's `status`.
// Two links for the same staged profile go one after the other: its `status` runs once. Since #1093 the second waits
// for the engine the first one started (answersAfter: its first send fails, as during a real start-up), and starts one
// of its own only when no engine answered before the start's deadline.
results.command_line = {
  other_destination: await commandLineWhileHeld(["https://bank.example/page", "https://mail.example/inbox"], {
    running: false,
    runningPaths: new Set(["/profiles/third"]),
  }),
  same_destination: await commandLineWhileHeld(["https://bank.example/page", "https://bank.example/other"], {
    running: false,
    answersAfter: 1,
  }),
  same_destination_never_answers: await commandLineWhileHeld(["https://bank.example/page", "https://bank.example/other"], {
    running: false,
  }),
};
// #1066 review, round 6: the tabs a command line opens here (the sites that stay, and the unlock or blocked page that
// holds a link for another profile) open in command-line order, as on main, while the sends still go at once.
const MIXED = [
  "https://a.example/1",
  "https://bank.example/page",
  "https://b.example/2",
  "https://mail.example/inbox",
  "https://c.example/3",
  "https://d.example/4",
];
Object.assign(results.command_line, {
  order_locked: await startedWith(MIXED, { lock: "locked", runningPaths: new Set() }),
  order_driven: await startedWith(MIXED, { driven: true }),
  // Both destinations deleted after the command line was taken, before their links are sent.
  order_missing: await startedWith(MIXED, {}, () => {
    profiles.delete(2);
    profiles.delete(3);
  }),
  // Profile 2's protection finishes (locked) after a slow `status`; profile 3 is open and gets its link meanwhile.
  order_held: await commandLineWhileHeld(
    ["https://a.example/1", "https://bank.example/page", "https://b.example/2", "https://mail.example/inbox"],
    { running: false, runningPaths: new Set(["/profiles/third"]), settle: finished },
    { initial: true },
  ),
});
// #1093 review: the command line that starts this instance, with links for one closed profile before a site that stays.
// The second link waits for the engine the first one started, and the tab here waits for it, as it waits for an earlier
// link's `status`: opened[i] is what was open here after the i-th step of the Shell's clock (the first: before any).
async function startedWithClock(urls, conditions, steps, { initial = true } = {}) {
  reset(conditions);
  NulavioRouting.handleCommandLine(commandLine(urls, { initial }));
  for (let i = 0; i < 60; i++) {
    await flush();
  }
  const opened = [[...state.opened]];
  for (const ms of steps) {
    await tick(ms);
    for (let i = 0; i < 20; i++) {
      await flush();
    }
    opened.push([...state.opened]);
  }
  return { opened, started_links: state.started.map(args => args.at(-1)), ...outcome() };
}
const STAYS = "https://a.example/1";
const GONE_RULES = JSON.stringify([
  ...JSON.parse(RULES),
  { id: "gone", match: "host", value: "gone.example", action: "open-in", profileId: 99 },
]);
Object.assign(results.command_line, {
  stays_behind_a_start: await startedWithClock([bank, "https://bank.example/other", STAYS], { running: false, answersAfter: 1 }, [
    250,
  ]),
  stays_behind_a_start_never_answers: await startedWithClock(
    [bank, "https://bank.example/other", STAYS],
    { running: false },
    [14000, 2000],
  ),
  // In a running instance, the page that holds a link (here, for a rule whose destination is gone) waits the same way.
  page_behind_a_start_never_answers: await startedWithClock(
    [bank, "https://bank.example/other", "https://gone.example/1"],
    { running: false, rules: GONE_RULES },
    [14000, 2000],
    { initial: false },
  ),
  stays_behind_two_starts_never_answer: await startedWithClock(
    [bank, "https://bank.example/other", "https://bank.example/third", STAYS],
    { running: false },
    [14000, 2000, 13000, 2000],
  ),
});
// #1093: launches of one closed profile at once ("Open link in profile" twice, beside a rule's launch or the engine's
// menus under the Shell's check). The first starts its engine; the others wait for it to answer the remote service
// and send their links there, instead of each starting an engine. Other profiles do not wait, and a start that fails
// holds nothing.
const OTHER_PROFILE = { id: 2, path: PROFILE };
const openBank = () => NulavioRouting.openIn(2, bank);
const ruleBank = () => NulavioRouting.routeNavigation({ url: bank });
const openMail = () => NulavioRouting.openIn(3, "https://mail.example/inbox");
const moveTab = () => service.launchInstance(OTHER_PROFILE, ["https://example.org/moved"]);
const profileWindow = () => service.launchInstance(OTHER_PROFILE, []);
stand.NulavioProfiles.guardLaunches();
/**
 * `launches` begun one after the other with no wait between them, then the Shell's clock moved on by each of `steps`
 * (ms) in turn. What each answered or failed with so far (null: not yet), how many engines had been started after
 * the launches began and after each step, and what was sent, started and handed to the engine's own launchInstance.
 * `between`: ms the clock moves on after each launch but the last (a later launch while the first is starting).
 */
async function together(conditions, launches, { steps = [1000], between = null } = {}) {
  reset(conditions);
  const answers = launches.map(() => null);
  for (const [i, launch] of launches.entries()) {
    Promise.resolve()
      .then(launch)
      .then(
        answer => (answers[i] = answer ?? "launched"),
        e => (answers[i] = { error: e?.code ?? String(e) })
      );
    if (between !== null && i < launches.length - 1) {
      await tick(between);
    }
  }
  await tick(0);
  const startedAt = [state.started.length];
  for (const ms of steps) {
    await tick(ms);
    startedAt.push(state.started.length);
  }
  return { answers, started_at: startedAt, launched: state.launched, calls: state.calls, ...outcome() };
}
/** Two launches whose engine fails to start, then a third once it can: started at once, nothing held from the two. */
async function failedStarts() {
  reset({ running: false, startFails: true });
  const first = await Promise.allSettled([openBank(), openBank()]);
  state.startFails = false;
  const third = await openBank(); // the clock is not moved: a start left in flight would hold it here
  return { first: first.map(r => (r.status === "fulfilled" ? r.value : r.reason?.code ?? String(r.reason))), third, ...outcome() };
}
results.in_flight = {
  open_in_twice: await together({ running: false, answersAfter: 1 }, [openBank, openBank]),
  // Its engine never answers (it exited at start-up): the second waits until the deadline, then starts one itself.
  open_in_twice_never_answers: await together({ running: false }, [openBank, openBank], { steps: [14000, 2000] }),
  open_in_three: await together({ running: false, answersAfter: 2 }, [openBank, openBank, openBank]),
  // Three, and it never answers: after each deadline one waiter starts an engine, and the next waits for that one.
  open_in_three_never_answers: await together({ running: false }, [openBank, openBank, openBank], {
    steps: [14000, 2000, 15000],
  }),
  rule_and_open_in: await together({ running: false, answersAfter: 1 }, [ruleBank, openBank]),
  menu_and_open_in: await together({ running: false, answersAfter: 1 }, [moveTab, openBank]),
  // The menus' "open its window" while "Open link in profile" is starting it: no second start, the window is asked for
  // once the engine answers.
  window_while_starting: await together({ running: false, answersAfter: 1 }, [openBank, profileWindow], { between: 0 }),
  // #1093 review: the other way round. The menus' window starts the engine (the Shell's own start since #1334), and
  // "Open link in profile" meanwhile waits for it; when that engine never answers, until the deadline only.
  open_in_while_window_starts: await together({ running: false, answersAfter: 1 }, [profileWindow, openBank], { between: 0 }),
  open_in_while_window_never_answers: await together({ running: false }, [profileWindow, openBank], {
    between: 0,
    steps: [14000, 2000],
  }),
  other_profiles: await together({ running: false, answersAfter: 1 }, [openBank, openMail], { steps: [] }),
  failed_start: await failedStarts(),
};
// #1105: a rule names its destination by id and path; a new profile that got a deleted one's id is not it. Rules from
// before (no path) work as before. A stored path that is not a path drops the rule, as any malformed rule.
const BOUND = JSON.stringify([
  { id: "bank", match: "host", value: "bank.example", action: "open-in", profileId: 2, profilePath: PROFILE },
]);
const BAD_PATH = JSON.stringify([
  { id: "bank", match: "host", value: "bank.example", action: "open-in", profileId: 2, profilePath: 7 },
]);
const ASK_BOUND = JSON.stringify([
  { id: "bank", match: "host", value: "bank.example", action: "ask", profileId: 2, profilePath: PROFILE },
]);
results.identity = {
  rule_bound: await routed({ running: false, rules: BOUND }),
  rule_bound_locked: await routed({ lock: "locked", rules: BOUND }),
  rule_bound_launch_fails: await routed({ running: false, rules: BOUND, startFails: true }),
  rule_reused: await routed({ running: false, rules: BOUND, reused: true }),
  rule_reused_running: await routed({ rules: BOUND, reused: true }),
  rule_reused_locked: await routed({ lock: "locked", rules: BOUND, reused: true }),
  rule_legacy_reused: await routed({ running: false, reused: true }),
  rule_bad_path: await routed({ running: false, rules: BAD_PATH }),
  // An "ask" rule asks first, before any profile is read: its page offers no profile for a rule state() reads as missing.
  rule_ask_reused: await routed({ running: false, rules: ASK_BOUND, reused: true }),
  command_line_reused: await startedWith(["https://bank.example/page"], { rules: BOUND, reused: true }),
  // openIn with the path its caller checked: the blocked page's "Try again" (the rule's, the default destination's),
  // "Open in …", "Unlock and open", the link menu, the unlock page.
  open_in_checked: await openIn(2, bank, { running: false }, PROFILE),
  open_in_reused: await openIn(2, bank, { running: false, reused: true }, PROFILE),
  open_in_reused_locked: await openIn(2, bank, { lock: "locked", reused: true }, PROFILE),
  open_in_current_reused: await openIn(1, bank, {}, "/profiles/deleted"),
  // The current profile is answered from the service's record, as on main: a lookup that fails is not asked (#1130 review).
  open_in_current_lookup_fails: await openIn(1, bank, { lookupFails: true }),
  open_in_current_checked_lookup_fails: await openIn(1, bank, { lookupFails: true }, "/profiles/current"),
  open_in_unchecked_reused: await openIn(2, bank, { running: false, reused: true }),
};
const replaceDuringUnlock = request => {
  if (request.op === "unlock") {
    profiles.set(2, HEIR); // deleted and replaced while the unlock (Argon2id, mounting) ran
  }
  return {};
};
results.vault = {
  page_unchecked: await vault({}, V => V.openUnlockPage(2, bank)),
  page_checked: await vault({}, V => V.openUnlockPage(2, bank, null, PROFILE)),
  page_reused: await vault({ reused: true }, V => V.openUnlockPage(2, bank, null, PROFILE)),
  page_no_link: await vault({}, V => V.openUnlockPage(2)),
  // No link, but the directory the engine's menus checked: the page is bound to it, and says a profile that got the id
  // since is gone (#1130 review).
  page_no_link_checked: await vault({}, V => V.openUnlockPage(2, null, null, PROFILE)),
  page_no_link_reused: await vault({ reused: true }, V => V.openUnlockPage(2, null, null, PROFILE)),
  status_reused: await vault({ reused: true }, V => V.status(2, PROFILE)),
  unlock_reused: await vault({ reused: true }, V => V.unlock(2, "password", "secret", bank, PROFILE)),
  unlock_checked: await vault({ running: false }, V => V.unlock(2, "password", "secret", bank, PROFILE)),
  unlock_replaced_meanwhile: await vault({ running: false, onTool: replaceDuringUnlock }, V =>
    V.unlock(2, "password", "secret", bank, PROFILE),
  ),
  unlock_unchecked_replaced_meanwhile: await vault({ running: false, onTool: replaceDuringUnlock }, V =>
    V.unlock(2, "password", "secret", bank),
  ),
  phone_start_reused: await vault({ reused: true }, V => V.phoneStart(2, "unlock", { path: PROFILE })),
  phone_open_reused: await vault({ running: false, reused: true }, V => V.phoneOpen(2, bank, PROFILE)),
};
// #1389: the helper unlocked the profile, and the window after it (openIn with the held link, switchTo() without one,
// and the same after the phone's unlock) was refused. The Vault answers that refusal, not a failed unlock; the helper's
// own refusal still fails it.
const STAGING_CODES = ["staging-refused", "staging-unproven", "profile-folder-refused", "staging-mounted-inside"];
const unlockThen = (conditions, url) => vault({ running: false, ...conditions }, V => V.unlock(2, "password", "secret", url, url ? PROFILE : null));
const phoneThen = (conditions, url) => vault({ running: false, ...conditions }, V => V.phoneOpen(2, url, url ? PROFILE : null));
// Without a link the window is switchTo()'s, whose own refusals run in tests/unit/test_profiles_launch.py with the
// stand-ins its group store needs: here it is played, refusing with the code the case gives (null: it launches).
async function switched(code, run) {
  stand.NulavioProfiles.switchTo = async () => {
    if (code === null) {
      return { action: "launched" };
    }
    throw Object.assign(new Error(code), { code });
  };
  try {
    return await run();
  } finally {
    delete stand.NulavioProfiles.switchTo; // the real module's method again
  }
}
results.after_unlock = {};
for (const code of STAGING_CODES) {
  const name = code.replaceAll("-", "_");
  const conditions = { staged: true, settle: helperRefuses(code) };
  results.after_unlock[`unlock_link_${name}`] = await unlockThen(conditions, bank);
  results.after_unlock[`phone_link_${name}`] = await phoneThen(conditions, bank);
}
for (const code of [...STAGING_CODES, "migrating", "agent-window", "locked", "not-found"]) {
  const name = code.replaceAll("-", "_");
  results.after_unlock[`unlock_${name}`] = await switched(code, () => unlockThen({}, null));
  results.after_unlock[`phone_${name}`] = await switched(code, () => phoneThen({}, null));
}
Object.assign(results.after_unlock, {
  unlock_launched: await switched(null, () => unlockThen({}, null)),
  phone_launched: await switched(null, () => phoneThen({}, null)),
  // A protection that cannot be settled now (another run holds its lock): "migrating".
  unlock_link_migrating: await unlockThen({ staged: true, settle: left }, bank),
  phone_link_migrating: await phoneThen({ staged: true, settle: left }, bank),
  // In an engine an agent drives: routing's own refusal.
  unlock_link_agent: await unlockThen({ driven: true }, bank),
  // What the unlock settled is still answered with the refusal (the page says both).
  unlock_settled_then_refused: await unlockThen(
    { staged: true, settle: helperRefuses("staging-refused"), onTool: () => ({ recovery_code: "undone", warning: "not-recorded" }) },
    bank
  ),
  // The helper's own refusal fails the unlock as before, and nothing is opened.
  unlock_wrong_secret: await unlockThen(
    {
      staged: true,
      settle: helperRefuses("staging-refused"),
      onTool: () => {
        throw Object.assign(new Error("wrong"), { code: "wrong-secret" });
      },
    },
    bank
  ),
  // A refusal with no code of the Shell's is "unexpected", as the experiment passes it on.
  unlock_uncoded: await unlockThen({ startFails: true }, bank),
});
// #1389: a rule's held link keeps a refusal at the staging path for its blocked page, and nothing else.
reset();
const heldCode = code => NulavioRouting.held(NulavioRouting.hold("routing/blocked.html", { u: bank, why: "launch", code }), "routing/blocked.html").code;
results.held_codes = Object.fromEntries(
  [...STAGING_CODES, "migrating", "locked", "launch-failed", "<b>", 7, null].map(code => [String(code), heldCode(code)])
);
// The held-link store keeps the newest 64 links (HELD_MAX). An unlock page with no link but a directory (the engine's
// menus) holds that directory, and on main it held nothing: it must not push a link out, and it has a budget of its
// own (OpenCodeReview round 3 on #1130). `after`: what is done once the store is full of links.
async function heldAfterFullStore(after) {
  reset();
  const page = "routing/ask.html";
  const links = Array.from({ length: 64 }, (_, i) => NulavioRouting.hold(page, { u: `https://bank.example/${i}` }));
  const bindings = [];
  const open = window.openTrustedLinkIn;
  window.openTrustedLinkIn = url => (bindings.push(new URL(url).searchParams.get("h")), open(url));
  for (const step of after) {
    if (step === "binding") {
      await NulavioVault.openUnlockPage(2, null, null, PROFILE);
    } else {
      links.push(NulavioRouting.hold(page, { u: "https://bank.example/newer" }));
    }
  }
  window.openTrustedLinkIn = open;
  const kept = (ids, where) =>
    ids.map(id => {
      try {
        return Boolean(NulavioRouting.held(id, where));
      } catch {
        return false;
      }
    });
  return { links: kept(links, page), bindings: kept(bindings, "vault/unlock.html"), holds: state.holds };
}
results.held_budget = {
  binding: await heldAfterFullStore(["binding"]),
  bindings_65: await heldAfterFullStore(Array(65).fill("binding")),
  link: await heldAfterFullStore(["link"]),
};
// state() and the Vault's `status` read the group's list too (NulavioProfiles.list, played here with `listed`): the
// profile each names is the one with the id and the directory, never a newer one that got the id (#1130 review).
async function withList(listed, call) {
  const P = stand.NulavioProfiles;
  P.availability = () => ({ available: true, reason: null });
  P.list = async () => ({ available: true, reason: null, profiles: listed });
  try {
    return await call();
  } finally {
    delete P.availability;
    delete P.list;
  }
}
async function ruleState(rules, listed) {
  reset({ rules });
  const { rules: read } = await withList(listed, () => NulavioRouting.state());
  return read
    .filter(r => r.id === "bank")
    .map(r => ({ missing: r.missing, profileName: r.profileName, profileColor: r.profileColor, targetPath: r.targetPath }));
}
const OTHER = { id: 2, path: PROFILE, name: "Bancos", color: "sky" };
const NEW = { ...HEIR, name: "Novo", color: "coral" };
results.listed = {
  state_bound: await ruleState(BOUND, [OTHER]),
  state_bound_reused: await ruleState(BOUND, [NEW]),
  state_legacy: await ruleState(RULES, [OTHER]),
  state_legacy_reused: await ruleState(RULES, [NEW]),
  // Replaced between the Vault's own read of the profile and the list's.
  status_replaced_meanwhile: await vault({}, V => withList([NEW], () => V.status(2, PROFILE))),
  status_listed: await vault({}, V => withList([OTHER], () => V.status(2, PROFILE))),
};
// #1169: the unlock page's final switch with no link (the Vault's unlock and phoneOpen, the page's "Open") went by the id
// alone, and the Vault's `status` read the profile only before its waits. switchTo() now takes the directory its
// caller checked, and `status` reads the profile again after the list and the helper. The real NulavioProfiles runs
// switchTo() here, with the group's store played as available (the engine's; nothing to set up).
async function withSwitch(call) {
  const P = stand.NulavioProfiles;
  P.availability = () => ({ available: true, reason: null });
  P.ensureStore = async () => {};
  try {
    return await call();
  } finally {
    delete P.availability;
    delete P.ensureStore;
  }
}
const switchTo = (conditions, ...args) => withSwitch(() => vault(conditions, () => stand.NulavioProfiles.switchTo(...args)));
const noLink = (conditions, expected) =>
  withSwitch(() => vault(conditions, V => V.unlock(2, "password", "secret", null, expected)));
const phoneNoLink = (conditions, expected) => withSwitch(() => vault(conditions, V => V.phoneOpen(2, null, expected)));
// What the helper's `status` does while the profile is deleted (and its id given to a new one) in Settings: it reads
// the missing vault directory as not protected.
const duringStatus = change => request => {
  if (request.op === "status") {
    change();
  }
  return { encrypted: false };
};
const replaceIt = () => profiles.set(2, HEIR);
const deleteIt = () => profiles.delete(2);
async function statusWhileListed(change, expected) {
  return vault({}, V => {
    const P = stand.NulavioProfiles;
    P.availability = () => ({ available: true, reason: null });
    P.list = async () => {
      change(); // deleted, or replaced, while the group's list is read
      return { available: true, reason: null, profiles: [OTHER] };
    };
    return V.status(2, expected).finally(() => {
      delete P.availability;
      delete P.list;
    });
  });
}
results.bound_switch = {
  switch_checked: await switchTo({}, 2, PROFILE),
  switch_reused: await switchTo({ reused: true }, 2, PROFILE),
  switch_unchecked_reused: await switchTo({ reused: true }, 2),
  switch_current_reused: await switchTo({}, 1, "/profiles/deleted"),
  switch_deleted: await switchTo({}, 9, PROFILE),
  switch_bad_path: await switchTo({}, 2, 7),
  unlock_no_link: await noLink({}, PROFILE),
  unlock_no_link_replaced_meanwhile: await noLink({ onTool: replaceDuringUnlock }, PROFILE),
  // A page with no directory: the Vault binds the switch to the directory it unlocked.
  unlock_no_link_unchecked_replaced_meanwhile: await noLink({ onTool: replaceDuringUnlock }, null),
  phone_open_no_link: await phoneNoLink({}, PROFILE),
  phone_open_no_link_reused: await phoneNoLink({ reused: true }, PROFILE),
  // A page with no directory, after the phone: by id, as before (the page named no other).
  phone_open_no_link_unchecked_reused: await phoneNoLink({ reused: true }, null),
  status_checked: await vault({ onTool: duringStatus(() => {}) }, V => withList([OTHER], () => V.status(2, PROFILE))),
  status_replaced_during_helper: await vault({ onTool: duringStatus(replaceIt) }, V => withList([OTHER], () => V.status(2, PROFILE))),
  status_deleted_during_helper: await vault({ onTool: duringStatus(deleteIt) }, V => withList([OTHER], () => V.status(2, PROFILE))),
  status_unchecked_deleted_during_helper: await vault({ onTool: duringStatus(deleteIt) }, V => withList([OTHER], () => V.status(2))),
  status_replaced_during_list: await statusWhileListed(replaceIt, PROFILE),
  status_deleted_during_list: await statusWhileListed(deleteIt, null),
};
// #1128: this profile (1, /profiles/current) got the id of a deleted profile that a rule still names. bank.example's rule
// was made for that deleted profile (its directory); mail.example's for this one; news.example's was stored before
// #1105, with no directory, and names whichever profile has the id, as before. ask.example's is an "ask" rule made for
// the deleted profile.
const HEIR_RULES = JSON.stringify([
  { id: "bank", match: "host", value: "bank.example", action: "open-in", profileId: 1, profilePath: "/profiles/deleted" },
  { id: "mail", match: "host", value: "mail.example", action: "open-in", profileId: 1, profilePath: "/profiles/current" },
  { id: "news", match: "host", value: "news.example", action: "open-in", profileId: 1 },
  { id: "ask", match: "host", value: "ask.example", action: "ask", profileId: 1, profilePath: "/profiles/deleted" },
]);
/** The rule the band credits (NulavioRouting.arrivedBy) for a tab that a routed command line opened here with this link. */
function arrivedBy(url) {
  reset({ rules: HEIR_RULES });
  tabOpen.clear();
  NulavioRouting.handleCommandLine(commandLine([`--${ROUTED_FLAG}`, "-new-tab", url]));
  const browser = { currentURI: { spec: url } };
  for (const listener of [...tabOpen]) {
    listener({ target: { linkedBrowser: browser } });
  }
  return NulavioRouting.arrivedBy(browser);
}
/** The new tab's "Você está em" line (NulavioProfiles.here): the rules it counts as opening sites in this profile. */
async function hereLine() {
  reset({ rules: HEIR_RULES });
  const P = stand.NulavioProfiles;
  P.currentForBand = async () => ({ id: 1, name: "Atual", avatar: null, color: "lima", isCurrent: true });
  try {
    const { routeCount, routes } = await P.here();
    return { routeCount, routes };
  } finally {
    delete P.currentForBand;
  }
}
/** A command line from another app with these links, received by this running instance: what it left for the engine
to open here, and what routing did with the links it took. */
async function receivedRunning(urls) {
  reset({ rules: HEIR_RULES, running: false });
  const cmdLine = commandLine(urls);
  NulavioRouting.handleCommandLine(cmdLine);
  // Until the link the dead rule names reaches its outcome (the blocked page), within a bound; a link that stays here
  // reaches none, and the test then fails on what was captured.
  for (let turn = 0; !state.opened.length && turn < 400; turn++) {
    await flush();
  }
  return { left: cmdLine.left, opened: state.opened, ...outcome() };
}
results.heir = {
  typed_dead: await routed({ running: false, rules: HEIR_RULES }, "https://bank.example/page"),
  typed_own: await routed({ running: false, rules: HEIR_RULES }, "https://mail.example/inbox"),
  typed_legacy: await routed({ running: false, rules: HEIR_RULES }, "https://news.example/today"),
  typed_ask_dead: await routed({ running: false, rules: HEIR_RULES }, "https://ask.example/page"),
  running_app_dead: await receivedRunning(["https://bank.example/page", "https://mail.example/inbox"]),
  app_dead: await startedWith(["https://bank.example/page", "https://mail.example/inbox"], { rules: HEIR_RULES }),
  band_dead: arrivedBy("https://bank.example/page"),
  band_own: arrivedBy("https://mail.example/inbox"),
  band_legacy: arrivedBy("https://news.example/today"),
  here: await hereLine(),
};
const link = ["-new-tab", "https://bank.example/page"];
results.received = {
  // What openIn sent, as the other profile's engine receives it.
  open_in: receive(results.running.sent[0]?.args ?? []),
  // What a rule (no marker) and the default destination ("default") send: both are tracked, for their notices.
  rule: receive([`--${ROUTED_FLAG}`, ...link]),
  default: receive([`--${ROUTED_FLAG}`, `--${ROUTE_BY_FLAG}`, "default", ...link]),
};

// -- #1377: a routed link that reaches a window still starting -------------------------------------------------------

/**
 * The browser's own handler for the -new-tab pairs of a command line from the remote service (BrowserContentHandler's
 * handURIToExistingBrowser): a new selected tab of the top window at once; for a window still opening, once its
 * delayed start-up is done (getPendingWindow); otherwise a new window. `how`: "line" for what was left on a delivered
 * command line, "handler" for a command line the module handed to that handler itself.
 */
function engineHandles(args, how) {
  for (let i = 0; i + 1 < args.length; i++) {
    if (args[i] !== "-new-tab") {
      continue;
    }
    const url = args[++i];
    const top = stand.BrowserWindowTracker.getTopWindow();
    if (top) {
      top.openTab(url, how);
    } else if (state.pendingWindow) {
      state.pendingWindow.then(win => win.openTab(url, how));
    } else {
      state.newWindows.push(url);
    }
  }
}

/**
 * A browser window between its DOMContentLoaded (tracked: the top window) and the end of its delayed start-up, as
 * browser-init.js plays it: one empty tab, and a delayed start-up (startUp) that loads its first page (the home page)
 * into the selected tab, replacing what that tab shows, then resolves delayedStartupPromise. The first page is known
 * by then ("known"), or waits for session restore's answer ("answer": uriToLoadPromise is a promise, which the case
 * resolves with answer()). `log` is what happened to its tabs, in order; `how`, who opened each new tab (the module
 * says how it asked); `noted`, whether the band's arrival tracking was on when it opened.
 */
function startingWindow({ firstLoad = "known", broken = false } = {}) {
  let finish;
  let answer = null;
  const unload = new Set();
  const win = {
    closed: false,
    tabs: ["about:blank"],
    selected: 0,
    log: [],
    how: [],
    noted: [],
    delayedStartupPromise: new Promise(resolve => (finish = resolve)),
    gBrowserInit: {
      delayedStartupFinished: false,
      uriToLoadPromise: firstLoad === "known" ? "about:home" : new Promise(resolve => (answer = resolve)),
    },
    addEventListener(type, listener) {
      if (broken) {
        throw new Error("the window went away"); // a window torn down meanwhile
      }
      if (type === "unload") {
        unload.add(listener);
      }
    },
    removeEventListener(type, listener) {
      unload.delete(listener);
    },
    browserDOMWindow: {
      openURI(link, openWindowInfo, where, flags, principal) {
        const asked = `module where=${where} flags=${flags} system=${principal?.system === true} info=${openWindowInfo}`;
        win.openTab(link.spec, asked);
      },
    },
    openTab(url, how) {
      win.tabs.push(url);
      win.selected = win.tabs.length - 1; // browser.tabs.loadDivertedInBackground is false: the new tab is selected
      win.log.push(`tab ${url}`);
      win.how.push(how);
      win.noted.push(state.enumerated.length > 0);
    },
    // gBrowserInit._delayedStartup: _handleURIToLoad (now, or attached to the promise), then delayedStartupPromise.
    startUp() {
      const load = first => {
        if (first) {
          win.tabs[win.selected] = first; // gBrowser.loadTabs(..., {replace: true})
          win.log.push(`first ${first}`);
        }
      };
      const toLoad = win.gBrowserInit.uriToLoadPromise;
      if (typeof toLoad?.then === "function") {
        toLoad.then(load);
      } else {
        load(toLoad);
      }
      win.gBrowserInit.delayedStartupFinished = true;
      finish();
    },
    answer: () => answer("about:home"),
    close() {
      win.closed = true;
      for (const listener of [...unload]) {
        listener();
      }
    },
  };
  return win;
}

const settle = async () => {
  for (let turn = 0; turn < 50; turn++) {
    await flush();
  }
};

/**
 * Routed command lines delivered while a window starts: each to the module's handler (handleCommandLine), then what
 * it left to the browser's handler. `place`: where that window is when they come ("top": tracked, its delayed
 * start-up not done; "pending": opening, not tracked yet; "started": done; "none": no window). Then (`then`) the window
 * starts ("start") or is closed ("close"), or the case ends there ("none"). `late`: command lines delivered after its
 * delayed start-up and before its first load, which waits for session restore's answer when `firstLoad` is "answer".
 */
async function whileStarting(lines, { firstLoad = "known", place = "top", initial = false, then = "start", late = [], broken = false } = {}) {
  reset();
  const win = startingWindow({ firstLoad, broken });
  if (place === "top") {
    state.topWindow = win;
  } else if (place === "pending") {
    state.pendingWindow = win.delayedStartupPromise.then(() => win); // as BrowserWindowTracker.track resolves it
  } else if (place === "started") {
    state.topWindow = win;
    win.startUp();
    if (firstLoad === "answer") {
      win.answer();
    }
    await settle();
  }
  const received = [];
  const deliver = args => {
    const cmdLine = commandLine(args, { initial, dir: WORKING_DIR });
    NulavioRouting.handleCommandLine(cmdLine);
    received.push({ left: [...cmdLine.left], preventDefault: cmdLine.preventDefault === true });
    engineHandles(cmdLine.left, "line");
  };
  lines.forEach(deliver);
  await settle();
  if (place === "pending") {
    state.topWindow = win; // tracked at its DOMContentLoaded, before its delayed start-up
  }
  if (then === "close") {
    win.close();
  } else if (then === "start" && place !== "started" && place !== "none") {
    win.startUp();
    await settle();
    late.forEach(deliver);
    await settle();
    if (firstLoad === "answer") {
      win.answer();
    }
  }
  await settle();
  const { log, tabs, how, noted } = win;
  const { engineLines, engineDirs, newWindows, logged } = state;
  return { received, log, tabs, how, noted, engineLines, engineDirs, newWindows, logged };
}
// The working directory of the command lines the remote service delivers here (the sending process's).
const WORKING_DIR = { path: "/home/person/Downloads" };
const routedLine = (...urls) => [`--${ROUTED_FLAG}`, ...urls.flatMap(url => ["-new-tab", url])];
const [A, B, C, D] = ["a", "b", "c", "d"].map(name => `https://${name}.example/page`);
// The engine's "Move tab to profile" (browser-profiles.js openTabsInProfile): each moved tab's address, as it is.
const movedTabs = (...values) => [`--${ROUTED_FLAG}`, `--${ROUTE_BY_FLAG}`, "explicit", ...values.flatMap(value => ["-new-tab", value])];
results.starting = {
  rule: await whileStarting([routedLine(A)]),
  explicit: await whileStarting([[`--${ROUTED_FLAG}`, `--${ROUTE_BY_FLAG}`, "explicit", "-new-tab", A]]),
  default: await whileStarting([[`--${ROUTED_FLAG}`, `--${ROUTE_BY_FLAG}`, "default", "-new-tab", A]]),
  in_order: await whileStarting([routedLine(A, B), routedLine(C)], { firstLoad: "answer", late: [routedLine(D)] }),
  after_start_up: await whileStarting([], { firstLoad: "answer", late: [routedLine(A)] }),
  pending: await whileStarting([routedLine(A)], { place: "pending", firstLoad: "answer" }),
  closed: await whileStarting([routedLine(A, B)], { then: "close" }),
  broken: await whileStarting([routedLine(A, B)], { broken: true, then: "none" }),
  started: await whileStarting([routedLine(A)], { place: "started" }),
  no_window: await whileStarting([routedLine(A)], { place: "none" }),
  initial: await whileStarting([routedLine(A)], { initial: true, then: "none" }),
  not_only_new_tabs: await whileStarting([[...routedLine(A), "-new-window", B]], { then: "none" }),
  // Moved tabs that are not all web pages: a web tab and a new tab, and a new tab alone.
  moved_mixed: await whileStarting([movedTabs(A, "about:newtab", B)]),
  moved_not_web: await whileStarting([movedTabs("about:newtab")]),
  // A rule's link, then moved tabs with a new tab among them, then a rule's link: in that order.
  mixed_in_order: await whileStarting([routedLine(A), movedTabs("about:newtab", B), routedLine(C)]),
  moved_mixed_closed: await whileStarting([movedTabs(A, "about:newtab")], { then: "close" }),
};
// #1067: the link menu's refusal, shown in the window of the tab the menu was opened in (NulavioRouting.showRefusal).
// A window's notification box as far as the module uses it; `localize` plays the extension's localizeMessage, which
// answers "" for a message the Shell does not have.
const MESSAGES = {
  err_migrating: "That profile was not opened: protection",
  err_agent_route: "An agent uses this window",
  err_invalid_profile: "That profile does not exist.",
  err_locked: "That profile is locked.",
  err_staging_refused: "Beside this profile's folder",
  err_not_found: "Not found.",
  err_unexpected: "Something went wrong.",
};
const localize = key => MESSAGES[key] ?? "";
// pending: appendNotification waits before it inserts the bar, as the engine's does for a window's first bar (it
// defines the bar's element then, toolkit/content/widgets/notificationbox.js). gate: it waits for that promise, which
// the case resolves once it has changed what it needed meanwhile (#1167).
function fakeWindow({ pending = false, gate = null } = {}) {
  const bars = [];
  const box = {
    PRIORITY_WARNING_MEDIUM: 6,
    getNotificationWithValue: value => bars.find(bar => bar.value === value && !bar.closed) ?? null,
    async appendNotification(value, { label, priority }, buttons) {
      if (pending) {
        await new Promise(resolve => setTimeout(resolve, 5));
      }
      if (gate) {
        await gate;
      }
      bars.push({ value, label, priority, buttons: buttons ?? null, closed: false, close() { this.closed = true; } });
    },
  };
  return { closed: false, gNotificationBox: box, bars };
}
const barsOf = win => win.bars.map(({ label, closed }) => ({ label, closed }));
// The bridge's lookup of the menu's tab (tabManager.get(tabId, null)), which the module asks when the bar is about to be
// shown (#1167): `answers` plays it call by call, a window for a tab in it, undefined while a tab being moved to a new
// window has no wrapper yet (that window has not adopted it, the engine's gBrowserInit.isAdoptingTab), null for a tab
// closed meanwhile; the last answer repeats, and a case may change them while the refusal waits. `asked` counts calls.
function tabLookup(answers) {
  const lookup = () => {
    const answer = answers[Math.min(lookup.asked++, answers.length - 1)];
    return answer ? { window: answer } : answer;
  };
  lookup.asked = 0;
  return lookup;
}
// The bridge's showRefusal (experiments/routing/parent.js): the menu's tab and the code; the module looks the tab up.
const refuse = (lookup, code, ask = localize) => NulavioRouting.showRefusal(lookup, code, ask);
// The module's timers and clock (#1167): its time limit is read from ChromeUtils.now, the Shell's clock above (#1093),
// which these cases, run last, move on themselves: each of the module's timers fires at once here and moves the clock by
// `step` ms, its own delay when unset, more for a main thread that stalled meanwhile. `slept` sums the delays the
// module asked for.
clock.now = Math.max(clock.now, 1e6);
async function withTimers(step, run) {
  const factory = Cc["@mozilla.org/timer;1"];
  const createInstance = factory.createInstance;
  const timers = { slept: 0 };
  factory.createInstance = () => ({
    initWithCallback(callback, ms) {
      timers.slept += ms;
      clock.now += step ?? ms;
      setTimeout(callback, 0);
    },
  });
  try {
    return await run(timers);
  } finally {
    factory.createInstance = createInstance;
  }
}
async function shownRefusal(codes, win = fakeWindow()) {
  if (typeof NulavioRouting.showRefusal !== "function") {
    return { missing: true }; // before #1067: the other cases still run
  }
  const asked = [];
  const ask = key => (asked.push(key), localize(key));
  const answers = [];
  for (const code of codes) {
    answers.push(await refuse(() => ({ window: win }), code, ask));
  }
  const bars = (win?.bars ?? []).map(({ value, label, priority, buttons, closed }) => ({ value, label, priority, buttons, closed }));
  return { answers, asked, bars };
}
// Two refusals in one window, the second before the first bar is in (OCR review of #1133, round 1): one bar is left.
async function overlappingRefusals(codes) {
  if (typeof NulavioRouting.showRefusal !== "function") {
    return { missing: true };
  }
  const win = fakeWindow({ pending: true });
  const answers = await Promise.all(codes.map(code => refuse(() => ({ window: win }), code)));
  return { answers, bars: barsOf(win) };
}
// One refusal whose tab is looked up as `answers` plays it (OCR review of #1133, round 2), the clock moved by `step`
// at each of the module's timers (#1167).
async function refusalForTab(answers, step) {
  if (typeof NulavioRouting.showRefusal !== "function") {
    return { missing: true };
  }
  return withTimers(step, async timers => {
    const win = fakeWindow();
    const lookup = tabLookup(answers.map(answer => (answer === "tab" ? win : answer)));
    const shown = await refuse(lookup, "migrating");
    return { shown, lookups: lookup.asked, slept: timers.slept, bars: barsOf(win) };
  });
}
// #1167: a second refusal from the same tab comes while the first one's bar is on its way (the engine's
// appendNotification waits before a window's first bar), and the tab is closed or moved to another window meanwhile.
async function queuedBehindAnother(change) {
  let release;
  const first = fakeWindow({ gate: new Promise(resolve => (release = resolve)) });
  const second = fakeWindow();
  const answers = [first];
  const shown = Promise.all([refuse(tabLookup([first]), "migrating"), refuse(tabLookup(answers), "agent-route")]);
  await flush(); // the first bar is being appended
  answers[0] = change === "closed" ? null : second;
  release();
  return { shown: await shown, first: barsOf(first), second: barsOf(second) };
}
// #1167: two refusals from one tab, the older waiting for the tab's window (`older`, as tabLookup plays it) while the
// newer one's lookup answers at once.
async function olderLookupWaits(older) {
  return withTimers(undefined, async () => {
    const win = fakeWindow();
    const shown = await Promise.all([
      refuse(tabLookup(older.map(answer => (answer === "tab" ? win : answer))), "migrating"),
      refuse(tabLookup([win]), "agent-route"),
    ]);
    return { shown, bars: barsOf(win) };
  });
}
// What a refusal's promise has come to after `turns` turns of the event loop (no real time): "pending" if nothing yet.
async function settledAfter(promise, turns) {
  let state = "pending";
  promise.then(
    value => (state = value),
    e => (state = `error: ${e?.message}`),
  );
  for (let turn = 0; turn < turns; turn++) {
    await flush();
  }
  return state;
}
// #1167: one queue for the refusals of every window. A bar whose append fails, or never ends (the engine waits for the
// bar's element to be defined before a window's first bar, and a window that goes away meanwhile may never answer),
// does not hold back a later refusal in another window.
async function afterABrokenBar(append) {
  return withTimers(undefined, async () => {
    const broken = fakeWindow();
    broken.gNotificationBox.appendNotification = append;
    const other = fakeWindow();
    const first = refuse(() => ({ window: broken }), "migrating");
    const second = refuse(() => ({ window: other }), "agent-route");
    return { first: await settledAfter(first, 5), second: await settledAfter(second, 5), bars: barsOf(other) };
  });
}
results.refusal = {
  migrating: await shownRefusal(["migrating"]),
  agent_route: await shownRefusal(["agent-route"]),
  invalid_profile: await shownRefusal(["invalid-profile"]),
  locked: await shownRefusal(["locked"]),
  staging_refused: await shownRefusal(["staging-refused"]),
  not_found: await shownRefusal(["not-found"]),
  unknown: await shownRefusal(["no-such-code"]),
  not_a_code: await shownRefusal(["Type error for parameter <b>"]),
  again: await shownRefusal(["migrating", "agent-route"]),
  overlapping: await overlappingRefusals(["migrating", "agent-route"]),
  no_window: await shownRefusal(["migrating"], null),
  closed_window: await shownRefusal(["migrating"], { ...fakeWindow(), closed: true }),
  tab_here: await refusalForTab(["tab"]),
  tab_moving: await refusalForTab([undefined, undefined, "tab"]),
  tab_closed: await refusalForTab([null]),
  tab_never_settles: await refusalForTab([undefined]),
  // #1167: the main thread stalls, so each timer fires a second or six after it was due.
  tab_never_settles_slowly: await refusalForTab([undefined], 1000),
  tab_settles_after_the_limit: await refusalForTab([undefined, "tab"], 6000),
  queued_tab_closed: await queuedBehindAnother("closed"),
  queued_tab_moved: await queuedBehindAnother("moved"),
  older_lookup_waits: await olderLookupWaits([undefined, undefined, "tab"]),
  older_lookup_never_settles: await olderLookupWaits([undefined]),
  after_a_failed_bar: await afterABrokenBar(async () => {
    throw new Error("the window went away");
  }),
  after_a_bar_that_never_ends: await afterABrokenBar(() => new Promise(() => {})),
};

process.stdout.write(JSON.stringify(results));
