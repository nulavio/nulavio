/* Nulavio Shell background (event page).

   Flow E: when a download that can run programs completes, open a Nulavio
   page explaining the risk, with "Show in folder" and "Delete" and no "Open".
   Profiles: keep the toolbar selector showing the current profile.
   Nothing is sent anywhere; nothing is stored. */

import { workspaceBarTexts } from "./lib/agent-texts.js";
import { t } from "./lib/i18n.js";
import { TOOLBAR_INK, drawProfileIcon } from "./lib/profile-icon.js";
import { isRiskyFilename } from "./lib/risky.js";
import { tabCloser } from "./lib/tab-closer.js";
import { temporaryStorageText } from "./lib/ui.js";
import { openFromLinkMenu } from "./lib/reach.js";

// This is an event page: without a listener here it would not start with the browser after the
// first run, and the work below (profile icon, AI requests, temporary bar) would wait for an event.
browser.runtime.onStartup.addListener(() => {});

// -- A Shell page's Close or Cancel (lib/tabs.js): one place decides, one close at a time per window (#741) --
// Only a Shell page in a tab of its own may ask, and only for that tab: not a popup or the sidebar (no tab),
// a frame, or anything that is not this extension's page, and only while that tab still shows the page that
// asked. The answer is true once the tab was removed.

const closeTab = tabCloser(browser.tabs);

browser.runtime.onMessage.addListener((message, sender) => {
  if (message?.type !== "close-own-tab") {
    return undefined; // another listener's message
  }
  const page = sender.id === browser.runtime.id && String(sender.url ?? "").startsWith(browser.runtime.getURL(""));
  if (!page || !sender.tab || sender.frameId) {
    return Promise.reject(new Error("only a Shell page can close its own tab"));
  }
  return closeTab(sender.tab.id, sender.url); // only while the tab still shows the page that asked
});

async function windowFor(incognito) {
  // Keep private downloads in private windows and vice versa.
  const windows = await browser.windows.getAll({ windowTypes: ["normal"] });
  const matching = windows.filter(w => w.incognito === incognito);
  return (matching.find(w => w.focused) || matching[0] || null)?.id ?? null;
}

browser.downloads.onChanged.addListener(async delta => {
  if (delta.state?.current !== "complete") {
    return;
  }
  const [item] = await browser.downloads.search({ id: delta.id });
  if (!item || !isRiskyFilename(item.filename)) {
    return;
  }
  const windowId = await windowFor(Boolean(item.incognito));
  if (windowId === null) {
    return; // no window of the same kind: never move a private download into a normal window
  }
  await browser.tabs.create({
    windowId,
    active: true,
    url: browser.runtime.getURL(`warning/warning.html?id=${encodeURIComponent(item.id)}`),
  });
});

// -- Profile selector (Track B: the engine's profiles; absent in Track A) --

// The button is drawn in the toolbar's icon colour: the theme's, and the private chrome's (dark in
// both themes) in each private window. Redrawn when the theme changes. The scheme is the browser window's, read in the
// parent process and announced from there (nulavioPersonalise, on look-and-feel-changed): this page is windowless, and a
// desktop's own scheme change never reached its matchMedia, so the button kept the other scheme's ink (#368).
const darkTheme = matchMedia("(prefers-color-scheme: dark)");
let shownProfile = null;

async function toolbarDark() {
  const state = await browser.nulavioPersonalise?.state().catch(() => null);
  return state?.system?.dark ?? darkTheme.matches; // Track A has no experiments
}

async function setProfileIcon(profile) {
  shownProfile = profile;
  const ink = (await toolbarDark()) ? TOOLBAR_INK.dark : TOOLBAR_INK.light;
  await browser.action.setIcon({ imageData: drawProfileIcon(profile, { ink }) });
  const windows = await browser.windows.getAll({ windowTypes: ["normal"] }).catch(() => []);
  for (const win of windows.filter(w => w.incognito)) {
    await browser.action.setIcon({ windowId: win.id, imageData: drawProfileIcon(profile, { ink: TOOLBAR_INK.private }) }).catch(() => {});
  }
}

async function showCurrentProfile() {
  const state = await browser.nulavioProfiles.list();
  if (state.reason === "temporary") {
    await setProfileIcon({ name: t("profilesTemporaryShort"), temporary: true });
    await browser.action.setTitle({ title: t("profilesTemporaryButton") });
    await browser.nulavioProfiles.markTemporary(`${t("profilesTemporaryBar")} ${temporaryStorageText(state.temporary)}`);
    return;
  }
  const current = state.profiles.find(p => p.isCurrent);
  if (!state.available || !current) {
    await browser.action.setTitle({ title: t("profilesButton") });
    return;
  }
  await setProfileIcon(current);
  // The menu's key as the engine has it now (UX6: it can be changed in Settings > Atalhos).
  const command = (await browser.commands?.getAll?.().catch(() => []))?.find(c => c.name === "_execute_action");
  await browser.action.setTitle({
    title: command?.shortcut ? t("profilesButtonNamedKey", [current.name, command.shortcut]) : t("profilesButtonNamed", [current.name]),
  });
}

if (browser.nulavioProfiles && browser.action) {
  browser.nulavioProfiles.onChanged.addListener(() => showCurrentProfile().catch(console.error));
  showCurrentProfile().catch(console.error);
  browser.commands?.onChanged?.addListener(() => showCurrentProfile().catch(console.error));
  // commands.reset() fires no onChanged in Firefox 159: Settings > Atalhos says when it restored a key.
  browser.runtime.onMessage.addListener(message => {
    if (message?.type === "commands-reset") {
      showCurrentProfile().catch(console.error);
    }
  });
  const redraw = () => shownProfile && setProfileIcon(shownProfile).catch(console.error);
  darkTheme.addEventListener("change", redraw);
  browser.nulavioPersonalise?.onChanged.addListener(redraw);
  browser.windows.onCreated.addListener(win => {
    if (win.incognito && shownProfile) {
      browser.action.setIcon({ windowId: win.id, imageData: drawProfileIcon(shownProfile, { ink: TOOLBAR_INK.private }) }).catch(() => {});
    }
  });
}

// -- "Open link in profile": the user's explicit choice from a link's menu --
// Only web links; never offered in private windows (private browsing never
// switches profile). window-band.css hides the item per window before the first paint.
// The link goes with the routed flag, so no rule moves it again.

const LINK_MENU = "nulavio-open-link-in";
let menuBuild = null;
let linkHidden = false; // hidden for the private window whose menu is open, until that menu closes

// Each item names its profile by id and directory in its own id (`<menu>:<id>:<encoded directory>`), and a click sends
// to that id only with that directory: a new profile that got a listed one's id since is not sent the link, nor offered
// its unlock page (#1105). Nothing about the items is kept here: this is an event page, and the engine keeps the menu
// (on disk) while it is suspended, so a click can wake a fresh page that never built it (#1130 check).
const LINK_ITEM = /^nulavio-open-link-in:(\d+):([^:]+)$/;
const linkItemId = profile => `${LINK_MENU}:${profile.id}:${encodeURIComponent(profile.path)}`;

/** The profile a link-menu item names, or null for anything else (an item named another way, by an older Shell). */
function linkItemProfile(id) {
  const named = LINK_ITEM.exec(id);
  try {
    const path = named && decodeURIComponent(named[2]);
    return path?.startsWith("/") ? { id: Number(named[1]), path } : null;
  } catch {
    return null; // not one this page encoded
  }
}

async function buildLinkMenu() {
  // Read first, then replaced at once: every wake of this page builds the menu again, and one opened while the profiles
  // were read, after the removal, had no item.
  const state = await browser.nulavioProfiles.list();
  await browser.menus.remove(LINK_MENU).catch(() => {}); // only this menu: others (send link) stay
  // Every listed profile has a directory; one without could not be named by it, so it is not offered.
  const others = state.available ? state.profiles.filter(p => !p.isCurrent && p.id !== null && p.path) : [];
  if (!others.length) {
    return;
  }
  const scope = { contexts: ["link"], targetUrlPatterns: ["http://*/*", "https://*/*"] };
  browser.menus.create({ id: LINK_MENU, title: t("menuOpenLinkIn"), ...scope });
  for (const profile of others) {
    browser.menus.create({ id: linkItemId(profile), parentId: LINK_MENU, title: profile.name, ...scope });
  }
}

// One build at a time, in order, as the web-services menu draws (#443): a build that waited in list() while the
// profiles changed would otherwise add the items of that earlier list beside the next build's (#1130 check).
let linkMenuBuilding = (async () => {})();
function rebuildLinkMenu() {
  clearTimeout(menuBuild);
  menuBuild = setTimeout(() => {
    linkMenuBuilding = linkMenuBuilding.then(buildLinkMenu).catch(console.error);
  }, 100);
}

if (browser.nulavioProfiles && browser.nulavioRouting && browser.menus) {
  browser.menus.onClicked.addListener((info, tab) => {
    const id = String(info.menuItemId);
    if (!id.startsWith(`${LINK_MENU}:`) || tab?.incognito) {
      return;
    }
    const chosen = linkItemProfile(id);
    if (!chosen) {
      return; // never by id alone: its profile may since be another (#1105)
    }
    // Through routing's openIn, as the held-link pages send (#1040), with the item's directory (#1105); a locked profile
    // gets its unlock page, and any other refusal (one for a profile gone, or whose id now names another, too) is shown
    // in this tab's window (#1067).
    openFromLinkMenu(chosen.id, info.linkUrl, tab?.id, chosen.path).catch(console.error);
  });
  // The sheet only hides the item: the engine still builds it, so it still puts the Shell's items under a "Nulavio"
  // submenu when another of them applies (a link inside a selection) and keeps a separator for it (#1487 review). In
  // a private window the menu is built again without it. Visibility is the same in every window, so it comes back as
  // that menu closes, before any other window's menu is built: never on another window's onShown, which would be
  // after that menu's first frame (#1488).
  browser.menus.onShown.addListener(async (info, tab) => {
    if (!tab?.incognito || !info.contexts.includes("link")) {
      return;
    }
    linkHidden = true;
    if (await browser.menus.update(LINK_MENU, { visible: false }).then(() => true, () => false)) {
      browser.menus.refresh();
    }
  });
  browser.menus.onHidden.addListener(() => {
    if (linkHidden) {
      linkHidden = false;
      browser.menus.update(LINK_MENU, { visible: true }).catch(() => {});
    }
  });
  browser.nulavioProfiles.onChanged.addListener(rebuildLinkMenu);
  rebuildLinkMenu();
}

// -- AI & Automation: permission requests from agents, and the AI Workspace mark --
// In the user's windows, requests from the AI Bridge open a request page. In a
// window an agent drives (its AI Workspace, or one of the user's profiles) none
// are shown; a bar that cannot be closed says who drives it, at which level and
// where, with "Parar agente".

async function setUpAI() {
  const agent = await browser.nulavioAI.workspaceAgent();
  if (!agent) {
    await browser.nulavioAI.watch();
    return;
  }
  const { agents } = await browser.nulavioAI.overview().catch(() => ({ agents: [] }));
  const record = agents.find(a => a.id === agent);
  const target = await browser.nulavioAI.workspaceTarget();
  await browser.nulavioAI.markWorkspace(workspaceBarTexts(record?.name ?? agent, record?.autonomy, target));
}

if (browser.nulavioAI) {
  setUpAI().catch(console.error);
}

// -- Nulavio Assistant: "Perguntar ao assistente" on a selection, and its shortcut (UX5-G) --
// Both only put something in the panel of that window (the selection as an item, or the focus on
// the question) and open it; nothing is sent until Send. Never in private windows: there the item
// is hidden by the window's own sheet (window-band.css, #138) before the menu is drawn, and a click
// that still reached it does nothing; its visibility is never changed here, since that would change
// it in every window and only after the menu was on screen. None of it is offered where an agent
// drives the browser (its AI Workspace). The label never repeats the selection itself. The listeners
// are added at once, so the event page wakes for them.

const ASK_MENU = "nulavio-ask-selection";

if (browser.nulavioAI && browser.menus) {
  browser.nulavioAI
    .workspaceAgent()
    .then(agent => {
      if (!agent) {
        browser.menus.create({ id: ASK_MENU, title: t("menuAskSelection"), contexts: ["selection"] }, () => void browser.runtime.lastError);
      }
    })
    .catch(console.error);
  browser.menus.onClicked.addListener((info, tab) => {
    if (info.menuItemId === ASK_MENU && tab && !tab.incognito) {
      const offer = { kind: "selection", pageUrl: info.pageUrl ?? "", frameUrl: info.frameUrl ?? "", text: info.selectionText ?? "" };
      browser.nulavioAI.assistantOffer(offer, tab.id).catch(console.error);
    }
  });
}

if (browser.nulavioAI && browser.commands) {
  browser.commands.onCommand.addListener(async (command, tab) => {
    if (command !== "open-assistant") {
      return;
    }
    const target = tab ?? (await browser.tabs.query({ active: true, currentWindow: true }))[0];
    if (target && !target.incognito) {
      browser.nulavioAI.assistantOffer({ kind: "composer" }, target.id).catch(console.error);
    }
  });
}

// -- Nulavio keys (UX6, D-UX23) ---------------------------------------------
// Ctrl+Alt+F toggles the Foco layout (and back to the preset it came from). Ctrl+Alt+B only opens
// the profile menu, which shows the same "Bloquear agora" confirmation as its button (Cancel
// focused); nothing here locks a profile or changes a protection itself. Both can be remapped in the
// engine's extension shortcuts view (Settings > Atalhos).

let lockAsked = 0; // when Ctrl+Alt+B was pressed; the menu takes it once, within a few seconds

if (browser.commands) {
  browser.commands.onCommand.addListener(async (command, tab) => {
    if (command === "toggle-focus" && browser.nulavioLayout?.toggleFocus) {
      const target = tab ?? (await browser.tabs.query({ active: true, currentWindow: true }))[0];
      if (target) {
        browser.nulavioLayout.toggleFocus(target.id).catch(() => {}); // announced in the window
      }
    } else if (command === "toggle-immersive" && browser.nulavioLayout?.setImmersive) {
      // Ctrl+Alt+I: Immersive on or off (ADR 0009). The window decides where it applies; the toolbar is
      // always back for a prompt, and stays wherever the band cannot name the page.
      const target = tab ?? (await browser.tabs.query({ active: true, currentWindow: true }))[0];
      browser.nulavioLayout.setImmersive(null, target?.id ?? null).catch(() => {}); // announced in the window
    } else if (command === "copy-link-to-highlight" && browser.nulavioLayout?.copyLinkToHighlight) {
      // #157: the engine's "Copy Link to Highlight", for the selection of the tab the key was pressed in.
      const target = tab ?? (await browser.tabs.query({ active: true, currentWindow: true }))[0];
      if (target) {
        browser.nulavioLayout.copyLinkToHighlight(target.id).catch(() => {}); // announced in the window
      }
    } else if (command === "open-actions" && browser.nulavioLayout?.openActions) {
      // #321: Ctrl+Alt+P opens the address bar in its actions mode (">"), where Nulavio's actions are listed.
      const target = tab ?? (await browser.tabs.query({ active: true, currentWindow: true }))[0];
      if (target) {
        browser.nulavioLayout.openActions(target.id).catch(console.error);
      }
    } else if (command === "lock-profile") {
      lockAsked = Date.now();
      browser.action.openPopup(tab ? { windowId: tab.windowId } : {}).catch(console.error);
    }
  });
  browser.runtime.onMessage.addListener((message, _sender, respond) => {
    if (message?.type === "take-lock-request") {
      respond(Date.now() - lockAsked < 5000);
      lockAsked = 0;
    }
  });
}

// -- "@ia" in the address bar (UX5-H, Q7): what follows only fills the assistant's question --
// Nothing is kept while typing, and Enter only opens the panel of that window with the text in the
// question; Send stays the person's. Search suggestions never get it: the engine skips them for text
// that starts with "@" and names no search engine (bug 1551049; tests/integration/test_search.py 05b
// checks it). In a private window the text is dropped.

if (browser.nulavioAI && browser.omnibox) {
  browser.omnibox.setDefaultSuggestion({ description: t("omniboxDefault") });
  browser.omnibox.onInputEntered.addListener(async text => {
    const [tab] = await browser.tabs.query({ active: true, currentWindow: true });
    if (!tab || tab.incognito || (await browser.nulavioAI.workspaceAgent())) {
      return;
    }
    browser.nulavioAI.assistantOffer({ kind: "draft", text: String(text).slice(0, 8000) }, tab.id).catch(console.error);
  });
}

// -- Web services on a click: translation (#156) -------------------------------
// One item per service and use, named after the service ("Traduzir seleção com DeepL"), only for services the
// person added in Settings. Each time a menu opens, the module says whether an item may be used there: hidden in a
// private window unless the person allowed it, and shown but unusable, with the reason in its words, for an address
// a service should not fetch (this computer, a local network, not a web page). The click opens the service's
// address in a new tab; nothing is sent before it. The listeners are added at once, so the event page wakes for them.
//
// This is an event page: the engine suspends it when idle and keeps its menu items meanwhile (on disk, across restarts
// too), then wakes a fresh page for a click or a menu shown (#1145). So nothing a click needs is kept here: an item's
// id is a digest of its service and use (the module's own item id), the click finds the item of the person's list now
// with that digest, and the module opens it only while the service is in the list. A drawing first removes every web-services item the engine holds,
// the ones an earlier page drew included, so no item of a list that changed meanwhile is left with its old label.

const SERVICE_MENU = "nulavio-svc-";
const serviceItems = new Map(); // menu id -> the module's item, for the menus shown while this page lives
const serviceStates = new Map(); // menu id -> what the item shows now ({visible, enabled, title})
let serviceDrawn = false; // the items were removed or made again since a menu was last shown

/** An item's menu id: the SHA-256 of the module's item id, in hex. The engine keeps menu ids on disk, a removed
 * service's too until the next drawing, so they carry no service's address (a LibreTranslate instance's path). The
 * digest is of the id as JSON text: a custom name is kept as saved (its identity), and JSON escapes a lone surrogate,
 * which TextEncoder would turn into U+FFFD, the same bytes as another name's. */
async function serviceMenuId(itemId) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(itemId)));
  return SERVICE_MENU + [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, "0")).join("");
}

/** The module's item id a menu id names in the person's list now, or null: another menu's id, one an older Shell
 * named, or a service removed since. */
async function serviceItemId(menuId) {
  const id = String(menuId);
  if (!id.startsWith(SERVICE_MENU)) {
    return null;
  }
  for (const item of await browser.nulavioServices.menu()) {
    if ((await serviceMenuId(item.id)) === id) {
      return item.id;
    }
  }
  return null;
}

function serviceTitle(item, reason = null) {
  const key = { "translate-selection": "menuTranslateSelection", "translate-page": "menuTranslatePage" }[item.use];
  const title = t(key, item.name);
  return reason ? t("menuServiceRefused", [title, t(`menuServiceReason_${reason.replaceAll("-", "_")}`)]) : title;
}

async function drawServiceMenus() {
  const items = await browser.nulavioServices.menu();
  // What the engine holds, not only what this page drew: an earlier page's items, of a list that may have changed.
  const held = await browser.nulavioServices.heldMenuIds().catch(() => null);
  const before = new Set([...(held ?? []), ...serviceItems.keys()]);
  for (const id of before) {
    await browser.menus.remove(id).catch(() => {});
  }
  serviceItems.clear();
  serviceStates.clear();
  for (const item of items) {
    const id = await serviceMenuId(item.id);
    serviceItems.set(id, item);
    serviceStates.set(id, { visible: true, enabled: true, title: serviceTitle(item) });
    // Each one made before the next drawing asks the engine what it holds.
    await new Promise(made => {
      browser.menus.create({ id, title: serviceTitle(item), contexts: item.contexts }, () => made(void browser.runtime.lastError));
    });
  }
  // The next menu is drawn again only if this drawing changed what it may show: an item removed or made, or the
  // engine's record unread. A drawing with no service at all leaves an open menu (the assistant's item in it) alone.
  serviceDrawn ||= held === null || before.size > 0 || items.length > 0;
}

// One drawing at a time, in order (#443): several settings changed together (a choice and its clean-up) must not leave
// two drawings' items side by side.
let serviceDrawing = (async () => {})();
let serviceRedraw = null;
function redrawServiceMenus() {
  // Settings changed together arrive as several events: one drawing for all of them (as rebuildLinkMenu does).
  clearTimeout(serviceRedraw);
  serviceRedraw = setTimeout(() => {
    serviceDrawing = serviceDrawing.then(drawServiceMenus).catch(console.error);
  }, 100);
}

async function updateShownServices(info, tab) {
  // Every item this menu's contexts call for, not only the ones the engine drew: an item hidden in a private
  // window is not drawn anywhere until it is made visible again here.
  const shown = [...serviceItems.keys()].filter(id => serviceItems.get(id).contexts.some(context => info.contexts.includes(context)));
  // Items made again since the last menu shown (a woken page's, or a changed list's): this menu may show the ones
  // before (removed since, or an earlier page's state under the same id) and lack one added. It is drawn again, but
  // only if it calls for a service's item or shows one (menuIds: the items it was built with): a link's menu is left
  // alone, the Shell's own items in it under the pointer.
  const showsService = (info.menuIds ?? []).some(id => String(id).startsWith(SERVICE_MENU));
  let changed = serviceDrawn && (shown.length > 0 || showsService);
  serviceDrawn = false;
  // Otherwise only an item whose state changes is updated, and the menu drawn again only then: an open menu drawn
  // again replaces its items under the pointer.
  for (const id of tab ? shown : []) {
    const item = serviceItems.get(id);
    const target = info.pageUrl ?? "";
    const verdict = await browser.nulavioServices.check(item.id, target, tab.id).catch(() => ({ usable: false, reason: "not-found", hidden: true }));
    const next = { visible: !verdict.hidden, enabled: verdict.usable, title: serviceTitle(item, verdict.usable ? null : verdict.reason) };
    const now = serviceStates.get(id);
    if (now && now.visible === next.visible && now.enabled === next.enabled && now.title === next.title) {
      continue;
    }
    await browser.menus.update(id, next);
    serviceStates.set(id, next);
    changed = true;
  }
  if (changed) {
    browser.menus.refresh();
  }
}

if (browser.nulavioServices && browser.menus) {
  serviceDrawing = drawServiceMenus().catch(console.error);
  browser.nulavioServices.onChanged.addListener(redrawServiceMenus);
  browser.menus.onShown.addListener((info, tab) => {
    // In the drawings' queue: a page woken by this menu has drawn nothing yet (the items on screen are an earlier
    // page's, as it left them), and a drawing due while this menu's items are checked waits until they are.
    const update = serviceDrawing.then(() => updateShownServices(info, tab));
    serviceDrawing = update.catch(console.error);
    return update;
  });
  browser.menus.onClicked.addListener(async (info, tab) => {
    // The item names its service and use in the person's list now; the module opens it only while that service is
    // there (`check`).
    const itemId = tab ? await serviceItemId(info.menuItemId).catch(() => null) : null;
    if (!itemId) {
      return;
    }
    const target = info.pageUrl ?? "";
    browser.nulavioServices.open(itemId, { text: info.selectionText ?? "", target }, tab.id).catch(console.error);
  });
}
