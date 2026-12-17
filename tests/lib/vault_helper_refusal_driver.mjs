// Runs the Shell's way to the Vault helper (browser/shell/modules/NulavioVault.sys.mjs `helper`, through the real
// NulavioTools.sys.mjs `callTool`) against a stand-in for the helper's process, and prints, as JSON, what each case
// answered: the helper's answer, or the error code the Shell's pages and the chooser get. The helper refuses a folder at
// P.plaintext-migrating with a file system mounted at a folder inside it as "storage-failed", with the entry and what it
// is beside it (#991); the Shell says it as "staging-mounted-inside", whose words name that folder (#1493), and so does
// its hold before an engine starts (holdForStart, `hold-for-engine`, #1532). Any other "storage-failed" stays as it is.
// The helper's `forget` (before Settings deletes a protected profile) refuses a file system mounted at or in P.vault with
// a code of its own, "vault-folder-mounted", which the Shell passes on as it is, and any other "busy" stays "busy" (#991).
// Used by tests/unit/test_shell.py; the real helper's answer is tested in tests/unit/test_vault_storage.py.
//
//     node tests/lib/vault_helper_refusal_driver.mjs <NulavioTools module> <NulavioVault module> <what>
//
// <what>: the launcher's storage.MOUNTED_INSIDE, as the helper writes it, so that the two cannot drift apart.

import { readFileSync } from "node:fs";

const [toolsPath, vaultPath, mountedInside] = process.argv.slice(2);
let stdout = "";
const asked = [];

// The helper's process: its standard output is `stdout`, read once.
const helperProcess = {
  stdin: { write: async text => asked.push(JSON.parse(text).op), close: async () => {} },
  stdout: {
    readString: async () => {
      const text = stdout;
      stdout = "";
      return text;
    },
  },
  stderr: { readString: async () => "" },
  wait: async () => ({ exitCode: 0 }),
  kill() {},
};

const stand = {
  Subprocess: { call: async () => helperProcess },
  setTimeout,
  clearTimeout,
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
};
globalThis.Services = {
  prefs: { getBoolPref: (_name, fallback) => fallback },
  dirsvc: { get: () => ({ path: "/opt/nulavio" }) },
};
globalThis.Ci = { nsIFile: {}, nsITimer: { TYPE_ONE_SHOT: 0 } };
globalThis.Cc = { "@mozilla.org/timer;1": { createInstance: () => ({ initWithCallback() {}, cancel() {} }) } };
globalThis.IOUtils = { exists: async () => true };
globalThis.PathUtils = { join: (...parts) => parts.join("/") };

const load = async path => import(`data:text/javascript;base64,${readFileSync(path).toString("base64")}`);
let helper;
let holdForStart;
try {
  // Both modules have lazy imports only: loaded as they are, NulavioVault's `callTool` the real one loaded here.
  stand.callTool = (await load(toolsPath)).callTool;
  ({ helper, holdForStart } = await load(vaultPath));
} catch (e) {
  // A stack here would print the whole module as its address.
  process.stderr.write(`a module did not load: ${e?.name}: ${e?.message}\n`);
  process.exit(1);
}

const entry = "/profiles/work.plaintext-migrating";
// name -> [the call, the helper's answer]
const status = () => helper({ op: "status", path: "/profiles/work" });
const unlock = () => helper({ op: "unlock", path: "/profiles/work", method: "password", secret: "a password" });
const hold = () => holdForStart("/profiles/work");
const forget = () => helper({ op: "forget", path: "/profiles/work" });
const CASES = {
  mounted_inside: [status, { error: "storage-failed", entry, what: mountedInside }],
  mounted_inside_unlock: [unlock, { error: "storage-failed", entry, what: mountedInside }],
  mounted_inside_no_entry: [status, { error: "storage-failed", what: mountedInside }],
  storage_failed: [status, { error: "storage-failed" }],
  other_what: [status, { error: "storage-failed", entry, what: "a folder whose mounts cannot be checked (OSError)" }],
  what_not_text: [status, { error: "storage-failed", entry, what: { what: mountedInside } }],
  what_of_another_code: [status, { error: "staging-refused", entry, what: mountedInside }],
  staging_refused: [status, { error: "staging-refused" }],
  answered: [status, { encrypted: true, locked: true, methods: [] }],
  hold_storage_failed: [hold, { error: "storage-failed" }],
  // #1532: the hold, refused for a file system mounted inside the staged folder, with the entry and what it is.
  hold_mounted_inside: [hold, { error: "storage-failed", entry, what: mountedInside }],
  hold_other_what: [hold, { error: "storage-failed", entry, what: "a folder whose mounts cannot be checked (OSError)" }],
  hold_busy: [hold, { error: "busy" }],
  hold_locked: [hold, { error: "locked" }],
  hold_held: [hold, { held: true }],
  // #991: forget's refusal of a mount at or in P.vault, its other "busy", and its answer.
  forget_vault_folder_mounted: [forget, { error: "vault-folder-mounted" }],
  forget_busy: [forget, { error: "busy" }],
  forget_done: [forget, { forgotten: true }],
  // #1570: an unlock whose clean-up after a failed check left the volume open: a code of its own, passed on as it is.
  left_open_unlock: [unlock, { error: "rollback-left-open" }],
};

const out = {};
for (const [name, [call, answer]] of Object.entries(CASES)) {
  stdout = JSON.stringify(answer);
  asked.length = 0;
  try {
    out[name] = { answer: await call(), asked: [...asked] };
  } catch (e) {
    out[name] = { error: e?.code ?? String(e), name: e?.name, asked: [...asked] };
  }
}
process.stdout.write(JSON.stringify(out));
