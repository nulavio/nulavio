// Runs the Shell's permission request watcher (browser/shell/modules/NulavioAI.sys.mjs, watch() and its poll) against
// an in-memory <state>/ai/requests folder, and prints, as JSON, what each case did: the request pages it opened and
// the files left in the folder (#850, #863, #838).
//
// The cases: a request a bridge killed before its clean-up left behind, whose time has passed; one that cannot be
// read; one whose time has not passed; one the bridge removes between the watcher's listing and its claim; one it
// removes after the watcher read it and before its claim; and one the bridge has written but not published yet.
// Used by tests/unit/test_shell.py; the real engine runs the watcher in tests/integration/test_ai_ui.py.
//
//     node tests/lib/ai_request_poll_driver.mjs <NulavioAI.sys.mjs>

const DIR = "/state/ai/requests";
const files = new Map(); // path -> text
const opened = [];
let tick = null;
let beforeClaim = null; // runs as the watcher claims a request: the bridge removing it meanwhile
let afterRead = null; // runs once the watcher has read a request: the bridge removing it meanwhile
let claims = 0; // markers the watcher wrote (`<id>.seen`), kept or not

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
    const body = JSON.parse(files.get(path));
    afterRead?.(path);
    return body;
  },
  stat: async path => {
    if (!files.has(path)) {
      throw absent(path);
    }
    return { lastModified: Date.now() };
  },
  writeUTF8: async (path, text, { mode } = {}) => {
    if (path.endsWith(".seen")) {
      claims++;
      beforeClaim?.();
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
  // Left by a killed bridge: its time has passed, nobody took it. Also its stray answer file, the
  // acknowledgement of an answer it took just before it was killed (#1328), and an unpublished copy (#838).
  const id = "aaaaaaaaaaaaaaaa";
  files.set(`${DIR}/${id}.json`, request(id, iso(-5000)));
  files.set(`${DIR}/${id}.tmp`, request(id, iso(-5000)));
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
  // The bridge removes the request (the call was cancelled) after the watcher read it, before its claim: no
  // marker is written for it, not even one removed right after, and no page opens (#838).
  const id = "ffffffffffffffff";
  files.set(`${DIR}/${id}.json`, request(id, iso(120000)));
  afterRead = path => {
    files.delete(path);
    afterRead = null;
  };
  claims = 0;
  await poll();
  out.removed_after_read = { opened: pages(), left: left(), claims };
  files.clear();
}

{
  // A request the bridge has written but not published yet (`<id>.tmp`, renamed to `<id>.json` after its last
  // check): no page, no marker, and its file stays for the bridge (#838).
  const id = "1111111111111111";
  files.set(`${DIR}/${id}.tmp`, request(id, iso(120000)));
  claims = 0;
  await poll();
  out.unpublished = { opened: pages(), left: left(), claims };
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
