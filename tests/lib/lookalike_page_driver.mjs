// Runs the look-alike warning page (browser/shell/passwords/lookalike.js) against a stand-in for its document and
// the passwords module, presses "Continue" from the keyboard, and prints, as JSON, what each case did: how often the
// module was asked to remember the choice, whether the button was ever disabled, its aria-disabled while the save was
// pending and after it, where the keyboard focus was, and what the page said and where it went (#836).
//
// The stand-in document follows the HTML focus rules a browser applies: a disabled or hidden button gets no click
// (Enter or Space cannot reach it), and a focused element that becomes disabled or hidden loses the focus to the
// body (the focus fixup rule). Whether the engine drops the focus on this page has not been checked in a real build
// (#836); this is the case the issue names. Used by tests/unit/test_shell.py; the real engine runs the page in
// tests/integration/test_passwords.py.
//
//     node tests/lib/lookalike_page_driver.mjs <lookalike.js>

import { pathToFileURL } from "node:url";

const flush = async () => {
  for (let i = 0; i < 5; i++) {
    await new Promise(resolve => setTimeout(resolve, 0));
  }
};

const SITE = "paypa1.example";
const SIMILAR = "paypal.example";

class Element {
  constructor(doc, id) {
    this.doc = doc;
    this.id = id;
    this.textContent = "";
    this.dataset = {};
    this.attributes = new Map();
    this.listeners = [];
    this._hidden = false;
    this._disabled = false;
    this.everDisabled = false;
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
    this.everDisabled ||= this._disabled;
    this.fixup();
  }
  fixup() {
    if ((this._hidden || this._disabled) && this.doc.activeElement === this) {
      this.doc.activeElement = this.doc.body;
    }
  }
  focus() {
    if (!this._hidden && !this._disabled) {
      this.doc.activeElement = this;
    }
  }
  addEventListener(type, listener) {
    if (type === "click") {
      this.listeners.push(listener);
    }
  }
  click() {
    if (this._disabled || this._hidden) {
      return;
    }
    for (const listener of this.listeners) {
      listener({ target: this });
    }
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
  closest() {
    return null;
  }
}

function page() {
  const doc = { documentElement: { dataset: {} }, body: { dataset: {} } };
  doc.activeElement = doc.body;
  const ids = ["headline", "explain", "address", "go-real", "continue", "continue-note", "status", "why-continue"];
  const byId = Object.fromEntries(ids.map(id => [id, new Element(doc, id)]));
  byId["why-continue"]._hidden = true;
  doc.getElementById = id => byId[id] ?? null;
  doc.querySelector = () => null;
  doc.querySelectorAll = () => [];
  return { doc, byId };
}

let run = 0;

/** Opens the warning for a look-alike of a saved site; `dismiss` is the passwords module's answer to "Continue". */
async function open(dismiss) {
  const { doc, byId } = page();
  const log = { calls: 0, went: null, errors: 0 };
  globalThis.document = doc;
  globalThis.location = {
    search: `?url=${encodeURIComponent(`https://${SITE}/login`)}`,
    replace: href => (log.went = href),
  };
  globalThis.history = { back: () => (log.went = "back") };
  globalThis.console.error = () => log.errors++;
  globalThis.browser = {
    i18n: {
      getMessage: (key, args = []) => [key, ...[args].flat()].join(" "),
      getUILanguage: () => "en",
    },
    nulavioPasswords: {
      canGoBack: async () => true,
      check: async () => ({ suspicious: true, site: SITE, similar: SIMILAR, inPrivate: false }),
      dismiss: (...args) => {
        log.calls++;
        return dismiss(...args);
      },
    },
  };
  // A fresh copy of the page for each case: it runs its script once, when it loads.
  await import(`${pathToFileURL(process.argv[2]).href}?case=${++run}`);
  await flush();
  return { doc, byId, log };
}

/** A promise the case settles when it wants: the save stays pending until then. */
function held() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => ([resolve, reject] = [res, rej]));
  return { promise, resolve, reject };
}

const focused = doc => doc.activeElement?.id ?? "body";

/** Presses "Continue" from the keyboard twice while the save is pending, then ends the save with `end`. */
async function failed(end, { tabAway = false } = {}) {
  const saves = [];
  const { doc, byId, log } = await open(() => {
    const save = held();
    saves.push(save);
    return save.promise;
  });
  const button = byId["continue"];
  button.focus();
  const before = focused(doc);
  button.click(); // Enter on the focused button
  await flush();
  button.click(); // again, while the choice is still being saved
  await flush();
  const pending = {
    calls: log.calls,
    aria: button.getAttribute("aria-disabled"),
    focused: focused(doc),
  };
  if (tabAway) {
    byId["go-real"].focus(); // the person moves on while the save is pending
  }
  end(saves[0]);
  await flush();
  const after = {
    calls: log.calls,
    aria: button.getAttribute("aria-disabled"),
    disabled: button.disabled,
    everDisabled: button.everDisabled,
    hidden: button.hidden,
    focused: focused(doc),
    level: byId["status"].dataset.level ?? null,
    went: log.went,
  };
  // Pressed again after the failure: the choice is asked for again, and saved this time.
  button.click();
  await flush();
  saves.at(-1)?.resolve({ dismissed: true });
  await flush();
  return { before, pending, after, again: { calls: log.calls, went: log.went } };
}

const out = {};
out.thrown = await failed(save => save.reject(new Error("disk full")));
out.refused = await failed(save => save.resolve({ dismissed: false }));
out.no_way_back = await failed(save => save.reject(new Error("no-way-back")));
out.tabbed_away = await failed(save => save.reject(new Error("disk full")), { tabAway: true });
console.log(JSON.stringify(out));
