// Runs the Shell's permission request watcher (browser/shell/modules/NulavioAI.sys.mjs, watch() and its poll) against
// an in-memory <state>/ai/requests folder, and prints, as JSON, what each case did: the request pages it opened and
// the files left in the folder (#850, #863).
//
// The cases: a request a bridge killed before its clean-up left behind, whose time has passed; one that cannot be
// read; one whose time has not passed; and one the bridge removes between the watcher's listing and its claim.
// Used by tests/unit/test_shell.py; the real engine runs the watcher in tests/integration/test_ai_ui.py.
//
//     node tests/lib/ai_request_poll_driver.mjs <NulavioAI.sys.mjs>

const DIR = "/state/ai/requests";
const files = new Map(); // path -> text
const opened = [];
let tick = null;
let beforeClaim = null; // runs as the watcher claims a request: the bridge removing it meanwhile

const settle = async () => {
  for (let i = 0; i < 20; i++) {
    await new Promise(resolve => setImmediate(resolve));
  }
};

const fakes = {
  PrivateBrowsingUtils: { isWindowPrivate: () => false },
  ExtensionParent: { apiManager: { global: {} } },
  callTool: async () => ({}),
  callToolStream: () => ({ result: new Promise(() => {}), cancel() {}, holdIdle() {} }),
  setTimeout: () => 0,
  stateDir: () => "/state",
};
globalThis.ChromeUtils = { defineESModuleGetters(lazy) { Object.assign(lazy, fakes); } };
globalThis.Services = {
  env: { get: () => "" },
  prefs: { getStringPref: (_name, value) => value, getIntPref: (_name, value) => value },
  obs: { notifyObservers() {} },
  wm: { getMostRecentBrowserWindow: () => win },
};
const win = { closed: false, openTrustedLinkIn: url => opened.push(url), focus() {} };
globalThis.WebExtensionPolicy = { getByID: () => ({ getURL: page => `moz-extension://shell/${page}` }) };
globalThis.Ci = { nsITimer: { TYPE_REPEATING_SLACK: 1 } };
globalThis.Cc = { "@mozilla.org/timer;1": { createInstance: () => ({ initWithCallback: fn => (tick = fn), cancel() {} }) } };
globalThis.PathUtils = { join: (...parts) => parts.join("/"), filename: path => path.split("/").at(-1) };
const absent = path => Object.assign(new Error(`absent: ${path}`), { name: "NotFoundError" });
globalThis.IOUtils = {
  exists: async path => path === DIR || files.has(path),
  getChildren: async path => [...files.keys()].filter(file => file.startsWith(`${path}/`)),
  readJSON: async path => {
    if (!files.has(path)) {
      throw absent(path);
    }
    return JSON.parse(files.get(path));
  },
  stat: async path => {
    if (!files.has(path)) {
      throw absent(path);
    }
    return { lastModified: Date.now() };
  },
  writeUTF8: async (path, text, { mode } = {}) => {
    if (path.endsWith(".seen") && beforeClaim) {
      beforeClaim();
    }
    if (mode === "create" && files.has(path)) {
      throw new Error(`exists: ${path}`);
    }
    files.set(path, text);
  },
  remove: async (path, { ignoreAbsent } = {}) => {
    if (!files.has(path) && !ignoreAbsent) {
      throw absent(path);
    }
    files.delete(path);
  },
};

const { NulavioAI: ai } = await import(process.argv[2]); // a file: URL
ai.watch();

const iso = ms => new Date(Date.now() + ms).toISOString();
function request(id, expires) {
  return JSON.stringify({ id, agent_id: "ag-000000000000", agent: "Codex", client: "codex", autonomy: "restricted",
    capability: "interact", risk: "warning", target: null, place: { kind: "workspace" }, created: iso(-130000), expires });
}
const left = () => [...files.keys()].map(path => path.slice(DIR.length + 1)).sort();
async function poll() {
  tick();
  await settle();
}
const pages = () => opened.splice(0).map(url => url.split("?id=")[1]);

const out = {};

{
  // Left by a killed bridge: its time has passed, nobody took it. Also its stray answer file, and the
  // acknowledgement of an answer it took just before it was killed (#1328).
  const id = "aaaaaaaaaaaaaaaa";
  files.set(`${DIR}/${id}.json`, request(id, iso(-5000)));
  files.set(`${DIR}/${id}.answer`, "once");
  files.set(`${DIR}/${id}.taken`, "session");
  await poll();
  out.expired = { opened: pages(), left: left() };
  files.clear();
}

{
  // A request file that cannot be read, and one that says no time.
  files.set(`${DIR}/bbbbbbbbbbbbbbbb.json`, "{not json");
  files.set(`${DIR}/cccccccccccccccc.json`, JSON.stringify({ id: "cccccccccccccccc", agent: "Codex" }));
  await poll();
  out.unreadable = { opened: pages(), left: left() };
  files.clear();
}

{
  // A request waiting for an answer: opened once, and its files stay for the bridge.
  const id = "dddddddddddddddd";
  files.set(`${DIR}/${id}.json`, request(id, iso(120000)));
  await poll();
  await poll();
  out.live = { opened: pages(), left: left() };
  files.clear();
}

{
  // The bridge removes the request (the agent's client went away) between the watcher's listing and its claim.
  const id = "eeeeeeeeeeeeeeee";
  files.set(`${DIR}/${id}.json`, request(id, iso(120000)));
  beforeClaim = () => {
    files.delete(`${DIR}/${id}.json`);
    beforeClaim = null;
  };
  await poll();
  out.removed_at_claim = { opened: pages(), left: left() };
  files.clear();
}

{
  // A file whose name is not a request's is left alone.
  files.set(`${DIR}/notes.json`, "{}");
  await poll();
  out.foreign = { opened: pages(), left: left() };
  files.clear();
}

console.log(JSON.stringify(out));
