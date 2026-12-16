/* Nulavio Guard review: changes made to this profile outside the browser
   since it last ran. Each one is undone or kept by the user's click; nothing
   happens on its own. */

import { localize, t } from "../lib/i18n.js";
import { closeOwnTab } from "../lib/tabs.js";
import { announce, errorText, h } from "../lib/ui.js";

const guard = browser.nulavioGuard;

const UNDO_LABELS = {
  "extension-added": "guardUndoExtension",
  "extension-changed": "guardUndoExtension",
  "pref-changed": "guardUndoPref",
  "root-added": "guardUndoRoot",
  "module-added": "guardUndoModule",
  "search-changed": "guardUndoSearch",
};
const REVEALABLE = new Set(["host-added", "host-changed", "userjs-added", "userjs-changed"]);

/* Most consequential first: what can read your traffic or run code, then where your data goes. */
const ORDER = [
  "root-added", "module-added", "extension-added", "extension-changed", "host-added", "host-changed",
  "pref-changed", "search-changed", "policies-changed", "userjs-added", "userjs-changed", "extension-removed",
];
const rank = f => (ORDER.includes(f.kind) ? ORDER.indexOf(f.kind) : ORDER.length);

function value(v) {
  if (v === null || v === undefined || v === "") {
    return t("guardValueDefault");
  }
  return String(v);
}

/* The version before and after; when the engine says the same version for another file (#136), that is
   what is said: an arrow between two equal versions would read as nothing changed. */
function changedVersion(f) {
  if (f.before.version !== f.after.version) {
    return `${f.before.version} → ${f.after.version}`;
  }
  if (typeof f.before.digest !== "string" || f.before.digest === f.after.digest) {
    return f.after.version;
  }
  // Another file, or one that can no longer be read: the second is not called a replacement.
  return `${f.after.version} · ${t(typeof f.after.digest === "string" ? "guardFileReplaced" : "guardFileUnreadable")}`;
}

function describe(f) {
  switch (f.kind) {
    case "extension-added":
      return {
        title: t("guardExtensionAdded", [f.after.name]),
        detail: `${f.key} · ${f.after.version}`,
        why: t(f.after.active ? "guardExtensionWhy" : "guardExtensionWhyOff"),
      };
    case "extension-changed":
      return {
        title: t("guardExtensionChanged", [f.after.name]),
        detail: `${f.key} · ${changedVersion(f)}${!f.before.active && f.after.active ? ` · ${t("guardTurnedOn")}` : ""}`,
        why: t("guardExtensionChangedWhy"),
      };
    case "extension-removed":
      return { title: t("guardExtensionRemoved", [f.before.name]), detail: f.key, why: t("guardExtensionRemovedWhy") };
    case "pref-changed":
      return { title: t("guardPrefChanged"), detail: `${f.key}: ${value(f.before)} → ${value(f.after)}`, why: t("guardPrefWhy") };
    case "root-added":
      return { title: t("guardRootAdded"), detail: `${f.after.subject}\nSHA-256 ${f.key}`, why: t("guardRootWhy") };
    case "module-added":
      return { title: t("guardModuleAdded", [f.key]), detail: f.after.library, why: t("guardModuleWhy") };
    case "host-added":
    case "host-changed":
      return {
        title: t(f.kind === "host-added" ? "guardHostAdded" : "guardHostChanged", [f.after.name]),
        detail: `${f.after.program ?? "?"}\n${f.key}`,
        why: t("guardHostWhy"),
      };
    case "policies-changed":
      return { title: t("guardPolicies"), detail: (f.after?.names ?? []).join(", ") || t("guardValueDefault"), why: t("guardPoliciesWhy") };
    case "userjs-added":
    case "userjs-changed":
      return { title: t(f.kind === "userjs-added" ? "guardUserJsAdded" : "guardUserJsChanged"), detail: "user.js", why: t("guardUserJsWhy") };
    case "search-changed": {
      // Each default that changed, the one for private windows named as such (#896): a change of that one alone
      // read as the regular engine going to itself.
      const change = part => `${value(f.before?.[part])} → ${value(f.after?.[part])}`;
      const lines = [];
      if (f.before?.default !== f.after?.default) {
        lines.push(change("default"));
      }
      if (f.before?.private !== f.after?.private) {
        lines.push(t("guardSearchPrivate", [change("private")]));
      }
      return { title: t("guardSearchChanged"), detail: lines.join("\n") || change("default"), why: t("guardSearchWhy") };
    }
    default:
      return { title: f.kind, detail: f.key, why: "" };
  }
}

async function act(action, finding) {
  try {
    if (action === "reveal") {
      await guard.reveal(finding.id);
      return;
    }
    // The list is redrawn without this finding: the keyboard goes to the one that takes its place (the
    // next, or the previous after the last), not back to the top of the page (audit 2026-11 S-05). To its
    // title, never to one of its buttons: a second Enter would undo or keep a change nobody had read yet.
    const place = [...document.querySelectorAll("#findings > li")].findIndex(li => li.dataset.findingId === finding.id);
    acting++;
    let left;
    try {
      left = await guard.resolve(finding.id, action);
    } finally {
      acting--;
    }
    render(left);
    const cards = document.querySelectorAll("#findings > li");
    const title = cards[Math.min(Math.max(place, 0), cards.length - 1)]?.querySelector("h2");
    if (title) {
      title.tabIndex = -1; // reachable by this move only, not a stop in the Tab order
      title.focus();
    }
    const said = t(action === "undo" ? "guardUndone" : "guardKept");
    announce(left.length ? said : `${said} ${t("guardAllReviewed")}`); // the last one: the review is over
  } catch (e) {
    // An undo that could do only part of it (one of the two search engines, #896) leaves its finding saying what is
    // still changed: the card says that now, not what it said before the click.
    await redraw();
    // Redrawing the last card can announce "All reviewed". The write error must be the final announcement.
    announce(errorText(e), "error");
  }
}

function item(f) {
  const { title, detail, why } = describe(f);
  const buttons = [];
  if (f.undoable) {
    buttons.push(h("button", { class: "button button--primary", type: "button", dataset: { action: "undo" }, text: t(UNDO_LABELS[f.kind]) }));
  }
  if (REVEALABLE.has(f.kind)) {
    buttons.push(h("button", { class: "button button--secondary", type: "button", dataset: { action: "reveal" }, text: t("guardReveal") }));
  }
  buttons.push(
    h("button", {
      class: "button button--secondary",
      type: "button",
      dataset: { action: "keep" },
      text: t(f.kind === "extension-removed" || f.kind === "policies-changed" ? "guardUnderstood" : "guardKeep"),
    })
  );
  for (const button of buttons) {
    button.addEventListener("click", () => act(button.dataset.action, f));
  }
  return h(
    "li",
    { class: "card stack stack--tight", dataset: { findingId: f.id, kind: f.kind } },
    h("h2", { class: "card__title", text: title }),
    h("p", { class: "mono finding__detail", text: detail }),
    why ? h("p", { class: "hint", text: why }) : null,
    h("div", { class: "actions" }, ...buttons)
  );
}

let reviewing = false; // findings were shown: an empty list now means the last one was just resolved
let acting = 0; // keeps and undos under way, which redraw the list themselves and place the keyboard
let shown = ""; // what the list shows, to redraw only when it changed

function render(findings) {
  shown = JSON.stringify(findings);
  const list = document.getElementById("findings");
  list.replaceChildren(...[...findings].sort((a, b) => rank(a) - rank(b) || a.id.localeCompare(b.id)).map(item));
  list.removeAttribute("aria-busy");
  document.getElementById("empty").hidden = findings.length > 0;
  document.body.dataset.state = findings.length ? "review" : "empty";
  document.body.dataset.count = String(findings.length);
  if (!findings.length) {
    guard.hideBar().catch(() => {});
    // The page says what it is now: nothing to review (audit 2026-11 GUARD-01).
    document.title = t("guardEmptyTitle");
    document.getElementById("headline").textContent = t("guardEmptyTitle");
    document.getElementById("intro").textContent = t("guardIntroEmpty");
    // Why there is nothing, when there is a reason (audit 2026-11 GUARD-02); else "as Nulavio last saw it".
    guard.check().then(result => {
      const key = result?.state === "first" ? "guardFirst"
        : result?.reason === "temporary" ? "guardSkippedTemporary"
          : result?.reason === "ai-workspace" ? "guardSkippedWorkspace" : null;
      if (key && !reviewing) {
        document.querySelector("#empty .hint").textContent = t(key);
      }
    }).catch(() => {});
    if (reviewing) {
      document.getElementById("close").focus();
    }
  }
  reviewing = findings.length > 0;
}

document.getElementById("close").addEventListener("click", () => closeOwnTab());

// #351: a finding added or updated while the page is open (the engine takes a replaced extension in a moment after
// the start-up check, and the finding then says its version) is shown without reopening the page. The keyboard
// stays where it was: on the same control of the same finding when it is still there.
guard.onChanged.addListener(() => redraw());

async function redraw() {
  if (acting) {
    return;
  }
  const findings = await guard.findings().catch(() => null);
  if (!findings || acting || JSON.stringify(findings) === shown) {
    return;
  }
  const focused = document.activeElement;
  const card = focused?.closest?.("#findings > li");
  const cards = () => [...document.querySelectorAll("#findings > li")];
  const where = card ? { id: card.dataset.findingId, action: focused.dataset?.action ?? null, place: cards().indexOf(card) } : null;
  const before = reviewing;
  render(findings);
  if (before && !findings.length) {
    announce(t("guardAllReviewed")); // resolved elsewhere (another review tab): the page says why it changed
  }
  if (where) {
    const again = cards().find(li => li.dataset.findingId === where.id);
    // The same control of the same finding; when that finding went away, the title of the one now in its place.
    let target = again && where.action ? again.querySelector(`button[data-action="${where.action}"]`) : again?.querySelector("h2");
    if (!again) {
      const now = cards();
      target = now[Math.min(where.place, now.length - 1)]?.querySelector("h2");
    }
    if (target) {
      if (target.localName === "h2") {
        target.tabIndex = -1;
      }
      target.focus();
    }
  }
}

localize();
guard
  .findings()
  .then(render)
  .catch(e => {
    document.body.dataset.state = "error";
    document.getElementById("findings").removeAttribute("aria-busy"); // nothing is loading any more (SB-19)
    announce(errorText(e), "error");
  })
  .finally(() => {
    document.documentElement.dataset.ready = "true";
    document.querySelector("#findings button")?.focus();
  });
