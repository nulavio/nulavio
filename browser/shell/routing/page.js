/* Pages shown instead of a link that routing held back: "ask" (the user's
   rule says to ask first) and "blocked" (the target profile could not take
   it). Neither page loads the link: the address is shown as text, and opening
   it anywhere is an explicit choice.

   The page's address carries only the id the routing module gave the held
   link (`h`). The link, the rule, the profile and the reason are read back
   from the module: another extension can open this page with parameters of
   its own, and no link, rule or profile the page offers comes from it. */

import { localize, t } from "../lib/i18n.js";
import { wireSettingsLinks } from "../lib/settings.js";
import { closeOwnTab } from "../lib/tabs.js";
import { announce, chip, errorText, h, profileStates, stateBadge } from "../lib/ui.js";
import { openOrUnlock } from "../lib/reach.js";

const routing = browser.nulavioRouting;
const mode = document.body.dataset.mode;
const id = new URLSearchParams(location.search).get("h");

function webUrl(raw) {
  try {
    const url = new URL(raw);
    return url.protocol === "http:" || url.protocol === "https:" ? url : null;
  } catch {
    return null;
  }
}

// Set once the link went to the other profile, or to its unlock page. From then on a failed close gives back
// only "Don't open", which just closes the tab: "Open in …" again would send the link a second time.
let sent = false;

function enableActions(enabled) {
  for (const b of document.querySelectorAll("#actions button")) {
    b.disabled = !enabled || (sent && !("close" in b.dataset));
  }
}

// "Don't open", and the end of "Open in …": in a window's only tab the window stays, on a new tab, as it
// does for every Shell page (#720). A tab that could not close says so and gives back the buttons it may use.
function closeThisTab() {
  return closeOwnTab(text => {
    announce(text, "error", { control: null });
    enableActions(true);
  });
}

async function openHere(url, rule, remember) {
  if (remember && rule) {
    await routing.setRuleAction(rule.id, "stay");
  }
  const tab = await browser.tabs.getCurrent();
  await browser.tabs.update(tab.id, { url: url.href });
}

// What the page says once its destination is gone, set by render() for the page's mode: the words it shows for a
// missing destination, and whether its "why" names that profile.
const missing = { explain: null, why: false };

// #1170: a refusal that says the destination is gone draws the page as for a missing destination. The card, the "why"
// and the "Remember" choice and hint named it and said where later links would go; "Remember" is unchecked too, so
// "open here" does not save a choice the page no longer shows.
function destinationGone() {
  for (const end of ["route-from", "route-to"]) {
    document.getElementById(end).replaceChildren();
  }
  document.getElementById("route").hidden = true;
  if (missing.why) {
    document.getElementById("why").hidden = true;
    document.getElementById("why-text").textContent = "";
    document.getElementById("edit-rules").hidden = false;
  }
  document.getElementById("remember").checked = false;
  document.getElementById("remember-field").hidden = true;
  document.getElementById("remember-label").textContent = "";
  document.getElementById("remember-hint").textContent = "";
  if (missing.explain) {
    document.getElementById("explain").textContent = missing.explain;
  }
}

// The link to the profile a button names (lib/reach.js), by id and directory. A refusal that says the profile is gone
// (deleted, or its id now names a new one, #1105) takes the buttons that name it away, so a click does not repeat the
// refusal; "open here" and "Don't open" stay (#1130 review). The rest of the page stops naming it (#1170).
async function send(profileId, href, path) {
  try {
    await openOrUnlock(profileId, href, path);
  } catch (e) {
    if (e?.message === "invalid-profile" || e?.message === "not-found") {
      for (const b of document.querySelectorAll("#actions button[data-target]")) {
        b.remove();
      }
      document.querySelector("#actions button")?.setAttribute("aria-describedby", "explain");
      destinationGone();
    }
    throw e;
  }
}

// "Open in …", "Try again" and "Unlock and open": routing reads the profile first, and only a locked one gets its
// unlock page, which opens the link there once unlocked (lib/reach.js); nothing loads here. `targetPath`: the directory
// of the profile the button names, so a new profile that got its id since is refused, not sent the link (#1105).
// "Remember" is saved once the link went (to the profile, or to its unlock page): a refused send leaves the rule
// asking, never sending later links unasked to a profile that got the id (#1130 review). Not saved after the link
// went (the rule was removed meanwhile, say), the page says that, not that the link did not go. Not saved includes a
// choice the group's store did not take: routing then leaves the rule as it was here too (#1170, #writeRules).
async function openThere(url, rule, targetPath, remember, name) {
  await send(rule.profileId, url.href, targetPath);
  sent = true;
  if (remember && rule.action === "ask") {
    try {
      await routing.setRuleAction(rule.id, "open-in");
    } catch (e) {
      console.error("Nulavio routing: remember", e);
      announce(t("routingRememberNotSaved", [name, rule.display]), "error");
      document.querySelector("#actions button[data-close]").textContent = t("warnCloseTab");
      enableActions(true);
      return;
    }
  }
  await closeThisTab();
}

function button(label, kind, action, { target = false } = {}) {
  const el = h("button", { class: `button ${kind}`, type: "button", text: label });
  if (target) {
    el.dataset.target = ""; // names the link's destination: taken away when routing says it is gone (send)
  }
  el.addEventListener("click", async () => {
    enableActions(false);
    try {
      await action();
    } catch (e) {
      announce(errorText(e), "error");
      enableActions(true);
      if (!el.isConnected) {
        document.querySelector("#actions button")?.focus(); // the button was taken away (send): not the page's end
      }
    }
  });
  return el;
}

function routeEnd(profile, note) {
  return [
    chip(profile, "md"),
    h("span", { class: "route__name", text: profile.name }),
    ...profileStates(profile).map(stateBadge),
    note ? h("span", { class: "route__note", text: note }) : null,
  ].filter(Boolean);
}

async function render() {
  // Not held by this browser (any more: held links do not outlive a restart), or held for the other page.
  const held = id ? await routing.held(id, `routing/${mode}.html`).catch(() => null) : null;
  if (!held) {
    document.getElementById("explain").textContent = t(id ? "routingLinkGone" : "routingBadLink");
    return;
  }
  const url = webUrl(held.u);
  if (!url) {
    document.getElementById("explain").textContent = t("routingBadLink");
    return;
  }
  document.getElementById("url").textContent = url.href;
  const [state, people] = await Promise.all([routing.state(), browser.nulavioProfiles.list().catch(() => null)]);
  const rule = (held.r && state.rules.find(r => r.id === held.r)) ?? null;
  const host = url.hostname;
  // Held because its destination is gone (deleted, or its id now names a new profile, #1105): the page offers no
  // profile for it, whichever has the id now.
  const gone = mode === "blocked" && held.why === "missing";
  // The rule's profile by id and directory (#1105): on the blocked page, the one the link was held for; else the one
  // routing named for the rule (its own directory, or for a rule stored before, the profile with the id then). The
  // buttons name it and send the link only there: no directory, no profile offered.
  const targetPath = gone || !rule || rule.missing ? null : typeof held.path === "string" ? held.path : rule.targetPath;
  const isTarget = p => p.id === rule.profileId && p.path === targetPath;
  const record = targetPath ? (people?.profiles.find(isTarget) ?? null) : null;
  // The list could not be read: routing's name, only for the same profile. A list read without it says it is gone.
  const named =
    people === null && targetPath && rule.targetPath === targetPath
      ? { name: rule.profileName, color: rule.profileColor, avatar: null }
      : null;
  const target = record ?? named;
  const current = people?.profiles.find(p => p.isCurrent) ?? null;

  // Where you are → where the rule sends the link (SPA-07).
  if (target && current) {
    document.getElementById("route-from").replaceChildren(...routeEnd(current, t("routingThisProfile")));
    document.getElementById("route-to").replaceChildren(...routeEnd(target));
    document.getElementById("route").hidden = false;
  }
  if (rule && target) {
    const why = document.getElementById("why");
    why.hidden = false;
    document.getElementById("why-text").textContent = t(rule.action === "ask" ? "routingWhyAsk" : "routingWhyOpen", [rule.display, target.name]);
    document.getElementById("edit-rules").hidden = true;
  }

  // #1389: a blocked page held because its profile was refused at the staging path says that refusal's own words
  // (err_*: what is there and what to do), not only that the profile could not be opened.
  const refused = mode === "blocked" && held.why === "launch" && typeof held.code === "string";
  const refusal = refused ? errorText({ message: held.code }) : null;
  const actions = [];
  const remember = () => document.getElementById("remember").checked;
  const here = current ? t(mode === "ask" ? "routingOpenIn" : "routingOpenInAnyway", [current.name]) : null;
  // A locked target is unlocked first, from here (SPA-08): never a dead end that pushes "open here".
  const toTarget = record?.locked
    ? button(
        t("routingUnlockAndOpen", [target.name]),
        "button--primary",
        () => openThere(url, rule, targetPath, mode === "ask" && remember(), target.name),
        { target: true }
      )
    : null;
  if (mode === "ask") {
    const explain = { typed: "routingAskExplainTyped", page: "routingAskExplainPage" }[held.src] ?? "routingAskExplain";
    // #1170: a rule whose profile is gone says that, not that the rule is gone; a send refused as gone says it too.
    missing.explain = t("routingAskMissing", [host]);
    missing.why = Boolean(rule && target);
    document.getElementById("explain").textContent = target
      ? t(explain, [host, target.name])
      : rule?.missing
        ? missing.explain
        : t("routingRuleGone", [host]);
    if (target) {
      const openIn = () => openThere(url, rule, targetPath, remember(), target.name);
      actions.push(toTarget ?? button(t("routingOpenIn", [target.name]), "button--primary", openIn, { target: true }));
      document.getElementById("remember-label").textContent = t("routingRememberFor", [rule.display]);
      // The hint names the buttons on the page: "Desbloquear e abrir" when the target is locked.
      document.getElementById("remember-hint").textContent = current
        ? t(record?.locked ? "routingRememberHintLocked" : "routingRememberHint", [target.name, current.name, rule.display])
        : "";
      document.getElementById("remember-field").hidden = false;
    }
    actions.push(button(here ?? t("routingOpenHere"), "button--secondary", () => openHere(url, rule, remember())));
  } else if (held.by === "default") {
    // UX6: the default destination for links from other apps could not take the link. Only the profile it was held
    // for, by id and directory: a new profile that got its id since is not it (#1075).
    const chosen = people?.profiles.find(p => p.id === held.p && p.path === held.path) ?? null;
    const launch = held.why === "launch" && chosen;
    missing.explain = t("routingBlockedMissingDefault", [host]);
    missing.why = state.fallback?.profileId === held.p; // "Links from other apps open in <the profile that is gone>"
    document.getElementById("explain").textContent = !launch
      ? missing.explain
      : refusal
        ? `${t("routingBlockedRefusedDefault", [host, chosen.name])} ${refusal}`
        : t("routingBlockedLaunchDefault", [host, chosen.name]);
    if (state.fallback?.profileName) {
      document.getElementById("why").hidden = false;
      document.getElementById("why-text").textContent = t("routingWhyDefault", [state.fallback.profileName]);
    }
    if (launch) {
      const again = async () => {
        await send(chosen.id, url.href, held.path);
        sent = true;
        await closeThisTab();
      };
      actions.push(button(t("routingTryAgain", [chosen.name]), "button--primary", again, { target: true }));
    }
    actions.push(button(here ?? t("routingOpenHereAnyway"), "button--secondary", () => openHere(url, null, false)));
  } else if (held.why === "agent") {
    // An engine an agent drives starts no other profile (NulavioRouting refuseInAgentEngine): "try again" would only
    // fail again, so the page offers what can be done here.
    document.getElementById("explain").textContent = t("routingBlockedAgent", [host]);
    actions.push(button(here ?? t("routingOpenHereAnyway"), "button--secondary", () => openHere(url, null, false)));
  } else {
    const why = held.why;
    const name = target?.name ?? null; // the profile the link was held for, or none
    missing.explain = t("routingBlockedMissing", [host]);
    missing.why = Boolean(rule && target);
    document.getElementById("explain").textContent =
      why === "missing" || !name
        ? missing.explain
        : why === "launch"
          ? refusal
            ? `${t("routingBlockedRefused", [host, name])} ${refusal}`
            : t("routingBlockedLaunch", [host, name])
          : why === "locked"
            ? t("routingBlockedLocked", [host, name])
            : t("routingBlockedError", [host]);
    if (rule && name) {
      const again = () => openThere(url, rule, targetPath, false, name);
      actions.push(toTarget ?? button(t("routingTryAgain", [name]), "button--primary", again, { target: true }));
    }
    actions.push(button(here ?? t("routingOpenHereAnyway"), "button--secondary", () => openHere(url, null, false)));
  }
  const dontOpen = button(t("routingDontOpen"), "button--quiet", closeThisTab);
  dontOpen.dataset.close = "";
  actions.push(dontOpen);
  actions[0].setAttribute("aria-describedby", "explain");
  document.getElementById("actions").replaceChildren(...actions);
}

localize();
wireSettingsLinks(); // "Editar regras" is in the settings page (ADR 0011)
render()
  .catch(e => announce(errorText(e), "error"))
  .finally(() => {
    document.documentElement.dataset.ready = "true";
    document.querySelector("#actions button")?.focus();
  });
