// Runs the unlock page of a locked profile (browser/shell/vault/unlock.js) against a stand-in for its document and the
// Vault API, presses "Use phone" while a start is still pending, and prints, as JSON, what each case did: how many
// phone unlocks were started, the button's aria-disabled and the keyboard focus while the start was pending, the QR
// the page shows, the poll timers it set and the sessions they asked about (#844).
//
// Each start begins a helper whose request replaces the profile's earlier one (#669), so a page that started two
// showed whichever answer came last: when that was the first start's, its QR was already replaced. The answers come
// here in the order the case says.
//
// #1389: an unlock (a typed password, the phone) whose window is refused afterwards. The Vault answers that refusal
// (`refused`) instead of failing; each case says what the page then shows: its state, status line and level, headline,
// the forms for a secret, the recovery guide, the alternatives' buttons and a field marked as refused. When the profile
// cannot be read again after that, the page offers to read it again (its one alternative): the `again` cases press it.
//
// #1169: a page bound to a profile's directory (the engine's menus hold it, with no link) passes that directory to
// switchTo() with its "Open", which refuses a profile that got the id since as "not-found"; the page then shows the
// profile as gone. `held` plays the routing module's held record; `switchTo`, what "Open" is answered. A page opened
// with a bare `p` binds itself to the directory its first `status` read (a `path` on the stand-in's reads; a read
// asked with a directory refuses one at another directory, as the Vault does).
//
// Used by tests/unit/test_shell.py; the real engine runs the page in tests/integration/test_vault_ui.py.
//
//     node tests/lib/vault_unlock_page_driver.mjs <unlock.js>

import { pathToFileURL } from "node:url";

const flush = async () => {
  for (let i = 0; i < 10; i++) {
    await new Promise(resolve => setTimeout(resolve, 0));
  }
};

class Node {}
globalThis.Node = Node;
globalThis.CSS = { escape: value => String(value) };

class Element extends Node {
  constructor(doc, tag, id = null) {
    super();
    this.doc = doc;
    this.tag = tag;
    this.id = id;
    this.parent = null;
    this.children = [];
    this.text = "";
    this.dataset = {};
    this.attributes = new Map();
    this.listeners = [];
    this.style = { setProperty() {} };
    this.className = "";
    this.type = "";
    this.value = "";
    this._hidden = false;
    this._disabled = false;
  }
  get hidden() {
    return this._hidden;
  }
  set hidden(value) {
    this._hidden = Boolean(value);
    this.fixup();
  }
  get disabled() {
    return this._disabled;
  }
  set disabled(value) {
    this._disabled = Boolean(value);
    this.fixup();
  }
  // The HTML focus fixup rule: a focused control that becomes disabled or hidden loses the focus to the body.
  fixup() {
    if ((this._hidden || this._disabled) && this.doc.activeElement === this) {
      this.doc.activeElement = this.doc.body;
    }
  }
  get textContent() {
    return this.text + this.children.map(c => c.textContent).join("");
  }
  set textContent(value) {
    this.text = String(value);
    this.children = [];
  }
  get isConnected() {
    return true;
  }
  append(...children) {
    for (const child of children) {
      if (child instanceof Element) {
        child.parent = this;
        this.children.push(child);
      } else {
        this.text += String(child);
      }
    }
  }
  replaceChildren(...children) {
    this.text = "";
    this.children = [];
    this.append(...children);
  }
  descendants() {
    return this.children.flatMap(c => [c, ...c.descendants()]);
  }
  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }
  getAttribute(name) {
    return this.attributes.has(name) ? this.attributes.get(name) : null;
  }
  hasAttribute(name) {
    return this.attributes.has(name);
  }
  removeAttribute(name) {
    this.attributes.delete(name);
  }
  toggleAttribute(name, force) {
    if (force ?? !this.attributes.has(name)) {
      this.attributes.set(name, "");
    } else {
      this.attributes.delete(name);
    }
  }
  addEventListener(type, listener) {
    this.listeners.push([type, listener]);
  }
  closest() {
    return null;
  }
  matches() {
    return false;
  }
  focus() {
    if (!this._hidden && !this._disabled) {
      this.doc.activeElement = this;
    }
  }
  // A disabled or hidden button gets no click (Enter or Space cannot reach it either).
  click() {
    if (this._disabled || this._hidden) {
      return;
    }
    for (const [type, listener] of this.listeners) {
      if (type === "click") {
        listener({ target: this, button: 0, preventDefault() {} });
      }
    }
  }
}

// The elements of vault/unlock.html that unlock.js reads, hidden as the HTML has them.
const IDS = {
  who: "div", headline: "h1", explain: "p", url: "p", "password-form": "form", password: "input", "recovery-form": "form",
  recovery: "input", "recovery-back": "button", "phone-panel": "div", "phone-qr": "div", "phone-hint": "p",
  "phone-cancel": "button", alternatives: "div", status: "p", "recovery-guide": "div",
};
const HIDDEN = ["url", "password-form", "recovery-form", "phone-panel", "recovery-guide"];

function makeDocument() {
  const doc = { documentElement: { dataset: {}, lang: "" }, defaultView: { navigator: {} } };
  doc.body = new Element(doc, "body");
  doc.activeElement = doc.body;
  const byId = Object.fromEntries(Object.entries(IDS).map(([id, tag]) => [id, new Element(doc, tag, id)]));
  for (const id of HIDDEN) {
    byId[id]._hidden = true;
  }
  const why = new Element(doc, "details");
  const all = () => Object.values(byId).flatMap(e => [e, ...e.descendants()]);
  doc.byId = byId;
  doc.getElementById = id => byId[id] ?? all().find(e => e.id === id || e.attributes.get("id") === id) ?? null;
  doc.createElement = tag => new Element(doc, tag);
  doc.createElementNS = (_ns, tag) => new Element(doc, tag);
  doc.querySelector = selector => (selector === "details.why" ? why : null);
  doc.querySelectorAll = selector => {
    if (selector === "input, button") {
      return all().filter(e => e.tag === "input" || e.tag === "button");
    }
    return []; // [data-i18n], [data-i18n-attr]: none in this stand-in
  };
  return doc;
}

/** A promise the case settles when it wants. */
function held() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => ([resolve, reject] = [res, rej]));
  return { promise, resolve, reject };
}

let run = 0;

const LOCKED = {
  name: "Cofre", color: "sky", encrypted: true, locked: true,
  methods: [{ method: "password" }, { method: "phone" }, { method: "recovery-code" }],
};
const UNLOCKED = { ...LOCKED, locked: false };
const NO_WORDS = "no-words-here";

/** The page with these Vault answers: `statuses`, what each `status` reads in turn (the last one again after that; an
    Error is a refusal); `unlock` and `phoneOpen`, an answer or an Error; `phone`, what the phone session's status says;
    `held`, the routing module's held record for the page (null: none); `switchTo`, what "Open" with no link is answered
    (an Error is a refusal; undefined: left pending, as the page would close its tab on an answer). */
async function open({
  statuses = [LOCKED],
  unlock = null,
  phoneOpen = null,
  phone = { state: "waiting-for-phone" },
  held: heldRecord = null,
  switchTo = undefined,
} = {}) {
  const doc = makeDocument();
  const log = { starts: [], polled: [], timers: [], unlocks: [], phoneOpens: [], reads: 0, switches: 0, switched: [], statusArgs: [] };
  globalThis.document = doc;
  globalThis.location = { search: heldRecord ? "?p=3&h=h1" : "?p=3" };
  globalThis.console.error = () => {};
  globalThis.setInterval = callback => {
    log.timers.push(callback);
    return log.timers.length;
  };
  globalThis.clearInterval = id => {
    if (id) {
      log.timers[id - 1] = null;
    }
  };
  globalThis.browser = {
    // Every key has words here but NO_WORDS, a refusal code the Shell has none for (errorText: err_unexpected).
    i18n: {
      getMessage: (key, args = []) => (key === `err_${NO_WORDS.replaceAll("-", "_")}` ? "" : [key, ...[args].flat()].join(" ")),
      getUILanguage: () => "en",
    },
    runtime: { sendMessage: async () => true },
    nulavioRouting: { held: async () => (heldRecord ? structuredClone(heldRecord) : null) },
    // "Open" with no held link: counted, with what it was given, and left pending unless the case answers it.
    nulavioProfiles: {
      switchTo: (...args) => {
        log.switches += 1;
        log.switched.push(args);
        if (switchTo instanceof Error) {
          return Promise.reject(switchTo);
        }
        return switchTo === undefined ? new Promise(() => {}) : Promise.resolve(switchTo);
      },
    },
    nulavioVault: {
      capabilities: async () => ({ storage: true, sodium: true, phone: true }),
      status: async (...args) => {
        log.reads += 1;
        log.statusArgs.push(args);
        const read = statuses.length > 1 ? statuses.shift() : statuses[0];
        if (read instanceof Error) {
          throw read;
        }
        // As the Vault does: a read with a directory refuses a profile that has the id at another one (#1105, #1169).
        if (typeof args[1] === "string" && typeof read.path === "string" && read.path !== args[1]) {
          throw refusal("not-found");
        }
        return structuredClone(read);
      },
      unlock: async (...args) => {
        log.unlocks.push(args);
        if (unlock instanceof Error) {
          throw unlock;
        }
        return unlock;
      },
      phoneOpen: async (...args) => {
        log.phoneOpens.push(args);
        if (phoneOpen instanceof Error) {
          throw phoneOpen;
        }
        return phoneOpen;
      },
      phoneStart: (...args) => {
        const start = held();
        log.starts.push({ args, ...start });
        return start.promise;
      },
      phoneSession: async (session, action) => {
        log.polled.push([session, action]);
        return { session, ...phone };
      },
    },
  };
  await import(`${pathToFileURL(process.argv[2]).href}?case=${++run}`);
  await flush();
  return { doc, log };
}

const answer = n => ({ session: `s${n}`, qr: ["1"], code: `code-${n}` });

const pending = (doc, button) => ({
  aria: button.getAttribute("aria-disabled"),
  disabled: button.disabled,
  focused: doc.activeElement === button,
});

const shown = (doc, log) => {
  for (const tick of log.timers.filter(Boolean)) {
    tick();
  }
  return {
    starts: log.starts.length,
    qr: doc.byId["phone-qr"].children.map(c => c.dataset.code),
    panel: !doc.byId["phone-panel"].hidden,
    timers: log.timers.filter(Boolean).length,
  };
};

/** "Use phone" pressed twice before the first start answers; the answers come back last-started first. */
async function doubleClick() {
  const { doc, log } = await open();
  const button = doc.getElementById("use-phone");
  button.focus();
  button.click();
  await flush();
  button.click(); // again, while the first start is pending
  await flush();
  const whilePending = pending(doc, button);
  for (let i = log.starts.length - 1; i >= 0; i--) {
    log.starts[i].resolve(answer(i + 1));
    await flush();
  }
  const after = shown(doc, log);
  await flush();
  return {
    pending: whilePending,
    ...after,
    polled: log.polled.filter(([, action]) => action === "status").map(([session]) => session),
    aria: button.getAttribute("aria-disabled"),
  };
}

/** A start that fails leaves "Use phone" usable: the next press starts again. */
async function failedThenAgain() {
  const { doc, log } = await open();
  const button = doc.getElementById("use-phone");
  button.focus();
  button.click();
  await flush();
  log.starts[0].reject(new Error("storage-failed"));
  await flush();
  const failed = { aria: button.getAttribute("aria-disabled"), level: doc.byId.status.dataset.level ?? null };
  button.click();
  await flush();
  log.starts.at(-1).resolve(answer(log.starts.length));
  await flush();
  return { failed, ...shown(doc, log) };
}

const refusal = code => Object.assign(new Error(code), { code });

/** What the page shows now (#1389). */
function seen(doc, log) {
  const byId = doc.byId;
  return {
    state: doc.body.dataset.state,
    status: byId.status.textContent,
    level: byId.status.dataset.level ?? null,
    headline: byId.headline.textContent,
    explain: byId.explain.textContent,
    values: ["password", "recovery"].map(id => byId[id].value).filter(Boolean),
    focused: doc.activeElement === doc.body ? null : doc.activeElement.textContent || doc.activeElement.id,
    forms: ["password-form", "recovery-form", "phone-panel"].filter(id => !byId[id].hidden),
    guide: !byId["recovery-guide"].hidden,
    alternatives: byId.alternatives.hidden ? [] : byId.alternatives.children.map(c => c.textContent),
    invalid: ["password", "recovery"].filter(id => byId[id].getAttribute("aria-invalid") === "true"),
    unlocks: log.unlocks.length,
    phoneOpens: log.phoneOpens.length,
    reads: log.reads,
    switches: log.switches,
  };
}

/** A password typed and sent, with these answers. */
async function typed(answers, { again = false } = {}) {
  const { doc, log } = await open(answers);
  doc.byId.password.value = "secret";
  for (const [type, listener] of doc.byId["password-form"].listeners) {
    if (type === "submit") {
      listener({ preventDefault() {} });
    }
  }
  await flush();
  if (!again) {
    return seen(doc, log);
  }
  // What the page offered once the profile could not be read again, then what pressing its first alternative showed.
  const before = seen(doc, log);
  doc.byId.alternatives.children[0]?.click();
  await flush();
  return { before, after: seen(doc, log) };
}

/** "Use phone", then the phone approves: the session reads as unlocked at the next poll. */
async function phoned(answers) {
  const { doc, log } = await open({ ...answers, phone: { state: "unlocked", ...answers.phone } });
  doc.getElementById("use-phone").click();
  await flush();
  log.starts[0].resolve(answer(1));
  await flush();
  for (const tick of log.timers.filter(Boolean)) {
    tick();
  }
  await flush();
  return seen(doc, log);
}

const out = {};
out.double_click = await doubleClick();
out.failed_then_again = await failedThenAgain();
const refused = code => ({ opened: null, refused: code });
out.after_unlock = {
  opened: await typed({ statuses: [LOCKED, UNLOCKED], unlock: { opened: "launched" } }),
  staging_refused: await typed({ statuses: [LOCKED, UNLOCKED], unlock: refused("staging-refused") }),
  staging_unproven: await typed({ statuses: [LOCKED, UNLOCKED], unlock: refused("staging-unproven") }),
  profile_folder_refused: await typed({ statuses: [LOCKED, UNLOCKED], unlock: refused("profile-folder-refused") }),
  staging_mounted_inside: await typed({ statuses: [LOCKED, UNLOCKED], unlock: refused("staging-mounted-inside") }),
  migrating: await typed({ statuses: [LOCKED, UNLOCKED], unlock: refused("migrating") }),
  agent_window: await typed({ statuses: [LOCKED, UNLOCKED], unlock: refused("agent-window") }),
  // A refusal with no words of its own (the Vault answers an uncoded error as "unexpected"; a code the Shell has no
  // message for): the generic message says that nothing was changed, which the unlock just did.
  unexpected: await typed({ statuses: [LOCKED, UNLOCKED], unlock: refused("unexpected") }),
  no_words: await typed({ statuses: [LOCKED, UNLOCKED], unlock: refused(NO_WORDS) }),
  phone_unexpected: await phoned({ statuses: [LOCKED, UNLOCKED], phoneOpen: refused("unexpected") }),
  settled: await typed({
    statuses: [LOCKED, UNLOCKED],
    unlock: { ...refused("migrating"), settled: "undone", warning: "not-recorded" },
  }),
  // The page reads the profile again: locked again by then, the page says only the refusal, and shows its methods.
  relocked: await typed({ statuses: [LOCKED, LOCKED], unlock: refused("migrating") }),
  // Its `status` refused too (the same entry at the staging path, which a lock request can go on past while it closes the
  // profile): the page does not say the profile is unlocked now, nor offer "Open"; it says that the unlock went through,
  // that the window was refused and that the profile could not be read again, and offers to read it again.
  status_refused: await typed({ statuses: [LOCKED, refusal("staging-refused")], unlock: refused("staging-refused") }),
  phone_status_refused: await phoned({ statuses: [LOCKED, refusal("storage-failed")], phoneOpen: refused("staging-unproven") }),
  // Read again: what it reads then says, as after an unlock whose profile could be read.
  again_unlocked: await typed(
    { statuses: [LOCKED, refusal("staging-refused"), UNLOCKED], unlock: refused("staging-refused") },
    { again: true }
  ),
  again_locked: await typed(
    { statuses: [LOCKED, refusal("staging-refused"), LOCKED], unlock: refused("staging-refused") },
    { again: true }
  ),
  again_refused: await typed(
    { statuses: [LOCKED, refusal("staging-refused"), refusal("staging-refused")], unlock: refused("staging-refused") },
    { again: true }
  ),
  again_gone: await typed(
    { statuses: [LOCKED, refusal("staging-refused"), refusal("not-found")], unlock: refused("staging-refused") },
    { again: true }
  ),
  // Gone meanwhile: the page says that, as for any failure after it loaded.
  gone: await typed({ statuses: [LOCKED, refusal("not-found")], unlock: refused("migrating") }),
  // The helper's own refusal is a failed unlock, as before.
  wrong_secret: await typed({ unlock: refusal("wrong-secret") }),
  phone_opened: await phoned({ statuses: [LOCKED, UNLOCKED], phoneOpen: { opened: "launched" } }),
  phone_staging_unproven: await phoned({ statuses: [LOCKED, UNLOCKED], phoneOpen: refused("staging-unproven") }),
  phone_migrating: await phoned({ statuses: [LOCKED, UNLOCKED], phoneOpen: refused("migrating"), phone: { settled: "finished" } }),
};
// #1169: "Open" on a page that reads the profile as not locked, with no link.
async function openPressed(answers) {
  const { doc, log } = await open(answers);
  const button = doc.byId.alternatives.children[0];
  const before = button?.textContent ?? null;
  button?.click();
  await flush();
  // JSON keeps an undefined argument as null: the page's "no directory".
  return { before, ...seen(doc, log), switched: log.switched.map(args => args.map(a => a ?? null)), statusArgs: log.statusArgs };
}
const BOUND = { p: 3, u: null, path: "/profiles/three", src: null };
out.open_button = {
  // Bound to a directory: "Open" passes it; a profile that got the id since is refused, and the page says it is gone.
  bound_gone: await openPressed({ held: BOUND, statuses: [UNLOCKED, refusal("not-found")], switchTo: refusal("not-found") }),
  // Bound, and still that profile: "Open" passes the directory, and the answer closes nothing here (left pending).
  bound: await openPressed({ held: BOUND, statuses: [UNLOCKED] }),
  // Not bound (a bare `p`) and its first read names no directory: by id, as before.
  unbound: await openPressed({ statuses: [UNLOCKED] }),
  // A bare `p`: bound to the directory its first read found, which "Open" passes; a profile that got the id since (its
  // read again finds it at another directory) is shown as gone.
  first_read: await openPressed({ statuses: [{ ...UNLOCKED, path: "/profiles/three" }] }),
  first_read_gone: await openPressed({
    statuses: [{ ...UNLOCKED, path: "/profiles/three" }, { ...UNLOCKED, path: "/profiles/new" }],
    switchTo: refusal("not-found"),
  }),
};
// #1169 review: a bare `p`, and the profile is deleted and its id given to a new one at another directory while the
// helper unlocks or the phone is asked. The Vault binds the window to the directory it unlocked and answers that
// refusal ("not-found"); the page read again the new profile by id alone and showed it as not locked, said "That way of
// unlocking is no longer there" and offered "Open" for it. Bound to its first read, the page reads again with that
// directory, and says the profile is gone.
const AT_THREE = { ...LOCKED, path: "/profiles/three" };
const HEIR = { ...UNLOCKED, name: "Novo", path: "/profiles/new" };
async function replacedWhileUnlocking(how) {
  const { doc, log } = await open({
    statuses: [AT_THREE, HEIR],
    unlock: refused("not-found"),
    phoneOpen: refused("not-found"),
    phone: { state: "unlocked" },
  });
  if (how === "typed") {
    doc.byId.password.value = "secret";
    for (const [type, listener] of doc.byId["password-form"].listeners) {
      if (type === "submit") {
        listener({ preventDefault() {} });
      }
    }
  } else {
    doc.getElementById("use-phone").click();
    await flush();
    log.starts[0].resolve(answer(1));
    await flush();
    for (const tick of log.timers.filter(Boolean)) {
      tick();
    }
  }
  await flush();
  const plain = args => args.map(a => a ?? null);
  return {
    ...seen(doc, log),
    unlockArgs: log.unlocks.map(plain),
    phoneStartArgs: log.starts.map(start => plain(start.args)),
    phoneOpenArgs: log.phoneOpens.map(plain),
    statusArgs: log.statusArgs.map(plain),
  };
}
out.replaced_while_unlocking = {
  typed: await replacedWhileUnlocking("typed"),
  phone: await replacedWhileUnlocking("phone"),
};
console.log(JSON.stringify(out));
