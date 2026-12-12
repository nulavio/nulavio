// Runs NulavioVault.change (browser/shell/modules/NulavioVault.sys.mjs: what the unlock methods page calls to add or
// remove a method) against a stand-in for the Vault helper, and prints, as JSON, what each case answered: the result
// the page gets, or the error code it throws. The helper's answer to removing the computer login carries
// `keyring_left` when the system keyring kept the method's key (#968); only a known code may reach the page, as only
// known words of `warning` do. Used by tests/unit/test_shell.py; the real helper is tested in
// tests/unit/test_vault_storage.py.
//
//     node tests/lib/vault_change_driver.mjs <NulavioVault module>

import { readFileSync } from "node:fs";

const PROFILE = { id: 2, path: "/profiles/other" };
let answer = {};
const asked = [];

const stand = {
  SelectableProfileService: {
    currentProfile: { id: 1, path: "/profiles/current" },
    async init() {},
    getProfile: async id => (id === PROFILE.id ? PROFILE : null),
  },
  callTool: async (_args, request) => {
    asked.push(request.op);
    return answer;
  },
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
globalThis.Services = { prefs: { getBoolPref: (_name, fallback) => fallback } };

let NulavioVault;
try {
  // The module has lazy imports only: loaded as it is, with the stand-ins above.
  ({ NulavioVault } = await import(`data:text/javascript;base64,${readFileSync(process.argv[2]).toString("base64")}`));
} catch (e) {
  // A stack here would print the whole module as its address.
  process.stderr.write(`NulavioVault did not load: ${e?.name}: ${e?.message}\n`);
  process.exit(1);
}

// name -> [operation, the helper's answer]
const CASES = {
  removed: ["remove-method", { done: true }],
  clear_failed: ["remove-method", { done: true, keyring_left: "keyring-clear-failed" }],
  unavailable: ["remove-method", { done: true, keyring_left: "keyring-unavailable" }],
  left_and_unrecorded: ["remove-method", { done: true, warning: "not-recorded", keyring_left: "keyring-clear-failed" }],
  unknown_code: ["remove-method", { done: true, keyring_left: "<b>something else</b>" }],
  not_a_string: ["remove-method", { done: true, keyring_left: { code: "keyring-clear-failed" } }],
  empty: ["remove-method", { done: true, keyring_left: "" }],
  added: ["add-keyring", { done: true }],
};

const out = {};
for (const [name, [op, given]] of Object.entries(CASES)) {
  answer = given;
  asked.length = 0;
  try {
    const result = await NulavioVault.change(PROFILE.id, op, { current: "a password", envelope: "e1" });
    out[name] = { result, asked: [...asked] };
  } catch (e) {
    out[name] = { error: e?.code ?? String(e), asked: [...asked] };
  }
}
process.stdout.write(JSON.stringify(out));
