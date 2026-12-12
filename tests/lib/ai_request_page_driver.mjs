// Runs the agent permission request page (browser/shell/ai/request.js) against a stand-in for its document and the
// AI module, on a clock the script moves by hand, and prints, as JSON, what each case did: the states the page went
// through, its buttons and what its status line said (#863).
//
// The bridge removes a request as soon as the call that asked ends (the agent's client went away, a cancel, a stop,
// a pause or a revoke). The cases remove it while the page asks, keep it, remove it as the person answers, and make
// the page's look fail for another reason. The real engine runs the page in tests/integration/test_ai_ui.py.
// Used by tests/unit/test_shell.py.
//
//     node tests/lib/ai_request_page_driver.mjs <request.js>

import { pathToFileURL } from "node:url";

const settle = async () => {
  for (let i = 0; i < 10; i++) {
    await new Promise(resolve => setImmediate(resolve));
  }
};

// A clock the case moves: the page's setTimeout and setInterval run only when it says so.
const clock = { now: 0, timers: new Map(), next: 1 };
globalThis.setTimeout = (fn, ms = 0) => {
  const id = clock.next++;
  clock.timers.set(id, { fn, at: clock.now + Math.max(0, Number(ms) || 0), every: null });
  return id;
};
globalThis.setInterval = (fn, ms = 0) => {
  const id = clock.next++;
  const every = Math.max(1, Number(ms) || 0);
  clock.timers.set(id, { fn, at: clock.now + every, every });
  return id;
};
globalThis.clearTimeout = id => clock.timers.delete(id);
globalThis.clearInterval = id => clock.timers.delete(id);

async function advance(ms) {
  const end = clock.now + ms;
  for (;;) {
    const due = [...clock.timers.entries()].filter(([, timer]) => timer.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
    if (!due) {
      break;
    }
    const [id, timer] = due;
    clock.now = timer.at;
    if (timer.every) {
      timer.at += timer.every;
    } else {
      clock.timers.delete(id);
    }
    timer.fn();
    await settle();
  }
  clock.now = end;
}

class Element {
  constructor(doc, id) {
    this.doc = doc;
    this.id = id;
    this.textContent = "";
    this.dataset = {};
    this.attributes = new Map();
    this.listeners = [];
    this.hidden = false;
    this.disabled = false;
    this.classList = { add() {} };
  }
  focus() {
    this.doc.activeElement = this;
  }
  addEventListener(type, listener) {
    if (type === "click") {
      this.listeners.push(listener);
    }
  }
  click() {
    if (this.disabled || this.hidden) {
      return; // a disabled or hidden button gets no click
    }
    for (const listener of this.listeners) {
      listener({ target: this });
    }
  }
  prepend() {}
  append() {}
  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }
  hasAttribute(name) {
    return this.attributes.has(name);
  }
  toggleAttribute(name, force) {
    if (force ?? !this.attributes.has(name)) {
      this.attributes.set(name, "");
    } else {
      this.attributes.delete(name);
    }
  }
}

function page() {
  const states = [];
  const body = {
    dataset: new Proxy(
      { state: "loading" },
      {
        set(target, key, value) {
          if (key === "state") {
            states.push(value);
          }
          target[key] = value;
          return true;
        },
      },
    ),
  };
  const doc = { documentElement: { dataset: {} }, body, visibilityState: "visible", listeners: [] };
  doc.activeElement = body;
  const ids = ["who", "headline", "risk", "risk-text", "target", "where", "only-if", "expires", "deny", "once", "session", "status"];
  const byId = Object.fromEntries(ids.map(id => [id, new Element(doc, id)]));
  for (const id of ["risk", "target", "expires"]) {
    byId[id].hidden = true;
  }
  doc.getElementById = id => byId[id] ?? null;
  doc.querySelectorAll = selector => (selector === "#actions button" ? [byId.deny, byId.once, byId.session] : []);
  doc.querySelector = () => null;
  doc.createElementNS = () => new Element(doc, "");
  doc.addEventListener = (type, listener) => doc.listeners.push([type, listener]);
  doc.removeEventListener = (type, listener) => {
    doc.listeners = doc.listeners.filter(([t, l]) => t !== type || l !== listener);
  };
  return { doc, byId, states };
}

/** A promise the case settles when it wants. */
function held() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => ([resolve, reject] = [res, rej]));
  return { promise, resolve, reject };
}

function fail(code) {
  return Promise.reject(new Error(code));
}

const REQUEST = {
  id: "0123456789abcdef", agent: "Codex", autonomy: "restricted", capability: "interact", risk: "warning",
  target: "https://docs.example", place: { kind: "workspace" },
  expires: "2099-01-01T00:00:00+00:00", // far away: only the page's look again can end the asking
};

let run = 0;

/** Opens the page on a request; `lookup` answers each ai.request(), `reply` each ai.answer(). */
async function open(lookup, reply = async () => ({ done: true })) {
  clock.timers.clear();
  clock.now = 0;
  const { doc, byId, states } = page();
  const log = { lookups: 0, answers: [], closed: 0 };
  globalThis.document = doc;
  globalThis.location = { search: `?id=${REQUEST.id}` };
  globalThis.browser = {
    i18n: {
      getMessage: (key, args = []) => [key, ...[args].flat()].join(" "),
      getUILanguage: () => "en",
    },
    runtime: {
      sendMessage: async () => {
        log.closed++;
        return true;
      },
    },
    nulavioAI: {
      request: () => {
        log.lookups++;
        return lookup();
      },
      answer: (...args) => {
        log.answers.push(args);
        return reply(...args);
      },
    },
  };
  // A fresh copy of the page for each case: it runs its script once, when it loads.
  await import(`${pathToFileURL(process.argv[2]).href}?case=${++run}`);
  await settle();
  return { doc, byId, states, log };
}

const view = ({ byId, states, log }) => ({
  state: document.body.dataset.state,
  states: [...states],
  everExpired: states.includes("expired"),
  buttons: Object.fromEntries(["deny", "once", "session"].map(name => [name, { hidden: byId[name].hidden, disabled: byId[name].disabled }])),
  expiresHidden: byId.expires.hidden,
  onlyIfHidden: byId["only-if"].hidden,
  status: byId.status.textContent,
  level: byId.status.dataset.level ?? null,
  lookups: log.lookups,
  answers: log.answers.length,
});

const out = {};

{
  // The bridge removes the request while the page asks, before Allow is armed: the page says it expired, without a
  // click, and no answer is left to press, also once the arming time has passed.
  let present = true;
  const opened = await open(() => (present ? Promise.resolve(REQUEST) : fail("expired")));
  const asking = view(opened);
  present = false;
  await advance(1000);
  const soon = view(opened);
  await advance(10000);
  out.removed = { asking, soon, later: view(opened) };
}

{
  // The request stays: the page keeps asking, and Allow is armed after its moment.
  const opened = await open(() => Promise.resolve(REQUEST));
  await advance(10000);
  out.kept = view(opened);
}

{
  // The person presses Deny; the bridge takes the answer and removes the request before the answer call returns:
  // the page never says "expired" on the way to "answered".
  let present = true;
  const answering = held();
  const opened = await open(() => (present ? Promise.resolve(REQUEST) : fail("expired")), () => answering.promise);
  opened.byId.deny.click();
  await settle();
  present = false;
  await advance(5000);
  const pending = view(opened);
  answering.resolve({ done: true });
  await settle();
  out.answered = { pending, after: view(opened) };
}

{
  // The look fails for another reason (the tools could not be reached): the page keeps asking, and notices the
  // removal at a later look.
  let error = "";
  const opened = await open(() => (error ? fail(error) : Promise.resolve(REQUEST)));
  error = "helper-failed";
  await advance(5000);
  const failing = view(opened);
  error = "expired";
  await advance(2000);
  out.other_error = { failing, after: view(opened) };
}

console.log(JSON.stringify(out));
