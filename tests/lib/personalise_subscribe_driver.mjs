// Runs NulavioPersonalise.subscribe (browser/shell/modules/NulavioPersonalise.sys.mjs) against stand-ins for the
// engine's prefs, observer service, timers and the options file, then the Shell's onChanged bridge
// (browser/shell/experiments/personalise/parent.js) over that same module, with ExtensionAPIPersistent as Firefox 161
// has it (primeListener and registerEventListener through PERSISTENT_EVENTS). #1378: the bridge's event is persistent,
// so the engine subscribes again each time the Shell's event page is suspended; a subscribe that called its listener by
// itself would wake the page after every suspension. Prints, as JSON, what each step called. Used by
// tests/unit/test_shell.py (PersonaliseSubscribeTest); the real engine is exercised by tests/integration/test_profiles.py
// (SuspendedShellInkTest).
//
//     node tests/lib/personalise_subscribe_driver.mjs <NulavioPersonalise module> <personalise parent.js> <options.json>

import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import vm from "node:vm";

const [modulePath, parentPath, optionsPath] = process.argv.slice(2);
const OPTIONS_TEXT = readFileSync(optionsPath, "utf8");

// -- stand-ins for what the engine gives the module ------------------------------------------------------

const PREF = { PREF_INVALID: 0, PREF_STRING: 32, PREF_INT: 64, PREF_BOOL: 128 };
const log = []; // what touched the prefs, in order: ["observe", pref] or ["read", pref]
const prefObservers = []; // [pref, observer]
const lookObservers = new Set(); // look-and-feel-changed
let timers = new Map(); // id -> callback
let nextTimer = 1;
const fetches = []; // the options file's reads, answered by answerFetch()
const reading = name => {
  log.push(["read", name]);
};

globalThis.Components = { isSuccessCode: status => status === 0 };
globalThis.ChromeUtils = {
  defineESModuleGetters(target) {
    target.NetUtil = {
      asyncFetch: (_options, callback) => fetches.push(callback),
      readInputStreamToString: stream => stream.text,
    };
    target.setTimeout = (callback, _ms) => {
      const id = nextTimer++;
      timers.set(id, callback);
      return id;
    };
    target.clearTimeout = id => timers.delete(id);
  },
};
globalThis.Services = {
  prefs: {
    ...PREF,
    prefHasUserValue: name => (reading(name), false),
    prefIsLocked: () => false,
    getPrefType: name => (reading(name), PREF.PREF_INVALID),
    getIntPref: (name, fallback) => (reading(name), fallback),
    getBoolPref: (name, fallback) => (reading(name), fallback),
    getStringPref: (name, fallback) => (reading(name), fallback),
    addObserver(pref, observer) {
      log.push(["observe", pref]);
      prefObservers.push([pref, observer]);
    },
    removeObserver(pref, observer) {
      const at = prefObservers.findIndex(([p, o]) => p === pref && o === observer);
      if (at >= 0) {
        prefObservers.splice(at, 1);
      }
    },
  },
  obs: {
    addObserver: (observer, topic) => topic === "look-and-feel-changed" && lookObservers.add(observer),
    removeObserver: (observer, topic) => topic === "look-and-feel-changed" && lookObservers.delete(observer),
  },
  wm: { getEnumerator: () => [] },
  appShell: { hiddenDOMWindow: { matchMedia: () => ({ matches: false }) } },
};

/** The engine answers the options file's oldest read in flight: with its text, or with a failure. */
function answerFetch(ok = true) {
  const callback = fetches.shift();
  callback(ok ? { text: OPTIONS_TEXT, available: () => OPTIONS_TEXT.length } : null, ok ? 0 : 0x80004005);
}
const settle = () => new Promise(resolve => setTimeout(resolve, 0));
const prefChanged = pref => prefObservers.filter(([p]) => p === pref).forEach(([, observer]) => observer(null, "nsPref:changed", pref));
const lookChanged = () => [...lookObservers].forEach(observer => observer(null, "look-and-feel-changed", ""));
const runTimers = () => {
  const due = [...timers.values()];
  timers = new Map();
  due.forEach(callback => callback());
};

const { NulavioPersonalise } = await import(pathToFileURL(modulePath).href);
const out = {};

// A read of the options file that fails is tried again by the next caller.
const failed = NulavioPersonalise.state().then(
  () => null,
  e => e.code ?? String(e)
);
answerFetch(false);
out.failedRead = { code: await failed, fetches: fetches.length };

// Subscribing on a cold start, then reading the state, as a Shell page does (lib/appearance.js).
let calls = 0;
const unsubscribe = NulavioPersonalise.subscribe(() => {
  calls += 1;
});
const reads = NulavioPersonalise.state();
out.cold = { fetchesInFlight: fetches.length };
while (fetches.length) {
  answerFetch();
}
await reads;
await settle();
const firstObserve = log.findIndex(([what]) => what === "observe");
const firstRead = log.findIndex(([what]) => what === "read");
out.cold.callsAfterSubscribe = calls;
out.cold.observedBeforeRead = firstObserve !== -1 && firstRead !== -1 && firstObserve < firstRead;
out.cold.observed = prefObservers.map(([pref]) => pref).sort();
// A second subscriber once the list is read: nothing by itself either.
let second = 0;
const unsubscribeSecond = NulavioPersonalise.subscribe(() => {
  second += 1;
});
await settle();
out.warm = { callsAfterSubscribe: second, fetchesInFlight: fetches.length };
unsubscribeSecond();

// A change of an option's pref: one call. The system's appearance: one now and one at each later look (300, 1500 ms).
prefChanged("nulavio.appearance.accent");
out.prefChange = calls;
lookChanged();
out.lookChange = { now: calls - out.prefChange, pending: timers.size };
runTimers();
out.lookChange.after = calls - out.prefChange;

// Unsubscribing leaves nothing behind: no observer, no pending look.
lookChanged();
unsubscribe();
out.afterUnsubscribe = { prefObservers: prefObservers.length, lookObservers: lookObservers.size, timers: timers.size };
const before = calls;
prefChanged("nulavio.appearance.accent");
lookChanged();
out.afterUnsubscribe.calls = calls - before;

// -- the Shell's bridge over this module ----------------------------------------------------------------

class ExtensionAPIPersistent {
  constructor(extension) {
    this.extension = extension;
  }
  getEventRegistrar(event) {
    if (this.PERSISTENT_EVENTS && Object.hasOwn(this.PERSISTENT_EVENTS, event)) {
      return this.PERSISTENT_EVENTS[event].bind(this);
    }
  }
  registerEventListener(options, params) {
    return this.getEventRegistrar(options.event)?.(options, params).unregister;
  }
  primeListener(event, fire, params, isInStartup) {
    return this.getEventRegistrar(event)?.({ fire, isInStartup }, params);
  }
}
const sandbox = {
  console: { error() {} },
  ExtensionAPI: class {}, // what a plain API extends: it has neither registrar
  ExtensionUtils: { ExtensionError: class extends Error {} },
  ExtensionCommon: {
    ExtensionAPIPersistent,
    EventManager: class {
      api() {
        return {};
      }
    },
  },
  ChromeUtils: { importESModule: () => ({ NulavioPersonalise }) },
};
vm.createContext(sandbox);
vm.runInContext(readFileSync(parentPath, "utf8"), sandbox);
const api = new sandbox.nulavioPersonalise({ id: "shell@nulavio.net" });
const fireOf = () => {
  const fire = { calls: 0 };
  fire.async = () => {
    fire.calls += 1;
    return Promise.resolve();
  };
  return fire;
};
// The page was suspended: the engine primes its listener, which subscribes again. Each suspension does it once more.
const primedRuns = [];
for (let suspension = 0; suspension < 2; suspension++) {
  const primed = fireOf();
  const handler = api.primeListener?.("onChanged", primed, [], false);
  await settle();
  runTimers();
  primedRuns.push({ handler: Boolean(handler?.unregister && handler?.convert), wakes: primed.calls });
  handler?.unregister();
}
out.primed = { runs: primedRuns, prefObservers: prefObservers.length, lookObservers: lookObservers.size };
// A light/dark change while it is suspended does wake it.
const primed = fireOf();
const handler = api.primeListener?.("onChanged", primed, [], false);
await settle();
lookChanged();
out.primed.lookWakes = primed.calls;
handler?.unregister();
runTimers();
console.log(JSON.stringify(out));
