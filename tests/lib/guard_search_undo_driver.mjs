// Runs the Guard's start-up check and "Restore previous engine" (resolve(id, "undo") on a search-changed finding,
// browser/shell/modules/NulavioGuard.sys.mjs) against stand-ins for the engine's search service and the record (#896).
// Each case writes a record whose search defaults are `record`, starts a fresh Guard with the engine's defaults at
// `now` and the engines in `installed`, then clicks undo `clicks` times. Prints, as JSON, for each case: the findings
// of the check, what each click answered (the findings left, or the error's code) with the engine's defaults and the
// finding after it, and the record's search defaults at the end. Used by tests/unit/test_shell.py
// (GuardSearchUndoTest).
//
//     node tests/lib/guard_search_undo_driver.mjs <NulavioGuard module>

import { pathToFileURL } from "node:url";

const files = new Map(); // the record, by path
const search = { default: null, private: null, installed: new Set(), unreadable: false, set: [] };
let shutdown;
const engine = name => (search.installed.has(name) ? { name, hidden: search.hidden === name } : null);

globalThis.Ci = {
  nsIFile: {},
  nsIPrefBranch: { PREF_INVALID: 0, PREF_STRING: 32, PREF_INT: 64, PREF_BOOL: 128 },
  nsIEnterprisePolicies: { ACTIVE: 1 },
  nsIX509CertDB: {},
  nsIPKCS11ModuleDB: {},
  nsITimer: { TYPE_ONE_SHOT: 0 },
};
globalThis.Cc = {
  "@mozilla.org/timer;1": { createInstance: () => ({ initWithCallback: () => {}, cancel: () => {} }) },
  "@mozilla.org/security/x509certdb;1": { getService: () => ({ getCerts: async () => [] }) },
  "@mozilla.org/security/pkcs11moduledb;1": { getService: () => ({ listModules: async () => [] }) },
};
globalThis.PathUtils = { join: (...parts) => parts.join("/"), filename: path => path.split("/").at(-1) };
const missing = async () => {
  throw new Error("no such file");
};
globalThis.IOUtils = {
  readJSON: async path => {
    if (!files.has(path)) {
      throw new Error("no such file");
    }
    return structuredClone(files.get(path));
  },
  writeJSON: async (path, data) => {
    if (search.diskFull) throw new Error("record write failed");
    files.set(path, structuredClone(data));
  },
  setPermissions: async () => {},
  getChildren: missing,
  readUTF8: missing,
  read: missing,
  stat: missing,
};
globalThis.Services = {
  prefs: {
    prefIsLocked: () => false,
    prefHasUserValue: () => false,
    getPrefType: () => 0,
    getChildList: () => [],
    getBoolPref: (name, fallback) => {
      if (name === "browser.search.separatePrivateDefault.enabled") return search.split;
      if (name === "browser.search.separatePrivateDefault.featureGate") return search.gate;
      return fallback;
    },
    getDefaultBranch: () => ({ getStringPref: (name, fallback) => fallback }),
    addObserver: () => {},
    removeObserver: () => {},
  },
  obs: { addObserver: () => {}, removeObserver: () => {}, notifyObservers: () => {} },
  perms: { ALLOW_ACTION: 1, getAllByTypes: () => [] },
  wm: { getEnumerator: () => [] },
  tm: { dispatchToMainThread: () => {} },
  dirsvc: { get: key => ({ path: `/${key}` }) },
  appinfo: { appBuildID: "20261127000000" },
  policies: { status: 0 },
};
const fakes = {
  SearchService: {
    CHANGE_REASON: { USER: "user", USER_PRIVATE_SPLIT: "user_private_split" },
    init: async () => {
      if (search.unreadable) {
        throw new Error("the search service could not be read");
      }
    },
    getDefault: async () => engine(search.default),
    getDefaultPrivate: async () => engine(search.gate && search.split ? search.private : search.default),
    getEngineByName: engine,
    setDefault: async (e, reason) => {
      search.set.push(["default", e.name, reason]);
      if (e.name !== search.ignored) search.default = e.name;
    },
    setDefaultPrivate: async (e, reason) => {
      search.set.push(["private", e.name, reason]);
      if (search.rejectPrivate) throw new Error("setter rejected");
      search.split = true;
      if (search.gate) search.private = e.name;
      else search.default = e.name;
    },
  },
  AddonManager: {
    STATE_POSTPONED: 7,
    getAddonsByTypes: async () => [],
    getAllInstalls: async () => [],
    getAddonByID: async () => null,
    addAddonListener: () => {},
    addInstallListener: () => {},
  },
  AddonManagerPrivate: { getNewSideloads: async () => [] },
  AsyncShutdown: { appShutdownConfirmed: { addBlocker: (_name, callback) => { shutdown = callback; } } },
  NulavioAI: { workspaceAgent: async () => null },
};
globalThis.ChromeUtils = {
  defineESModuleGetters(lazy, modules) {
    for (const name of Object.keys(modules)) {
      if (name in fakes) {
        Object.defineProperty(lazy, name, { get: () => fakes[name] });
      }
    }
  },
  generateQI: () => () => {},
};

const guard = await import(pathToFileURL(process.argv[2]).href);
const Guard = guard.NulavioGuard.constructor;
const path = PathUtils.join(Services.dirsvc.get("ProfD").path, guard.RECORD);

const service = fakes.SearchService;
const brief = f => (f ? { before: f.before, after: f.after } : null);
const finding = g => g.findings().find(f => f.kind === "search-changed");
const saved = () => brief(files.get(path).pending.find(f => f.kind === "search-changed"));

async function restart() {
  const g = new Guard();
  await g.check();
  return g;
}

async function profile({ record, now, installed, pending = [], ...options }) {
  files.clear();
  const snapshot = { build: Services.appinfo.appBuildID, extensions: {}, prefs: {}, roots: {}, modules: {},
    hosts: {}, policies: null, userJs: null };
  if (record !== undefined) snapshot.search = record;
  files.set(path, { schema: 1, snapshot, pending, expected: {}, owned: {} });
  Object.assign(search, { ...now, installed: new Set(installed), unreadable: false, set: [], gate: true, split: true,
    ignored: null, hidden: null, diskFull: false, rejectPrivate: false, ...options });
  fakes.SearchService = service;
  return restart();
}

async function click(g) {
  search.set = [];
  let answer;
  try {
    answer = { left: (await g.resolve("search-changed:search", "undo")).length };
  } catch (e) {
    answer = { error: e?.code ?? String(e) };
  }
  return { ...answer, set: search.set, split: search.split,
    engine: { default: search.default, private: search.gate && search.split ? search.private : search.default },
    finding: brief(finding(g)), saved: saved() };
}

async function start({ clicks = 1, ...options }) {
  const g = await profile(options);
  const out = { found: brief(finding(g)), others: g.findings().filter(f => f.kind !== "search-changed").length, clicks: [] };
  for (let i = 0; i < clicks && finding(g); i++) out.clicks.push(await click(g));
  out.record = files.get(path).snapshot.search ?? null;
  return out;
}

const all = ["A", "B", "C", "D"]; // A and B: the previous defaults; C and D: what they are now
const was = { default: "A", private: "B" };
const changed = { default: "C", private: "D" };
const out = {
  // Both previous engines installed: both are put back.
  both: await start({ record: was, now: changed, installed: all }),
  // The previous regular engine is gone: the private one is put back, the regular one stays and is still reported.
  regularGone: await start({ record: was, now: changed, installed: ["B", "C", "D"], clicks: 2 }),
  // The previous private engine is gone: the regular one is put back, the private one stays and is still reported.
  privateGone: await start({ record: was, now: changed, installed: ["A", "C", "D"], clicks: 2 }),
  // Neither is installed: nothing is changed.
  neither: await start({ record: was, now: changed, installed: ["C", "D"] }),
  // Only the private default changed, and its previous engine is gone: the regular default is not touched.
  privateOnlyGone: await start({ record: { default: "C", private: "B" }, now: changed, installed: ["C", "D"] }),
  // Only the private default changed, and its previous engine is there: only it is put back.
  privateOnly: await start({ record: { default: "C", private: "B" }, now: changed, installed: all }),
  // OpenCodeReview round 2 on #876: a record whose search defaults could not be read at its start (null), and a
  // record from before the search check (no field): nothing to compare against, and the record takes them now.
  recordNull: await start({ record: null, now: changed, installed: all }),
  recordWithout: await start({ record: undefined, now: changed, installed: all }),
  // The defaults cannot be read at this start: the record keeps the ones it had, for the next start to compare with.
  unreadableNow: await start({ record: was, now: changed, installed: all, unreadable: true }),
};
const options = { record: was, now: changed, installed: all };
out.fallback = await start({ ...options, ignored: "A" });
out.hidden = await start({ ...options, hidden: "A" });
out.linkedMissing = await start({ ...options, record: { default: "A", private: "A" }, installed: ["C"], split: false });
out.linked = await start({ ...options, record: { default: "A", private: "A" }, split: false });
out.gated = await start({ ...options, gate: false });
out.coupledRegularOnly = await start({ ...options, record: { default: "A", private: "C" }, split: false });
out.rejected = await start({ ...options, rejectPrivate: true });

let g = await profile({ ...options, installed: ["B", "C", "D", "E"] });
await click(g);
search.private = "E"; // the other context changed while closed
g = await restart();
out.nextChange = brief(finding(g));
out.nextClick = await click(g);
search.installed.add("A");
search.default = "A"; // the user puts it back through Search settings
await shutdown();
out.voluntary = saved();

for (const missing of [true, false]) {
  g = await profile({ ...options, installed: missing ? ["B", "C", "D"] : all });
  search.diskFull = true;
  const failed = await click(g);
  search.diskFull = false;
  g = await restart(); // old record still on disk, engines already changed
  out[missing ? "diskPartial" : "diskFullRestore"] = { failed, reopened: brief(finding(g)) };
}

g = await profile({ ...options, unreadable: true });
search.unreadable = false;
await shutdown(); // first successful read after startup
out.deferred = saved();
g = await restart();
fakes.SearchService = undefined;
out.unavailable = await click(g);
g = await profile({ ...options, record: null, pending: [
  { id: "search-changed:search", key: "search", kind: "search-changed", before: null, after: changed },
] });
out.legacy = { card: brief(finding(g)), record: files.get(path).snapshot.search };
console.log(JSON.stringify(out));
