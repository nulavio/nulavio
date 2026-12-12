// Runs the Shell's start for the engine's fingerprinting set (#654: applyAccessibility in
// browser/shell/modules/NulavioFingerprinting.sys.mjs, from its watch()) against a stand-in for the engine's prefs,
// then the Guard's own comparison (compareSnapshots, and withoutOwnValues in browser/shell/modules/NulavioGuard.sys.mjs)
// between the record of the last start (its prefs, and the set it kept as Nulavio's own) and the prefs after it.
// Prints, as JSON, for each case: the set after the start, what the module told the Guard, and the findings with and
// without what the record and the module say is Nulavio's own. The `checked` cases run the Guard's own start-up check
// (check(), then the look it asks for) on a fresh Guard, with the record and the engine's other parts stood in for,
// and something done while that check is still at work (OpenCodeReview on #825). The `launcherSeed` cases run the same
// check for a setting whose seed came after profiles were in use (#1319, SEEDS_ADDED_LATER), over two starts: the
// launcher's write, then the value the engine did not save because the default branch holds it
// (withoutDefaultInEffect), each with the default branch and the locks of that case. Used by
// tests/unit/test_fingerprinting_shell.py and tests/unit/test_prefs_and_guard.py; the real engine is exercised by
// tests/integration/test_guard.py (07).
//
//     node tests/lib/guard_own_writes_driver.mjs <NulavioGuard module> <NulavioFingerprinting module>

import { pathToFileURL } from "node:url";

const OVERRIDES = "privacy.fingerprintingProtection.overrides";
const WRITTEN = "nulavio.fingerprinting.overridesWritten";
const SHARE = "nulavio.fingerprinting.shareAccessibility";
const TREAT = "security.ssl.treat_unsafe_negotiation_as_broken"; // seeded after profiles were in use (#1319)
const HTTPS_ONLY = "dom.security.https_only_mode"; // watched and seeded from the start
const NEW_TAB = "browser.newtabpage.enabled"; // the same, seeded false
const ACCESSIBILITY = "+CSSPrefersReducedMotion,+CSSPrefersContrast,+CSSPrefersReducedTransparency";
// The build's default of this start, and an earlier build's, which had one entry fewer.
const DEFAULT = `+CanvasRandomization,+WebGLRenderInfo,${ACCESSIBILITY},+JSDateTimeUTC`;
const CURRENT = "+CanvasRandomization,+WebGLRenderInfo,+JSDateTimeUTC"; // what the module makes of it
const EARLIER = "+CanvasRandomization,+JSDateTimeUTC";

// -- stand-ins for what the engine gives the modules ---------------------------------------------------

let user = new Map(); // the profile's own values
const defaults = new Map([[OVERRIDES, DEFAULT]]); // the default branch
const locked = new Set(); // settings locked (a policy or autoconfig): the engine gives their default-branch value
const read = (name, fallback) =>
  user.has(name) && !locked.has(name) ? user.get(name) : defaults.has(name) ? defaults.get(name) : fallback;
const typeOf = value => ({ boolean: PREF.PREF_BOOL, number: PREF.PREF_INT, string: PREF.PREF_STRING })[typeof value] ?? PREF.PREF_INVALID;
/** A default-branch getter: its value, else the fallback given, else the engine's error (a setting without a default). */
const fromDefault = (name, fallback) => {
  if (defaults.has(name)) {
    return defaults.get(name);
  }
  if (fallback !== undefined) {
    return fallback;
  }
  throw new Error("NS_ERROR_UNEXPECTED");
};
const PREF = { PREF_INVALID: 0, PREF_STRING: 32, PREF_INT: 64, PREF_BOOL: 128 };
const observers = []; // [domain, observer]: who listens to which prefs
/** A pref changed in the browser: its observers hear of it, as the engine tells them. */
function changed(name) {
  for (const [domain, observer] of [...observers]) {
    if (name.startsWith(domain)) {
      (observer.observe ?? observer).call(observer, null, "nsPref:changed", name);
    }
  }
}
const files = new Map(); // the record, by path
const timers = []; // callbacks of the timers the Guard set, run by runTimers()
let searchInit = null; // what happens while the Guard's snapshot waits for the search service, after it read the prefs

globalThis.Ci = {
  nsIFile: {},
  nsIPrefBranch: PREF,
  nsIEnterprisePolicies: { ACTIVE: 1 },
  nsIX509CertDB: {},
  nsIPKCS11ModuleDB: {},
  nsITimer: { TYPE_ONE_SHOT: 0 },
};
globalThis.Cc = {
  "@mozilla.org/timer;1": {
    createInstance: () => ({ initWithCallback: callback => timers.push(callback), cancel: () => {} }),
  },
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
  writeJSON: async (path, data) => void files.set(path, structuredClone(data)),
  setPermissions: async () => {},
  getChildren: missing,
  readUTF8: missing,
  read: missing,
  stat: missing,
};
globalThis.Services = {
  prefs: {
    prefIsLocked: name => locked.has(name),
    prefHasUserValue: name => user.has(name),
    getPrefType: name => typeOf(read(name, undefined)),
    getChildList: prefix => [...new Set([...user.keys(), ...defaults.keys()])].filter(name => name.startsWith(prefix)),
    getBoolPref: read,
    getIntPref: read,
    getStringPref: read,
    setBoolPref: (name, value) => user.set(name, Boolean(value)),
    setStringPref: (name, value) => user.set(name, String(value)),
    clearUserPref: name => user.delete(name),
    // The type is the setting's, as the engine's (a setting with only a user value has one), the value the default's.
    getDefaultBranch: () => ({ getPrefType: name => typeOf(read(name, undefined)), getBoolPref: fromDefault, getIntPref: fromDefault, getStringPref: fromDefault }),
    addObserver: (domain, observer) => observers.push([domain, observer]),
    removeObserver: (domain, observer) => {
      const at = observers.findIndex(([d, o]) => d === domain && o === observer);
      if (at >= 0) {
        observers.splice(at, 1);
      }
    },
  },
  obs: { addObserver: () => {}, removeObserver: () => {}, notifyObservers: () => {} },
  perms: { ALLOW_ACTION: 1, getAllByTypes: () => [] },
  wm: { getEnumerator: () => [] },
  tm: { dispatchToMainThread: () => {} },
  dirsvc: { get: key => ({ path: `/${key}` }) },
  appinfo: { appBuildID: "20261126000000" },
  policies: { status: 0 },
};

// What the fingerprinting module tells the Guard, recorded and passed on to the real one.
const told = [];
let guard = null;
let target = null; // the Guard that takes it: the module's own, or the fresh one a `checked` case runs
const fakes = {
  SearchService: {
    init: async () => {
      await searchInit?.();
    },
    getDefault: async () => null,
    getDefaultPrivate: async () => null,
  },
  NulavioGuard: {
    ownPrefValue(name, value, from) {
      told.push({ name, value, from });
      (target ?? guard.NulavioGuard).ownPrefValue(name, value, from); // the real one takes it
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
  AsyncShutdown: { appShutdownConfirmed: { addBlocker: () => {} } },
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

guard = await import(pathToFileURL(process.argv[2]).href);
const { NulavioFingerprinting } = await import(pathToFileURL(process.argv[3]).href);
const Guard = guard.NulavioGuard.constructor;

/** The prefs the Guard's record keeps of these: the profile's own values only (NulavioGuard's #prefs). */
function recorded(values) {
  return Object.fromEntries(Object.entries(values).filter(([name, value]) => name !== WRITTEN && value !== null));
}

/** One start: the profile as the last session left it (`profile`), the Guard's record of that session (`record`, its
    prefs) and the value it kept as Nulavio's own (`owned`, what the module told it at that start). */
function start(profile, record = profile, owned = {}) {
  user = new Map(Object.entries(profile).filter(([, value]) => value !== null));
  told.length = 0;
  NulavioFingerprinting.unwatch();
  NulavioFingerprinting.watch();
  const now = Object.fromEntries([SHARE, OVERRIDES].map(name => [name, user.has(name) ? user.get(name) : null]));
  const findings = guard.compareSnapshots({ prefs: recorded(record) }, { prefs: recorded(now) });
  // What the module holds as its own at this start, and what it found before it wrote that: its last word, as the
  // real Guard keeps it.
  const last = told.at(-1);
  const ownNow = last && last.value !== null ? { [last.name]: last.value } : {};
  const ownFrom = last && last.value !== null && last.from !== null ? { [last.name]: last.from } : {};
  const kept = Guard.withoutOwnValues(findings, owned, ownNow, ownFrom);
  const brief = list => list.map(f => [f.key, f.before, f.after]);
  return { set: now[OVERRIDES], written: user.get(WRITTEN) ?? null, told: told.map(t => t.value), findings: brief(findings), reported: brief(kept) };
}

const out = { current: CURRENT };
const ownCurrent = { [OVERRIDES]: CURRENT };
// A build whose default changed: the set the module wrote at the last start, which the record kept as Nulavio's, is
// written again from the new default.
out.ownUpdate = start({ [SHARE]: true, [OVERRIDES]: EARLIER, [WRITTEN]: EARLIER }, undefined, { [OVERRIDES]: EARLIER });
// The same build again: the set is the same, nothing is written.
out.sameBuild = start({ [SHARE]: true, [OVERRIDES]: CURRENT, [WRITTEN]: CURRENT }, undefined, ownCurrent);
// A set put in the closed profile, which the module leaves as it is (the person's own, as far as it can tell).
out.outsidePlain = start({ [SHARE]: true, [OVERRIDES]: "+CanvasRandomization", [WRITTEN]: CURRENT }, {
  [SHARE]: true,
  [OVERRIDES]: CURRENT,
}, ownCurrent);
// A set put in the closed profile that the module then writes again, without the accessibility entry in it.
out.outsideStripped = start({ [SHARE]: true, [OVERRIDES]: "+CanvasRandomization,+CSSPrefersContrast", [WRITTEN]: CURRENT }, {
  [SHARE]: true,
  [OVERRIDES]: CURRENT,
}, ownCurrent);
// A set and the module's memory of it both forged in the closed profile, with a build whose default changed, and a
// record that did not keep the earlier set as Nulavio's: the module takes the set for its own and writes the build's.
out.forgedWritten = start({ [SHARE]: true, [OVERRIDES]: "+JSDateTimeUTC", [WRITTEN]: "+JSDateTimeUTC" }, {
  [SHARE]: true,
  [OVERRIDES]: EARLIER,
});
// The same forgery on a profile whose record kept the earlier set as Nulavio's: the module writes the build's set over
// the forged one and its memory, so the profile ends as after Nulavio's own update (the same set and memory as
// ownUpdate), but the module did not write over the set the record kept, so the change is still reported
// (OpenCodeReview on #825, round 3).
out.forgedOverwritten = start({ [SHARE]: true, [OVERRIDES]: "+JSDateTimeUTC", [WRITTEN]: "+JSDateTimeUTC" }, {
  [SHARE]: true,
  [OVERRIDES]: EARLIER,
}, { [OVERRIDES]: EARLIER });
// A set of the person's own, in the record, and only the module's memory forged in the closed profile to name it
// (OpenCodeReview on #825): the module takes the set for its own and writes the build's set over it. The record never
// held that set as the module's, so the change is still reported.
out.forgedMemoryOnly = start({ [SHARE]: true, [OVERRIDES]: "+CanvasRandomization", [WRITTEN]: "+CanvasRandomization" }, {
  [SHARE]: true,
  [OVERRIDES]: "+CanvasRandomization",
});
// The setting turned on in the closed profile: the module writes a set where there was none.
out.shareOutside = start({ [SHARE]: true }, {});
// The setting off: nothing is written or told at a start.
out.shareOff = start({ [OVERRIDES]: EARLIER, [WRITTEN]: EARLIER }, undefined, { [OVERRIDES]: EARLIER });
/** The Guard's timers, run until none is left (each look it asked for, in order). */
async function runTimers() {
  while (timers.length) {
    await timers.shift()();
    await new Promise(resolve => setTimeout(resolve, 0));
  }
}

/** One start through the Guard's own check (OpenCodeReview on #825): the profile as the last session left it, the
    record of that session (its prefs and the set it kept as Nulavio's own), `during`, what happens while the check
    is still at work, after it read the prefs, and `engine`, the default-branch values (`defaults`, besides the
    fingerprinting set's) and the settings locked (`locked`) for this start only (#1319). Gives the check's findings,
    the record it wrote then, and the record after the look it asked for. */
async function checked(profile, record, owned, during = null, engine = {}) {
  const added = Object.entries(engine.defaults ?? {});
  for (const [name, value] of added) {
    defaults.set(name, value);
  }
  (engine.locked ?? []).forEach(name => locked.add(name));
  try {
    return await checkedOnce(profile, record, owned, during);
  } finally {
    added.forEach(([name]) => name !== OVERRIDES && defaults.delete(name));
    locked.clear();
  }
}

async function checkedOnce(profile, record, owned, during) {
  const fresh = new Guard();
  target = fresh;
  timers.length = 0;
  files.clear();
  const path = PathUtils.join(Services.dirsvc.get("ProfD").path, guard.RECORD);
  const snapshot = { build: Services.appinfo.appBuildID, extensions: {}, prefs: recorded(record), roots: {}, modules: {} };
  Object.assign(snapshot, { hosts: {}, policies: null, userJs: null, search: { default: null, private: null } });
  files.set(path, { schema: 1, snapshot, pending: [], expected: {}, owned });
  user = new Map(Object.entries(profile).filter(([, value]) => value !== null));
  told.length = 0;
  NulavioFingerprinting.unwatch();
  NulavioFingerprinting.watch(); // the Shell's start, before the Guard's check
  searchInit = during;
  let result;
  try {
    result = await fresh.check();
  } finally {
    searchInit = null;
  }
  const atCheck = structuredClone(files.get(path));
  await runTimers();
  const after = files.get(path);
  target = null;
  NulavioFingerprinting.unwatch();
  const brief = list => list.map(f => [f.key, f.before, f.after]);
  return {
    reported: brief(result.findings),
    atCheck: { prefs: atCheck.snapshot.prefs, owned: atCheck.owned },
    after: { prefs: after.snapshot.prefs, owned: after.owned, pending: brief(after.pending) },
  };
}

const lastStart = [{ [SHARE]: true, [OVERRIDES]: EARLIER }, { [OVERRIDES]: EARLIER }]; // the record of the last start
out.checked = {
  // Nulavio's own update, as in ownUpdate, through the real check.
  ownUpdate: await checked({ [SHARE]: true, [OVERRIDES]: EARLIER, [WRITTEN]: EARLIER }, ...lastStart),
  // The same, and the person turns the setting off in Settings while the check is at work: the module clears its set
  // and tells the Guard it holds none. The check still pairs the prefs it read with what was Nulavio's then.
  turnedOff: await checked({ [SHARE]: true, [OVERRIDES]: EARLIER, [WRITTEN]: EARLIER }, ...lastStart, () => {
    user.set(SHARE, false);
    changed(SHARE);
  }),
  // A set put in the closed profile without the module's memory of it (so the module holds none), and a value
  // declared as Nulavio's own only after the check read the prefs: it does not hide the change it found.
  declaredLate: await checked({ [SHARE]: true, [OVERRIDES]: CURRENT }, ...lastStart, () => {
    target.ownPrefValue(OVERRIDES, CURRENT);
  }),
  // OpenCodeReview on #825 (round 3): this build's set and the module's memory of it copied into the closed profile.
  // The module finds its set already there and writes nothing, so the change since the record is not its own.
  copiedSet: await checked({ [SHARE]: true, [OVERRIDES]: CURRENT, [WRITTEN]: CURRENT }, ...lastStart),
  // The set and the module's memory both taken out of the closed profile: the module writes this build's set where
  // there was none, not over the one the record kept as Nulavio's.
  removedSet: await checked({ [SHARE]: true }, ...lastStart),
  // A set and the module's memory forged in the closed profile: the module writes this build's set over the forged
  // one, not over the one the record kept as Nulavio's.
  forgedOverwritten: await checked({ [SHARE]: true, [OVERRIDES]: "+JSDateTimeUTC", [WRITTEN]: "+JSDateTimeUTC" }, ...lastStart),
  // The same forgery with the same build: the module writes back the very set the record kept, so the check reads no
  // change, as before #654 (an edit undone before the check reads the prefs leaves nothing to report).
  sameBuildOverwritten: await checked(
    { [SHARE]: true, [OVERRIDES]: "+JSDateTimeUTC", [WRITTEN]: "+JSDateTimeUTC" },
    { [SHARE]: true, [OVERRIDES]: CURRENT },
    ownCurrent
  ),
};
// The Guard's filter alone: from exactly the record's own value to exactly the one held now, written over exactly the
// record's own value, and only for that setting.
const finding = { id: `pref-changed:${OVERRIDES}`, kind: "pref-changed", key: OVERRIDES, before: EARLIER, after: CURRENT };
const was = { [OVERRIDES]: EARLIER };
out.filter = {
  same: Guard.withoutOwnValues([finding], was, ownCurrent, was).length,
  otherBefore: Guard.withoutOwnValues([{ ...finding, before: "+JSDateTimeUTC" }], was, ownCurrent, was).length,
  otherAfter: Guard.withoutOwnValues([{ ...finding, after: "+JSDateTimeUTC" }], was, ownCurrent, was).length,
  notOwnedThen: Guard.withoutOwnValues([finding], {}, ownCurrent, was).length,
  notOwnedNow: Guard.withoutOwnValues([finding], was, {}, was).length,
  otherFrom: Guard.withoutOwnValues([finding], was, ownCurrent, { [OVERRIDES]: "+JSDateTimeUTC" }).length,
  notWritten: Guard.withoutOwnValues([finding], was, ownCurrent, ownCurrent).length,
  noFrom: Guard.withoutOwnValues([finding], was, ownCurrent).length,
  otherName: Guard.withoutOwnValues([{ ...finding, key: "network.proxy.type", id: "pref-changed:network.proxy.type" }], was, ownCurrent, was).length,
  otherKind: Guard.withoutOwnValues([{ ...finding, kind: "userjs-changed" }], was, ownCurrent, was).length,
  none: Guard.withoutOwnValues([finding]).length,
};
// #1319: the source launcher writes a seed the baseline added for a watched setting into a closed profile it ran
// before, at the first start after the update, where the record has no value for it. Through the Guard's own check.
const build = { defaults: { [TREAT]: true } }; // the build's distribution.ini
const seeded = await checked({ [TREAT]: true }, {}, {}, null, build);
out.launcherSeed = {
  seeds: guard.SEEDS_ADDED_LATER,
  seeded,
  // The next start: the engine did not save the launcher's value, which equals the default (Preferences.cpp,
  // UserValueToStringForSaving), so prefs.js has none, the launcher writes nothing ("default" in seed_states), and the
  // record is the one the start before wrote.
  dropped: await checked({}, seeded.after.prefs, {}, null, build),
  // The same for the seeds of watched settings that came with the watch, on a profile the launcher made: those that
  // distribution.ini also sets, the fingerprinting set among them while the Shell does not write its own (SHARE off).
  droppedFromTheStart: await checked({}, { [HTTPS_ONLY]: true, [NEW_TAB]: false, [OVERRIDES]: DEFAULT }, {}, null, {
    defaults: { [HTTPS_ONLY]: true, [NEW_TAB]: false },
  }),
  // Anything else about that setting is still reported: off where it had no value, turned on from off, taken out
  // where the default branch has no value for it or holds off, off after the launcher's write, locked off.
  off: await checked({ [TREAT]: false }, {}, {}, null, build),
  fromOff: await checked({ [TREAT]: true }, { [TREAT]: false }, {}, null, build),
  removed: await checked({}, { [TREAT]: true }, {}),
  removedDefaultOff: await checked({}, { [TREAT]: true }, {}, null, { defaults: { [TREAT]: false } }),
  offAfterSeed: await checked({ [TREAT]: false }, seeded.after.prefs, {}, null, build),
  lockedOff: await checked({}, seeded.after.prefs, {}, null, { defaults: { [TREAT]: false }, locked: [TREAT] }),
  lockedOffFromNone: await checked({}, {}, {}, null, { defaults: { [TREAT]: false }, locked: [TREAT] }),
  // A watched setting that is not in the list, from none to its seed's value, as before.
  other: await checked({ [HTTPS_ONLY]: true }, {}, {}),
};
// The filter alone: only a setting change, from no value, to exactly the listed value, of a listed setting.
const seedFinding = { id: `pref-changed:${TREAT}`, kind: "pref-changed", key: TREAT, before: null, after: true };
out.launcherSeed.filter = {
  same: Guard.withoutLauncherSeeds([seedFinding]).length,
  fromFalse: Guard.withoutLauncherSeeds([{ ...seedFinding, before: false }]).length,
  toFalse: Guard.withoutLauncherSeeds([{ ...seedFinding, after: false }]).length,
  toOne: Guard.withoutLauncherSeeds([{ ...seedFinding, after: 1 }]).length,
  toText: Guard.withoutLauncherSeeds([{ ...seedFinding, after: "true" }]).length,
  otherName: Guard.withoutLauncherSeeds([{ ...seedFinding, key: HTTPS_ONLY, id: `pref-changed:${HTTPS_ONLY}` }]).length,
  inherited: Guard.withoutLauncherSeeds([{ ...seedFinding, key: "constructor", id: "pref-changed:constructor" }]).length,
  otherKind: Guard.withoutLauncherSeeds([{ ...seedFinding, kind: "userjs-changed" }]).length,
};
// The other filter alone: only a setting change, from a value to none, where the default branch holds exactly that value.
const goneFinding = { id: `pref-changed:${TREAT}`, kind: "pref-changed", key: TREAT, before: true, after: null };
const held = { [TREAT]: true };
out.launcherSeed.inEffect = {
  same: Guard.withoutDefaultInEffect([goneFinding], held).length,
  defaultOff: Guard.withoutDefaultInEffect([goneFinding], { [TREAT]: false }).length,
  defaultOne: Guard.withoutDefaultInEffect([goneFinding], { [TREAT]: 1 }).length,
  noDefault: Guard.withoutDefaultInEffect([goneFinding], {}).length,
  noDefaults: Guard.withoutDefaultInEffect([goneFinding]).length,
  toFalse: Guard.withoutDefaultInEffect([{ ...goneFinding, after: false }], held).length,
  fromNone: Guard.withoutDefaultInEffect([{ ...goneFinding, before: null, after: true }], held).length,
  otherName: Guard.withoutDefaultInEffect([{ ...goneFinding, key: HTTPS_ONLY, id: `pref-changed:${HTTPS_ONLY}` }], held).length,
  inherited: Guard.withoutDefaultInEffect([{ ...goneFinding, key: "constructor", id: "pref-changed:constructor" }], held).length,
  otherKind: Guard.withoutDefaultInEffect([{ ...goneFinding, kind: "userjs-changed" }], held).length,
};
// What the record's field may hold: plain values by name, nothing else (a record is read from the profile).
out.ownedValues = [
  Guard.ownedValues({ [OVERRIDES]: CURRENT, a: 1, b: true, c: null, d: {}, e: [] }),
  Guard.ownedValues([CURRENT]),
  Guard.ownedValues("x"),
  Guard.ownedValues(null),
];
console.log(JSON.stringify(out));
