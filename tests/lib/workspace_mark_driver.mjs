/* The Shell's readers of "an agent drives this window" (#827), run under Node against stand-ins for the engine.

   Usage: node workspace_mark_driver.mjs <browser/shell/modules> '<case JSON>'
   The case: { env: NULAVIO_AI_WORKSPACE's value, prefs: { name: user value }, alive: whether /proc/<pid> exists }.
   Prints, as JSON, what each reader makes of it: NulavioAI.workspaceAgent() and workspaceTarget(), the first run
   (NulavioPrivacy.firstRun), the layout's one-time card (NulavioLayout.state and adoptInitialLayout), the address
   bar's quick actions (NulavioWindow), and which of the agent's four temporary prefs are left after the Shell's
   start-up clean-up (NulavioAI.clearStaleMarks). One case per process: the modules keep state of their own. */

import { pathToFileURL } from "node:url";
import { join } from "node:path";

const [modules, given] = process.argv.slice(2);
const { env = "", prefs: userValues = {}, alive = false } = JSON.parse(given);

// Anything the readers do not look at: every property, call and construction gives itself back, it iterates as
// empty, and it is never taken for a promise.
const any = new Proxy(function () {}, {
  get: (_target, key) => (key === Symbol.iterator ? function* () {} : key === "then" ? undefined : any),
  apply: () => any,
  construct: () => any,
});

const defaults = new Map(Object.entries({
  "sidebar.revamp": true,
  "sidebar.verticalTabs": false,
  "sidebar.visibility": "hide-on-close",
}));
const user = new Map(Object.entries(userValues));
const read = (name, fallback) => {
  if (user.has(name)) {
    return user.get(name);
  }
  if (defaults.has(name)) {
    return defaults.get(name);
  }
  if (fallback === undefined) {
    throw new Error(`NS_ERROR_UNEXPECTED: ${name}`); // as the engine does for a pref with no value and no fallback
  }
  return fallback;
};
const write = (name, value) => void user.set(name, value);
const prefs = {
  getBoolPref: read, getIntPref: read, getStringPref: read, getCharPref: read,
  setBoolPref: write, setIntPref: write, setStringPref: write, setCharPref: write,
  prefHasUserValue: name => user.has(name),
  clearUserPref: name => void user.delete(name),
  prefIsLocked: () => false,
  addObserver() {}, removeObserver() {},
};

const win = {
  closed: false,
  toolbar: { visible: true },
  document: { documentElement: { getAttribute: name => (name === "windowtype" ? "navigator:browser" : null), hasAttribute: () => false } },
  gBrowser: { tabContainer: { verticalMode: false } },
  SidebarController: {
    uninitializing: false,
    promiseInitialized: Promise.resolve(),
    waitUntilStable: async () => {},
    getUIState: () => ({ launcherVisible: true, launcherExpanded: false }),
  },
  addEventListener() {}, removeEventListener() {},
};

const services = {
  prefs,
  env: { get: name => (name === "NULAVIO_AI_WORKSPACE" ? env : "") },
  dirsvc: { get() { throw new Error("no profile folder here"); } }, // NulavioLayout then goes by browser.migration.version
  wm: { getEnumerator: () => [], getMostRecentBrowserWindow: () => win },
};
globalThis.Services = new Proxy(services, { get: (target, key) => (key in target ? target[key] : any) });
globalThis.Cc = new Proxy({}, { get: () => any });
globalThis.Ci = new Proxy({}, { get: () => any });
globalThis.IOUtils = { exists: async path => alive && /^\/proc\/\d+$/.test(path) };
globalThis.PathUtils = { join: (...parts) => parts.join("/") };
globalThis.WebExtensionPolicy = { getByID: () => null };

const actions = new Map();
const real = {};
const fakes = {
  ActionsProviderQuickActions: { addAction: (name, action) => void actions.set(name, action), removeAction() {} },
  CustomizableUI: { registerArea() {}, createWidget() {}, addListener() {}, removeListener() {}, windows: [] },
  ExtensionSettingsStore: { initialize: async () => {}, getSetting: () => ({ value: true }), addSetting: async () => {} },
  NulavioProfiles: { subscribe: () => () => {} },
  PrivateBrowsingUtils: { isWindowPrivate: () => false, isBrowserPrivate: () => false },
};
globalThis.ChromeUtils = {
  defineESModuleGetters(lazy, names) {
    for (const name of Object.keys(names)) {
      Object.defineProperty(lazy, name, { get: () => real[name] ?? fakes[name] ?? any, configurable: true });
    }
  },
  defineLazyGetter(lazy, name, make) {
    Object.defineProperty(lazy, name, { get: make, configurable: true });
  },
  importESModule: () => any,
  generateQI: () => () => {},
};

const load = async name => (await import(pathToFileURL(join(modules, `${name}.sys.mjs`)).href))[name];
for (const name of ["NulavioAI", "NulavioPrivacy", "NulavioLayout", "NulavioWindow"]) {
  real[name] = await load(name);
}
const { NulavioAI: ai, NulavioPrivacy: privacy, NulavioLayout: layout, NulavioWindow: window } = real;

const out = {};
out.agent = await ai.workspaceAgent();
out.target = ai.workspaceTarget();
// A genuinely new profile: the first run would be offered (nulavio.startpage.shellFirstTab, nothing answered yet).
user.set("nulavio.startpage.shellFirstTab", true);
out.firstRun = privacy.firstRun().active;
// The layout's one-time card, as the new tab asks for it: pending in this profile.
user.set("nulavio.layout.choicePending", true);
out.choiceCard = (await layout.state(win)).choicePending;
window.start();
out.quickActions = Object.fromEntries([...actions].map(([name, action]) => [name, Boolean(action.isUnsupported?.())]));
// The adoption of a new profile's layout, last: it leaves a wait for the window's tab strips behind it.
user.delete("nulavio.layout.choicePending");
user.delete("nulavio.startpage.shellFirstTab");
out.adoption = layout.adoptInitialLayout();
out.adoptionCard = user.get("nulavio.layout.choicePending") ?? null;
const temporary = ["remote.prefs.recommended", "nulavio.ai.workspace", "nulavio.ai.target", "nulavio.ai.target.label"];
out.cleared = typeof ai.clearStaleMarks === "function" ? await ai.clearStaleMarks() : "missing";
out.left = temporary.filter(name => user.has(name));
console.log(JSON.stringify(out));
process.exit(0); // the adoption's wait for the tab strips is never answered here
