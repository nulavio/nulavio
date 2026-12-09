// Runs the unlock page of a locked profile (browser/shell/vault/unlock.js) against a stand-in for its document and the
// Vault API, presses "Use phone" while a start is still pending, and prints, as JSON, what each case did: how many
// phone unlocks were started, the button's aria-disabled and the keyboard focus while the start was pending, the QR
// the page shows, the poll timers it set and the sessions they asked about (#844).
//
// Each start begins a helper whose request replaces the profile's earlier one (#669), so a page that started two
// showed whichever answer came last: when that was the first start's, its QR was already replaced. The answers come
// here in the order the case says. Used by tests/unit/test_shell.py; the real engine runs the page in
// tests/integration/test_vault_ui.py.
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

async function open() {
  const doc = makeDocument();
  const log = { starts: [], polled: [], timers: [] };
  globalThis.document = doc;
  globalThis.location = { search: "?p=3" };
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
    i18n: { getMessage: (key, args = []) => [key, ...[args].flat()].join(" "), getUILanguage: () => "en" },
    runtime: { sendMessage: async () => true },
    nulavioRouting: { held: async () => null },
    nulavioVault: {
      capabilities: async () => ({ storage: true, sodium: true, phone: true }),
      status: async () => ({
        name: "Cofre", color: "sky", encrypted: true, locked: true,
        methods: [{ method: "password" }, { method: "phone" }, { method: "recovery-code" }],
      }),
      phoneStart: (...args) => {
        const start = held();
        log.starts.push({ args, ...start });
        return start.promise;
      },
      phoneSession: async (session, action) => {
        log.polled.push([session, action]);
        return { session, state: "waiting-for-phone" };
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

const out = {};
out.double_click = await doubleClick();
out.failed_then_again = await failedThenAgain();
console.log(JSON.stringify(out));
