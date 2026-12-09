// Runs the ask and blocked pages for a held link (browser/shell/routing/page.js) against a stand-in for their document
// and for the routing, profiles and tabs APIs, and prints, as JSON, what one case showed when the page was drawn, after
// a click on its first button, and after a click on "open here" when the case asks for one: the explanation, the route
// card, the "why", the "Remember" choice and hint, the buttons, the status line, and the calls the page made.
//
// #1170: a send refused because the destination is gone (`invalid-profile`, `not-found`) took the buttons that name it
// away (#1130), but the card, the explanation, the "why" and the "Remember" hint still named it. Used by
// tests/unit/test_routing_open_in.py; the real engine runs the pages in tests/integration/test_held_links.py.
//
//     node tests/lib/routing_page_driver.mjs <page.js> <case>

import { pathToFileURL } from "node:url";

const settle = async () => {
  for (let i = 0; i < 20; i++) {
    await new Promise(resolve => setImmediate(resolve));
  }
};

// -- a document as far as the page and lib/ui.js use it --------------------------------------------------------------

class Node {}
globalThis.Node = Node;

class Element extends Node {
  constructor(tag, id = null) {
    super();
    this.tag = tag;
    this.id = id;
    this.parent = null;
    this.children = [];
    this.text = "";
    this.dataset = {};
    this.attributes = new Map();
    this.listeners = [];
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.className = "";
    this.style = { setProperty() {} };
    this.root = false;
  }
  get textContent() {
    return this.text + this.children.map(c => c.textContent).join("");
  }
  set textContent(value) {
    this.text = String(value);
    this.children = [];
  }
  get isConnected() {
    let at = this;
    while (at.parent) {
      at = at.parent;
    }
    return at.root;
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
  remove() {
    if (this.parent) {
      this.parent.children = this.parent.children.filter(c => c !== this);
      this.parent = null;
    }
  }
  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }
  getAttribute(name) {
    return this.attributes.get(name) ?? null;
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
  addEventListener(type, listener) {
    this.listeners.push([type, listener]);
  }
  focus() {
    if (!this.disabled) {
      document.activeElement = this;
    }
  }
  click() {
    if (this.disabled || this.hidden) {
      return;
    }
    for (const [type, listener] of this.listeners) {
      if (type === "click") {
        listener({ target: this, button: 0 });
      }
    }
  }
}

// The elements of routing/ask.html and routing/blocked.html that page.js reads, hidden as the HTML has them.
const IDS = [
  "explain", "route", "route-from", "route-to", "url", "remember-field", "remember", "remember-label", "remember-hint",
  "actions", "status", "why", "why-text", "edit-rules",
];
const HIDDEN = ["route", "remember-field", "why"];

function makeDocument(mode) {
  const byId = Object.fromEntries(IDS.map(id => [id, new Element(id === "remember" ? "input" : "p", id)]));
  for (const element of Object.values(byId)) {
    element.root = true;
  }
  for (const id of HIDDEN) {
    byId[id].hidden = true;
  }
  const buttons = () => byId.actions.children.filter(c => c.tag === "button");
  const doc = {
    byId,
    documentElement: { dataset: {}, lang: "" },
    body: new Element("body"),
    getElementById: id => byId[id] ?? null,
    createElement: tag => new Element(tag),
    createElementNS: (_ns, tag) => new Element(tag),
    querySelectorAll(selector) {
      switch (selector) {
        case "#actions button":
          return buttons();
        case "#actions button[data-target]":
          return buttons().filter(b => "target" in b.dataset);
        default:
          return []; // [data-i18n], [data-i18n-attr], a[data-settings]: none in this stand-in
      }
    },
    querySelector(selector) {
      switch (selector) {
        case "#actions button":
          return buttons()[0] ?? null;
        case "#actions button[data-close]":
          return buttons().find(b => "close" in b.dataset) ?? null;
        default:
          return null;
      }
    },
  };
  doc.body.dataset.mode = mode;
  doc.activeElement = doc.body;
  return doc;
}

// -- the cases ---------------------------------------------------------------------------------------------------------

const HERE = { id: 1, name: "Aqui", path: "/profiles/current", color: "blue", avatar: null, isCurrent: true };
const BANK = { id: 2, name: "Bancos", path: "/profiles/other", color: "green", avatar: null, isCurrent: false };
const URL_ = "https://bank.example/page";

// The rule as routing's state() gives it to the page: for bank.example, to profile 2 by its directory.
const rule = (action, extra = {}) => ({
  id: "bank", match: "host", value: "bank.example", display: "bank.example", action, profileId: 2,
  profilePath: "/profiles/other", profileName: "Bancos", profileColor: "green", targetPath: "/profiles/other",
  missing: false, ...extra,
});

const ASK = { mode: "ask", held: { u: URL_, r: "bank" }, rules: [rule("ask")] };
const BLOCKED = { mode: "blocked", held: { u: URL_, r: "bank", p: 2, path: "/profiles/other", why: "launch" }, rules: [rule("open-in")] };
const DEFAULT = {
  mode: "blocked",
  held: { u: URL_, by: "default", p: 2, path: "/profiles/other", why: "launch" },
  rules: [],
  fallback: { profileId: 2, profileName: "Bancos", missing: false, protected: false },
};

// remember: check "Remember" before the click. refuse: openIn's refusal. openHere: click "open here" afterwards.
const CASES = {
  ask_invalid_profile: { ...ASK, remember: true, refuse: "invalid-profile", openHere: true },
  ask_not_found: { ...ASK, remember: true, refuse: "not-found" },
  ask_other_refusal: { ...ASK, remember: true, refuse: "migrating" },
  ask_rule_missing: { ...ASK, rules: [rule("ask", { profileName: null, profileColor: null, targetPath: null, missing: true })] },
  ask_rule_gone: { ...ASK, rules: [] },
  blocked_not_found: { ...BLOCKED, refuse: "not-found" },
  blocked_other_refusal: { ...BLOCKED, refuse: "launch-failed" },
  default_invalid_profile: { ...DEFAULT, refuse: "invalid-profile" },
  // #1389: held with the code of a refusal at the staging path, which the page says; without one, as before.
  blocked_launch: BLOCKED,
  blocked_staging_refused: { ...BLOCKED, held: { ...BLOCKED.held, code: "staging-refused" } },
  blocked_locked_with_code: { ...BLOCKED, held: { ...BLOCKED.held, why: "locked", code: "staging-refused" } },
  default_launch: DEFAULT,
  default_staging_unproven: { ...DEFAULT, held: { ...DEFAULT.held, code: "staging-unproven" } },
  ask_with_code: { ...ASK, held: { ...ASK.held, why: "launch", code: "staging-refused" } },
};

const name = process.argv[3];
const spec = CASES[name];
if (!spec) {
  throw new Error(`no case ${name}`);
}

const calls = [];
const document = makeDocument(spec.mode);
globalThis.document = document;
globalThis.location = { search: "?h=held-1" };
globalThis.CSS = { escape: value => value };
console.error = () => {};
globalThis.browser = {
  i18n: {
    getMessage: (key, args = []) => [key, ...[args].flat()].join(" "),
    getUILanguage: () => "en",
  },
  runtime: {
    sendMessage: async message => {
      calls.push(["sendMessage", message.type]);
      return true;
    },
  },
  tabs: {
    getCurrent: async () => ({ id: 7 }),
    update: async (id, props) => {
      calls.push(["tabs.update", id, props.url]);
    },
  },
  nulavioProfiles: { list: async () => ({ profiles: [HERE, BANK] }) },
  nulavioRouting: {
    held: async (id, page) => (id === "held-1" && page === `routing/${spec.mode}.html` ? spec.held : null),
    state: async () => ({ rules: spec.rules, fallback: spec.fallback ?? { profileId: 0, profileName: null } }),
    openIn: async (...args) => {
      calls.push(["openIn", ...args]);
      if (spec.refuse) {
        throw Object.assign(new Error(spec.refuse), { code: spec.refuse });
      }
    },
    setRuleAction: async (...args) => {
      calls.push(["setRuleAction", ...args]);
    },
  },
};

const view = () => {
  const { byId } = document;
  const buttons = document.querySelectorAll("#actions button");
  return {
    explain: byId.explain.textContent,
    route: { hidden: byId.route.hidden, to: byId["route-to"].textContent, from: byId["route-from"].textContent },
    why: { hidden: byId.why.hidden, text: byId["why-text"].textContent },
    editRules: { hidden: byId["edit-rules"].hidden },
    remember: {
      hidden: byId["remember-field"].hidden,
      checked: byId.remember.checked,
      label: byId["remember-label"].textContent,
      hint: byId["remember-hint"].textContent,
    },
    buttons: buttons.map(b => ({ text: b.textContent, target: "target" in b.dataset, disabled: b.disabled })),
    describedBy: buttons[0]?.getAttribute("aria-describedby") ?? null,
    focused: document.activeElement === document.body ? null : document.activeElement.textContent,
    status: byId.status.textContent,
    level: byId.status.dataset.level ?? null,
    calls: structuredClone(calls),
  };
};

await import(pathToFileURL(process.argv[2]).href);
await settle();
const out = { drawn: view() };
if (spec.refuse) {
  if (spec.remember) {
    document.byId.remember.checked = true;
  }
  document.querySelector("#actions button").click();
  await settle();
  out.refused = view();
}
if (spec.openHere) {
  document.querySelectorAll("#actions button").find(b => b.textContent.startsWith("routingOpenIn Aqui")).click();
  await settle();
  out.openedHere = view();
}
process.stdout.write(JSON.stringify(out));
