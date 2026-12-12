// Runs the look-alike warning page (browser/shell/passwords/lookalike.js) against a stand-in for its document and
// the passwords module, presses "Continue" from the keyboard, and prints, as JSON, what each case did: how often the
// module was asked to remember the choice, whether the button was ever disabled, its aria-disabled while the save was
// pending and after it, where the keyboard focus was, and what the page said and where it went (#836). It also shows
// the page again as the back/forward cache does (a `pageshow` event with `persisted`, on a stand-in `window`) after
// "Continue" went on to the site or back, and presses "Continue" there (#1281).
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

/** Opens the warning for a look-alike of a saved site; `dismiss` is the passwords module's answer to "Continue".
    `frame`: the password field was in a frame of the tab's page (`in=frame`), so "Continue" goes back. */
async function open(dismiss, { frame = false } = {}) {
  const { doc, byId } = page();
  const log = { calls: 0, went: null, errors: 0 };
  const pageshow = [];
  globalThis.document = doc;
  globalThis.window = {
    addEventListener: (type, listener) => type === "pageshow" && pageshow.push(listener),
  };
  globalThis.location = {
    search: `?url=${encodeURIComponent(`https://${SITE}/login`)}${frame ? "&in=frame" : ""}`,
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
  // The engine shows the page again: `persisted` when it comes back from the back/forward cache.
  const show = async persisted => {
    for (const listener of pageshow) {
      listener({ type: "pageshow", persisted });
    }
    await flush();
  };
  return { doc, byId, log, show };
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

/** "Continue" is saved and the page goes on (to the site, or back); then the engine shows the page again from the
    back/forward cache (Back, or Forward after going back) and "Continue" is pressed there. */
async function restored({ frame = false } = {}) {
  const saves = [];
  const { byId, log, show } = await open(
    () => {
      const save = held();
      saves.push(save);
      return save.promise;
    },
    { frame }
  );
  const button = byId["continue"];
  button.focus();
  button.click();
  await flush();
  saves[0].resolve({ dismissed: true });
  await flush();
  const gone = { calls: log.calls, aria: button.getAttribute("aria-disabled"), went: log.went };
  button.click(); // while the page goes on: still pending
  await flush();
  const goingOn = { calls: log.calls };
  log.went = null;
  await show(true);
  const shown = { aria: button.getAttribute("aria-disabled"), hidden: button.hidden };
  button.click();
  await flush();
  const pressed = { calls: log.calls, aria: button.getAttribute("aria-disabled") };
  saves.at(-1).resolve({ dismissed: true });
  await flush();
  return { gone, goingOn, shown, pressed, went: log.went };
}

/** `pageshow` while the save is still pending: a show that is not from the cache (`persisted` false) keeps the press
    pending; a show from the cache drops it, and its answer, when it comes late, neither goes on nor speaks. */
async function shownWhileSaving() {
  const saves = [];
  const { byId, log, show } = await open(() => {
    const save = held();
    saves.push(save);
    return save.promise;
  });
  const button = byId["continue"];
  button.focus();
  button.click();
  await flush();
  await show(false);
  button.click();
  await flush();
  const fresh = { calls: log.calls, aria: button.getAttribute("aria-disabled") };
  await show(true);
  const restoredAria = button.getAttribute("aria-disabled");
  saves[0].resolve({ dismissed: true }); // the first press's answer, after the page came back
  await flush();
  const late = { went: log.went, aria: button.getAttribute("aria-disabled"), level: byId["status"].dataset.level ?? null };
  button.click();
  await flush();
  const again = { calls: log.calls, aria: button.getAttribute("aria-disabled") };
  saves[0].resolve({ dismissed: true }); // settled already: changes nothing
  saves.at(-1).resolve({ dismissed: true });
  await flush();
  return { fresh, restoredAria, late, again, went: log.went };
}

/** The page is shown again from the back/forward cache while a press is pending, "Continue" is pressed there, and
    then the first press's save fails (`no-way-back`, which would hide "Continue"): the late failure must not end the
    press now in flight, hide the button or speak. The second press's answer then goes on to the site. */
async function failedAfterRestore() {
  const saves = [];
  const { byId, log, show } = await open(() => {
    const save = held();
    saves.push(save);
    return save.promise;
  });
  const button = byId["continue"];
  button.focus();
  button.click();
  await flush();
  await show(true);
  button.click(); // a new press, pending while the first one's save is still out
  await flush();
  saves[0].reject(new Error("no-way-back")); // the first press's save fails late
  await flush();
  const late = {
    calls: log.calls,
    aria: button.getAttribute("aria-disabled"),
    hidden: button.hidden,
    level: byId["status"].dataset.level ?? null,
    went: log.went,
  };
  saves.at(-1).resolve({ dismissed: true });
  await flush();
  return { late, went: log.went };
}

const out = {};
out.thrown = await failed(save => save.reject(new Error("disk full")));
out.refused = await failed(save => save.resolve({ dismissed: false }));
out.no_way_back = await failed(save => save.reject(new Error("no-way-back")));
out.tabbed_away = await failed(save => save.reject(new Error("disk full")), { tabAway: true });
out.restored = await restored();
out.restored_frame = await restored({ frame: true });
out.shown_while_saving = await shownWhileSaving();
out.failed_after_restore = await failedAfterRestore();
console.log(JSON.stringify(out));
