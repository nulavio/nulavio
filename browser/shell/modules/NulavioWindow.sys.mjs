/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at http://mozilla.org/MPL/2.0/. */

/* Farol is privileged chrome, independent of the cosmetic Horizon preference.
   Native controls remain in their own toolbars. Only our area/widget is repaired
   after customization; no reset of the user's placements or preferences. */
const lazy = {};
ChromeUtils.defineESModuleGetters(lazy, {
  AboutNewTab: "resource:///modules/AboutNewTab.sys.mjs",
  ActionsProviderQuickActions: "moz-src:///browser/components/urlbar/ActionsProviderQuickActions.sys.mjs",
  CustomizableUI: "moz-src:///browser/components/customizableui/CustomizableUI.sys.mjs",
  ExtensionParent: "resource://gre/modules/ExtensionParent.sys.mjs",
  ExtensionSettingsStore: "resource://gre/modules/ExtensionSettingsStore.sys.mjs",
  NulavioAI: "resource://builtin-addons/nulavio-shell/modules/NulavioAI.sys.mjs",
  NulavioGuard: "resource://builtin-addons/nulavio-shell/modules/NulavioGuard.sys.mjs",
  NulavioLayout: "resource://builtin-addons/nulavio-shell/modules/NulavioLayout.sys.mjs",
  NulavioPrivacy: "resource://builtin-addons/nulavio-shell/modules/NulavioPrivacy.sys.mjs",
  AVATAR_GLYPHS: "resource://builtin-addons/nulavio-shell/modules/NulavioAvatars.sys.mjs",
  SPECIAL_GLYPHS: "resource://builtin-addons/nulavio-shell/modules/NulavioAvatars.sys.mjs",
  profileInitial: "resource://builtin-addons/nulavio-shell/modules/NulavioAvatars.sys.mjs",
  NulavioProfiles: "resource://builtin-addons/nulavio-shell/modules/NulavioProfiles.sys.mjs",
  NulavioRouting: "resource://builtin-addons/nulavio-shell/modules/NulavioRouting.sys.mjs",
  PrivateBrowsingUtils: "resource://gre/modules/PrivateBrowsingUtils.sys.mjs",
  SidebarManager: "moz-src:///browser/components/sidebar/SidebarManager.sys.mjs",
  profileLockState: "resource://builtin-addons/nulavio-shell/modules/NulavioVaultState.sys.mjs",
});
const sheets = Cc["@mozilla.org/content/style-sheet-service;1"].getService(Ci.nsIStyleSheetService);
const sidebarFocus = Services.io.newURI("resource://builtin-addons/nulavio-shell/shared/sidebar-focus.css");
const bandSheet = Services.io.newURI("resource://builtin-addons/nulavio-shell/shared/window-band.css");
// UX3F A2: the engine's internal pages (Settings, add-ons, home) in Nulavio's colours. Scoped by exact
// about: URLs inside the sheet, so web pages never see it.
const inContent = Services.io.newURI("resource://builtin-addons/nulavio-shell/shared/in-content.css");
const AREA = "nulavio-band";
// The engine calls NulavioWindow.prepareWindow(window) from this category for each new browser
// window, before CustomizableUI handles it (browser-init.js onDOMContentLoaded).
const EARLY_WINDOW = "browser-window-domcontentloaded-before-tabbrowser";
const EARLY_ENTRY = "resource://builtin-addons/nulavio-shell/modules/NulavioWindow.sys.mjs#band";
const WIDGET = "nulavio-band-widget";
const QUICK_ACTION = "nulavio-assistant"; // the address bar quick action (UX5-H)
// UX6 (D8): Nulavio's other quick actions after ">". None of them unlocks, resumes, grants or turns
// anything off (tests/unit/test_personalisation.py); lock and AI actions have their own places.
// #321 adds Immersive, a temporary window, the profile menu and Copy Link to Highlight, each what its key or button
// already does.
const QUICK_ACTIONS = Object.freeze([QUICK_ACTION, "nulavio-settings", "nulavio-focus", "nulavio-immersive",
  "nulavio-temporary", "nulavio-profiles", "nulavio-highlight"]);
const SHELL = "shell@nulavio.net";
const HTML = "http://www.w3.org/1999/xhtml";
// nulavio-ai-agent-files-changed: the driving agent's registry or the emergency stop changed (NulavioAI).
const TOPICS = ["browser-delayed-startup-finished", "nulavio-ai-window-changed", "nulavio-guard-changed",
  "nulavio-ai-agent-files-changed", "nulavio-ai-activity-changed", "nulavio-lateral-selected"];
// Fixed paths only. Query strings, fragments, titles and page text never name a trusted surface.
const SURFACES = Object.freeze({
  "/newtab/newtab.html": "newtabTitle",
  "/settings/settings.html": "settingsTitle",
  "/profiles/popup.html": "profilesButton",
  "/vault/unlock.html": "bandSurfaceUnlock",
  "/vault/create.html": "vaultCreateTitle",
  "/vault/phone.html": "bandSurfacePhone",
  "/vault/methods.html": "bandSurfaceMethods",
  "/guard/review.html": "bandSurfaceGuard",
  "/ai/request.html": "bandSurfacePermission",
  "/routing/ask.html": "bandSurfaceRouting",
  "/routing/blocked.html": "bandSurfaceRouting",
  "/warning/warning.html": "bandSurfaceDownload",
  "/passwords/lookalike.html": "bandSurfacePassword",
});
// UX3H A-1: ordinary Shell pages. Their name is on the tab, so in the navigation row
// (window-band.css) the band does not repeat it. Every other surface asks for trust
// and keeps its name in a full band row ([nv-named]).
const PLAIN_SURFACES = Object.freeze(new Set(["newtabTitle", "settingsTitle", "profilesButton"]));
// The engine's security panels, which open with no animation (#stillPanel): the site's trust panel (identity and
// protections in one since the engine's browser.urlbar.trustPanel.featureGate), the separate identity panel and shield
// it replaced (still in the engine, shown when that gate is off), the site's permissions, and a permission or other
// consent prompt.
const STILL_PANELS = Object.freeze(
  new Set(["trustpanel-popup", "identity-popup", "protections-popup", "permission-popup", "notification-popup"])
);
// ADR 0009: the toolbar and the tab list hide; the band stays and carries the origin.
const PREF_IMMERSIVE = "nulavio.layout.immersive";
// #1489: in Immersive with vertical tabs, expand-on-hover is paused without editing prefs so the
// edge reveals tab titles directly; the window's prior expansion state comes back on exit.
const PREF_SIDEBAR_VISIBILITY = "sidebar.visibility";
const PREF_SIDEBAR_VERTICAL = "sidebar.verticalTabs";
// #1198: a brush across the band gets no return interval. Someone who paused to use the toolbar
// can cross a strip of page and re-enter the controls directly, without visiting the band again.
const TOOLBAR_DWELL_MS = 160;
const TOOLBAR_RETURN_MS = 280;
// ADR 0009, decision 6 (#627): the devices besides capture whose in-use icon the engine draws in the identity box
// (browser-sitePermissionPanel.js, updateSharingIndicator): the keys of the browser's sharing state, and the icons.
const DEVICE_STATES = Object.freeze(["geo", "serial", "xr"]);
const DEVICE_ICONS = Object.freeze(["geo-sharing-icon", "serial-sharing-icon", "xr-sharing-icon"]);
// #821: the engine's capture icon in the identity box. Besides a capture of the selected tab, the engine draws it,
// marked paused, while a camera or microphone grace period of that tab lasts (hasMicCamGracePeriodsSolely): once a
// capture ends, the site may start it again without a prompt for privacy.webrtc.deviceGracePeriodTimeoutMs.
const CAPTURE_ICON = "webrtc-sharing-icon";
// ADR 0009, decision 4: how long a tab opened in the background keeps its part of the chrome in view.
const BACKGROUND_TAB_MS = 1500;
// The first run owns the window (ADR 0010): the same pref the new tab's sequence writes.
const PREF_FIRSTRUN = "nulavio.firstrun.done";
// #167: Immersive in the View menu, next to Full Screen, as the key and the switch in Settings turn it on and off.
const VIEW_MENU_ITEM = "nulavio-menu-immersive";
// #322 (D-UX17's option): the window's title without the page's, through the engine's own switches for it. They only
// ever hide: the switch writes false, and turning it off clears the false it wrote.
const PREF_HIDE_TITLE = "nulavio.window.hidePageTitle";
const TITLE_PREFS = Object.freeze(["privacy.exposeContentTitleInWindow", "privacy.exposeContentTitleInWindow.pbm"]);

function policy() {
  return WebExtensionPolicy.getByID(SHELL);
}

function t(key, subs = []) {
  return policy()?.extension?.localizeMessage(key, subs) || key;
}

function element(doc, tag, className = "") {
  const node = doc.createElementNS(HTML, tag);
  node.className = className;
  return node;
}

function button(doc, className, action) {
  const node = element(doc, "button", className);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}

// The band repaints on every refresh tick (1.5 s) in every window. In browser.xhtml a
// textContent write always replaces the text node (the document has mutation observers),
// which reconstructs frames, reflows the toolbox and fires accessibility events. So the
// band writes only what changed: the result is the same DOM, by construction.
const SVG = "http://www.w3.org/2000/svg";

/** The profile's solid glyph (NulavioAvatars) in the band's 16 px tile, redrawn only when it changes. */
function showGlyph(node, d) {
  if (node.firstElementChild?.dataset?.d === d) {
    return;
  }
  const doc = node.ownerDocument;
  const svg = doc.createElementNS(SVG, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "nv-band-glyph-avatar");
  svg.dataset.d = d;
  const path = doc.createElementNS(SVG, "path");
  path.setAttribute("d", d);
  path.setAttribute("fill", "currentColor");
  path.setAttribute("fill-rule", "evenodd");
  svg.append(path);
  node.replaceChildren(svg);
}

function setText(node, text) {
  if (node.textContent !== text) {
    node.textContent = text;
  }
}

function setAttr(node, name, value) {
  if (node.getAttribute(name) !== value) {
    node.setAttribute(name, value);
  }
}

function named(node, text) {
  setText(node, text);
  setAttr(node, "aria-label", text);
  setAttr(node, "title", text);
}

class WindowUI {
  #started = false;
  #windows = new Map();
  #sheets = new WeakMap(); // window → its band sheet: null (loaded by windowUtils) or the fallback <link>
  #unsubscribe = null;
  #profile = null;
  #profileUnavailable = false;
  #temporary = false;
  #protection = "unknown";
  #protectionUnavailable = false; // the last read failed (not "not read yet": the first frame stays neutral)
  #refreshing = null;
  #generation = 0;
  #timer = null;
  #agent = null;
  #agentRevision = 0;
  #agentUnavailable = false;
  #guardCount = 0;
  #connected = []; // agents connected through the bridge now (UX5-I2)
  #actionError = false;
  #startPageChecked = false;
  #read = false; // a refresh has read the profile's state once: until then a new row is left as built (#599)
  #restoreSidebarRemoval = null;
  #customizePanels = new WeakSet(); // #1579: the Customize panel documents listened to

  start() {
    if (this.#started) {
      return;
    }
    this.#started = true;
    this.#generation++;
    for (const uri of [sidebarFocus, inContent]) {
      if (!sheets.sheetRegistered(uri, sheets.AGENT_SHEET)) {
        sheets.loadAndRegisterSheet(uri, sheets.AGENT_SHEET);
      }
    }
    const cui = lazy.CustomizableUI;
    cui.registerArea(AREA, { type: cui.TYPE_TOOLBAR, defaultPlacements: [WIDGET], defaultCollapsed: false });
    // Review 2026-11-09 F2: CustomizableUI builds every registered toolbar area when a window's
    // DOM has loaded. Without the band's toolbar in it by then, its handler threw and skipped the
    // rest of its work (the vertical tab strip's setup) in every window after the first.
    Services.catMan.addCategoryEntry(EARLY_WINDOW, EARLY_ENTRY, "NulavioWindow.prepareWindow", false, true);
    cui.createWidget({
      id: WIDGET, type: "custom", defaultArea: AREA, removable: false, overflows: false,
      localized: false, label: "Nulavio", onBuild: doc => {
        // Gecko custom widgets accept a XUL node. An hbox is deliberately not a
        // draggable CustomizeMode toolbaritem: its stop/review buttons keep receiving input.
        const item = doc.createXULElement("hbox");
        item.id = WIDGET;
        const row = this.#build(doc);
        this.#paintBuilt(doc.defaultView, row);
        item.append(row);
        return item;
      },
    });
    cui.addListener(this);
    this.#addQuickAction();
    for (const topic of TOPICS) {
      Services.obs.addObserver(this, topic);
    }
    Services.prefs.addObserver(PREF_IMMERSIVE, this);
    Services.prefs.addObserver(PREF_FIRSTRUN, this);
    Services.prefs.addObserver(PREF_HIDE_TITLE, this);
    Services.prefs.addObserver(PREF_SIDEBAR_VISIBILITY, this);
    Services.prefs.addObserver(PREF_SIDEBAR_VERTICAL, this);
    this.#pageTitle(false);
    this.#unsubscribe = lazy.NulavioProfiles.subscribe(() => this.refresh());
    for (const win of Services.wm.getEnumerator("navigator:browser")) {
      if (win.gBrowserInit?.delayedStartupFinished) {
        this.#attach(win);
      }
    }
    this.#confirmOwnNewTab();
    this.#timer = Cc["@mozilla.org/timer;1"].createInstance(Ci.nsITimer);
    this.#timer.initWithCallback(() => this.refresh(), 1500, Ci.nsITimer.TYPE_REPEATING_SLACK);
    this.refresh();
  }

  observe(win, topic, data) {
    if (topic === "nulavio-lateral-selected") {
      this.#forgetSavedLauncher(this.#windows.get(win));
      return;
    }
    if (topic === "nsPref:changed" && data === PREF_HIDE_TITLE) {
      this.#pageTitle(true);
      return;
    }
    if (topic === "nsPref:changed" && (data === PREF_SIDEBAR_VISIBILITY || data === PREF_SIDEBAR_VERTICAL)) {
      const vertical = Services.prefs.getBoolPref(PREF_SIDEBAR_VERTICAL, false);
      const visibility = Services.prefs.getStringPref(PREF_SIDEBAR_VISIBILITY, "");
      for (const window of this.#windows.keys()) {
        const state = this.#windows.get(window);
        if (state?.savedLauncher && (!vertical || visibility !== state.savedLauncher.visibility)) {
          this.#forgetSavedLauncher(state);
        }
        this.#syncImmersiveLauncher(window);
      }
      return;
    }
    if (topic === "nsPref:changed") {
      for (const window of this.#windows.keys()) {
        this.#header(window);
        this.#paint(window);
      }
      return;
    }
    if (topic === "browser-delayed-startup-finished") {
      this.#attach(win);
    } else if (topic === "nulavio-ai-activity-changed") {
      // The assistant's task shows in every normal window (Q10); memory only: nothing is read or started.
      for (const window of this.#windows.keys()) {
        this.#paint(window);
        this.#panelCardHold(window);
      }
    } else {
      if (topic === "nulavio-ai-window-changed") {
        this.#agentRevision++;
        const warning = lazy.NulavioAI.windowWarning();
        if (warning) {
          this.#agent = this.#agent?.id === warning.id
            ? { ...this.#agent, ...warning }
            : { ...warning, name: warning.id, autonomy: null };
          for (const window of this.#windows.keys()) {
            this.#paint(window);
          }
        }
      }
      if (topic === "nulavio-ai-agent-files-changed") {
        // A refresh already under way may have read the agent's state before the change.
        this.refresh().finally(() => this.refresh());
        return;
      }
      this.refresh();
    }
  }

  /**
   * #322: with "Esconder o título da página na barra da janela" on, the engine leaves the page's title out of the
   * window's title in every window of this profile, private ones too (its exposeContentTitleInWindow switches): the
   * title bar, the taskbar, Alt+Tab and screen-sharing pickers read the brand, and the profile's name when there is
   * more than one profile. Turned off (`changed`), a false in either engine switch is cleared, so page titles come back
   * (also when that false had been set by hand in about:config: the switch is the one place that says what is hidden);
   * a value an administrator locked is never written. Every window's title is redrawn at once.
   */
  #pageTitle(changed) {
    const hide = Services.prefs.getBoolPref(PREF_HIDE_TITLE, false);
    for (const titlePref of TITLE_PREFS) {
      if (Services.prefs.prefIsLocked(titlePref)) {
        continue;
      }
      if (hide) {
        Services.prefs.setBoolPref(titlePref, false);
      } else if (changed && Services.prefs.prefHasUserValue(titlePref) && !Services.prefs.getBoolPref(titlePref, true)) {
        Services.prefs.clearUserPref(titlePref);
      }
    }
    for (const win of Services.wm.getEnumerator("navigator:browser")) {
      win.gBrowser?.updateTitlebar?.();
    }
  }

  #open(win, path) {
    const url = policy()?.getURL(path);
    if (url && !win.closed) {
      win.openTrustedLinkIn(url, "tab", { inBackground: false });
    }
  }

  /** The settings page at the pane that holds `section` ("profiles", "routing"), in this window (ADR 0011). */
  #settings(win, section) {
    try {
      ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioSettings.sys.mjs").NulavioSettings.openFor(win, section);
    } catch (e) {
      console.error(e);
    }
  }

  #profiles(win) {
    const action = lazy.ExtensionParent.apiManager.global.browserActionFor?.(policy()?.extension);
    const placement = lazy.CustomizableUI.getPlacementOfWidget("shell_nulavio_net-browser-action");
    if (action && placement && action.widget.forWindow(win).node) {
      action.triggerAction(win); // existing selector, including activeTab, keyboard and locked-profile routing
    } else {
      // A user can remove the original action without removing identity/safety.
      // Reuse the real selector as a Shell tab; never restore their customization.
      this.#open(win, "profiles/popup.html");
    }
  }

  #build(doc, compact = false) {
    const win = doc.defaultView;
    const row = element(doc, "div", "nv-band-row");
    row.setAttribute("role", "group");
    row.setAttribute("aria-label", t("bandLabel"));
    if (compact) {
      row.id = "nulavio-fullscreen-notice";
    }
    const identity = button(doc, "nv-band-identity", () => this.#profiles(win));
    identity.append(element(doc, "span", "nv-band-flag"), element(doc, "span", "nv-band-name"));
    const protection = button(doc, "nv-band-protection", () => this.#settings(win, "profiles"));
    // D-UX19: next to the profile, while this tab shows a site one of the group's rules sent here.
    const route = button(doc, "nv-band-route", () => this.#settings(win, "routing"));
    route.hidden = true;
    const header = element(doc, "span", "nv-band-header");
    // ADR 0009: the site of this tab, from the engine's own state, shown while the address bar is
    // out of view (Immersive). Pressing it brings the address bar back with the keyboard in it.
    const origin = button(doc, "nv-band-origin", () => win.document.getElementById("Browser:OpenLocation")?.doCommand());
    origin.append(element(doc, "span", "nv-band-origin-state"), element(doc, "span", "nv-band-origin-sub"), element(doc, "span", "nv-band-origin-host"));
    origin.hidden = true;
    row.append(identity, protection, route, header, origin);
    const seals = element(doc, "div", "nv-band-seals");
    for (const kind of ["temporary", "private", "agent", "status", "activity"]) {
      const seal = element(doc, "span", `nv-band-seal nv-band-${kind}`);
      seal.hidden = true;
      seals.append(seal);
    }
    const guard = button(doc, "nv-band-seal nv-band-guard", () => this.#open(win, "guard/review.html"));
    // UX5-I2: an agent connected through the bridge, acting in its own AI Workspace (Settings say more).
    const connected = button(doc, "nv-band-seal nv-band-connected", () => this.#open(win, "settings/settings.html#ai"));
    const pause = button(doc, "nv-band-pause", () => this.#agentAction("pause"));
    const stop = button(doc, "nv-band-stop", () => this.#agentAction("stop"));
    // UX5-I (Q10): the assistant's task in this window. These only tighten; resuming stays in Settings.
    const taskStop = button(doc, "nv-band-task-stop", () => lazy.NulavioAI.assistantStopTask(win));
    const assistantPause = button(doc, "nv-band-assistant-pause", () => lazy.NulavioAI.pauseAssistant().catch(console.error));
    for (const control of [guard, connected, pause, stop, taskStop, assistantPause]) {
      control.hidden = true;
    }
    seals.append(guard, connected, pause, stop, taskStop, assistantPause);
    row.append(seals);
    if (!compact) {
      // ADR 0009, decision 7: the pin, for touch and for anyone who cannot hover. Shown only in Immersive
      // (window-band.css); pressed, the toolbar and the tab list stay in view until it is pressed again.
      const pin = button(doc, "nv-band-pin", event => this.#togglePin(win, event.currentTarget));
      pin.setAttribute("aria-pressed", "false");
      pin.setAttribute("aria-label", t("bandPin"));
      pin.title = t("bandPin");
      row.append(pin);
    }
    return row;
  }

  async #agentAction(action) {
    try {
      if (action === "stop") {
        await lazy.NulavioAI.setStopped(true); // GLOBAL: the accessible and visible label says so
      } else if (this.#agent) {
        await lazy.NulavioAI.change(this.#agent.id, "pause", { paused: true });
      }
      this.#actionError = false;
    } catch (e) {
      this.#actionError = true;
      console.error(e);
    }
    await this.refresh();
  }

  // CSS filters the native radio group, but cannot change this default getter.
  // Override only the editor instance. Explicit/restored colours remain native.
  #groupPalette(win) {
    const editor = win.document.getElementById("tab-group-editor");
    if (!editor) {
      return () => {};
    }
    const own = Object.getOwnPropertyDescriptor(editor, "nextUnusedColor");
    const native = own?.get || Object.getOwnPropertyDescriptor(Object.getPrototypeOf(editor), "nextUnusedColor").get;
    const reserved = ["orange", "purple", "red"];
    const contrast = win.matchMedia("(forced-colors), (prefers-contrast)");
    const filtered = () => Services.prefs.getBoolPref("nulavio.horizon.enabled", true)
      && !win.document.documentElement.hasAttribute("lwtheme") && !contrast.matches;
    const get = () => {
      if (!filtered()) {
        return native.call(editor);
      }
      const colors = editor.constructor.COLORS.filter(color => !reserved.includes(color));
      const used = new Set(win.gBrowser.getAllTabGroups().map(group => group.color));
      return colors.find(color => !used.has(color)) || colors[Math.floor(Math.random() * colors.length)];
    };
    Object.defineProperty(editor, "nextUnusedColor", { configurable: true, get });

    // Since Gecko 162 the native picker navigates by disabled state, even for
    // items hidden by CSS. Leave its checked legacy value and key handling alone.
    const disabled = new Set();
    const update = () => {
      const filter = filtered();
      for (const item of editor.querySelectorAll("moz-visual-picker-item")) {
        if (filter && reserved.includes(item.value) && !item.checked) {
          if (!item.disabled) {
            item.disabled = true;
            disabled.add(item);
          }
        } else if (disabled.delete(item)) {
          item.disabled = false;
        }
      }
    };
    const theme = new win.MutationObserver(update);
    let active = false;
    const opened = event => {
      if (active || event.target !== editor.panel || !editor.querySelector("moz-visual-picker-item")) return;
      active = true;
      update();
      theme.observe(win.document.documentElement, { attributes: true, attributeFilter: ["lwtheme"] });
      contrast.addEventListener("change", update);
      Services.prefs.addObserver("nulavio.horizon.enabled", update);
      editor.addEventListener("change", update);
    };
    const closed = event => {
      if (!active || (event && event.target !== editor.panel)) return;
      active = false;
      theme.disconnect();
      contrast.removeEventListener("change", update);
      Services.prefs.removeObserver("nulavio.horizon.enabled", update);
      editor.removeEventListener("change", update);
      for (const item of disabled) item.disabled = false;
      disabled.clear();
    };
    editor.addEventListener("popupshowing", opened);
    editor.addEventListener("popuphidden", closed);
    return () => {
      editor.removeEventListener("popupshowing", opened);
      editor.removeEventListener("popuphidden", closed);
      closed();
      if (Object.getOwnPropertyDescriptor(editor, "nextUnusedColor")?.get === get) {
        if (own) {
          Object.defineProperty(editor, "nextUnusedColor", own);
        } else {
          delete editor.nextUnusedColor;
        }
      }
    };
  }

  // ADR 0011: the Shell's pages are the browser's own interface (unlock, the Guard's review, the new tab), so
  // the address bar names them as it names the engine's internal pages ("Nulavio") instead of "Extensão
  // (Nulavio)", the engine's label with the add-on's name (#483). Only the identity label, its icon and what its panel calls the page change: the pages
  // stay unprivileged, the address stays, and every other extension keeps the engine's label. The Shell is
  // known by its id and by being shipped with the application, never by a name a page or an add-on can give.
  // Done here and not as an engine patch: it is what a built-in add-on can do (browser/patches/series).
  #ownPagesIdentity(win) {
    const handler = win.gIdentityHandler;
    const refresh = handler?._refreshIdentityIcons;
    const connection = handler?.getConnectionSecurityInformation;
    if (typeof refresh !== "function" || typeof connection !== "function") {
      return () => {}; // the engine changed shape: its own label stays
    }
    const own = () => {
      const policy = handler._pageExtensionPolicy;
      return policy?.id === SHELL && !!policy.extension?.isAppProvided;
    };
    const named = function () {
      refresh.call(this);
      if (!own()) {
        return;
      }
      const box = win.document.getElementById("identity-box");
      const label = win.document.getElementById("identity-icon-label");
      const brand = win.document.getElementById("bundle_brand")?.getString("brandShorterName");
      if (!box || !label || !brand) {
        return;
      }
      box.className = "chromeUI";
      label.setAttribute("value", brand);
      label.collapsed = false;
      win.document.getElementById("identity-icon")?.setAttribute("tooltiptext", "");
    };
    const said = function () {
      return own() ? "chrome" : connection.call(this);
    };
    handler._refreshIdentityIcons = named;
    handler.getConnectionSecurityInformation = said;
    handler.refreshIdentityBlock?.();
    return () => {
      if (handler._refreshIdentityIcons === named) {
        handler._refreshIdentityIcons = refresh;
      }
      if (handler.getConnectionSecurityInformation === said) {
        handler.getConnectionSecurityInformation = connection;
      }
      if (!win.closed) {
        handler.refreshIdentityBlock?.();
      }
    };
  }

  // #1490: in Firefox 161+, SidebarManager.onWidgetRemoved("sidebar-button") forces
  // sidebar.verticalTabs = false and calls closeAllSidebars() when sidebar-button leaves
  // every toolbar area (Bugzilla 1970015). In Immersive, vertical tabs are revealed by the
  // side edge, keyboard focus and the band's pin, so removing the redundant button keeps
  // them and marks Firefox's own introduced pref so a first-session removal survives restart.
  // Done here rather than as an engine patch (ADR 0009 decision 7; same pattern as #ownPagesIdentity).
  #keepVerticalTabsOnButtonRemoval() {
    let manager;
    try {
      manager = lazy.SidebarManager;
    } catch {
      return null;
    }
    const native = manager?.onWidgetRemoved;
    if (typeof native !== "function") {
      return null;
    }
    const own = Object.getOwnPropertyDescriptor(manager, "onWidgetRemoved");
    const guarded = async function (aWidgetId, ...rest) {
      if (aWidgetId === "sidebar-button" && Services.prefs.getBoolPref(PREF_IMMERSIVE, false)) {
        await Promise.resolve();
        if (!lazy.CustomizableUI.getPlacementOfWidget(aWidgetId)) {
          if (Services.prefs.getBoolPref(PREF_IMMERSIVE, false)) {
            if (!Services.prefs.prefIsLocked("browser.toolbarbuttons.introduced.sidebar-button")) {
              Services.prefs.setBoolPref("browser.toolbarbuttons.introduced.sidebar-button", true);
            }
            return;
          }
          return native.call(this, aWidgetId, ...rest);
        }
        return;
      }
      return native.call(this, aWidgetId, ...rest);
    };
    manager.onWidgetRemoved = guarded;
    return () => {
      if (manager.onWidgetRemoved === guarded) {
        if (own) {
          Object.defineProperty(manager, "onWidgetRemoved", own);
        } else {
          delete manager.onWidgetRemoved;
        }
      }
    };
  }

  /** For each new browser window, before CustomizableUI builds its toolbars: the band's toolbar. */
  prepareWindow(win) {
    const doc = win.document;
    if (this.#started && doc.documentElement.getAttribute("windowtype") === "navigator:browser" && !doc.getElementById(AREA)) {
      // The sheet before the toolbar, as in #attach: the band's first frame is its final one.
      this.#loadSheet(win);
      this.#insertToolbar(doc);
    }
  }

  /*
   * UX3H (QA M-2): load the band's sheet synchronously, before the band exists, so the band's
   * first frame is already its final one. A <link> loads asynchronously: on the first launch the
   * band showed for ~100 ms as a separate row (+54 px) before it joined the navigation row. The
   * <link> stays only as a fallback. Once per window: prepareWindow or #attach, whichever is first.
   */
  #loadSheet(win) {
    if (this.#sheets.has(win)) {
      return this.#sheets.get(win);
    }
    let sheet = null;
    try {
      win.windowUtils.loadSheetUsingURIString(bandSheet.spec, win.windowUtils.AUTHOR_SHEET);
    } catch (e) {
      console.error(e);
      sheet = element(win.document, "link");
      sheet.rel = "stylesheet";
      sheet.href = bandSheet.spec;
      win.document.head.append(sheet);
    }
    this.#sheets.set(win, sheet);
    return sheet;
  }

  #insertToolbar(doc) {
    const bar = doc.createXULElement("toolbar");
    bar.id = AREA;
    bar.setAttribute("customizable", "true");
    bar.setAttribute("mode", "icons");
    bar.setAttribute("defaultset", WIDGET);
    bar.setAttribute("toolbarname", "Nulavio");
    // Above both tab orientations; insertion leaves every native node in place.
    doc.getElementById("navigator-toolbox").insertBefore(bar, doc.getElementById("TabsToolbar"));
    return bar;
  }

  #attach(win) {
    if (!this.#started || this.#windows.has(win) || !win.gBrowser || win.closed) {
      return;
    }
    const doc = win.document;
    if (!this.#restoreSidebarRemoval) {
      this.#restoreSidebarRemoval = this.#keepVerticalTabsOnButtonRemoval();
    }
    const sheet = this.#loadSheet(win);
    // The toolbar is usually there already (prepareWindow); a window that was open before the
    // Shell started gets it now. Registering a toolbar CustomizableUI already built does nothing.
    const bar = doc.getElementById(AREA) ?? this.#insertToolbar(doc);
    lazy.CustomizableUI.registerToolbarNode(bar);
    const compact = this.#build(doc, true);
    const fullscreen = element(doc, "div");
    fullscreen.id = "nulavio-fullscreen";
    fullscreen.tabIndex = 0;
    fullscreen.setAttribute("role", "group");
    fullscreen.setAttribute("aria-label", t("bandLabel"));
    const line = element(doc, "div", "nv-fullscreen-line");
    line.setAttribute("aria-hidden", "true");
    for (const kind of ["normal", "temporary", "private", "agent", "guard", "activity"]) {
      const segment = element(doc, "span", `nv-fullscreen-${kind}`);
      segment.hidden = kind !== "normal";
      line.append(segment);
    }
    fullscreen.append(line, compact);
    doc.getElementById("browser").before(fullscreen);
    const header = () => {
      this.#noticeHold(win); // another tab, another page: its own notification bar, or none
      this.#header(win);
    };
    const progress = {
      onLocationChange: header,
      onSecurityChange: header,
      onStateChange: (_progress, _request, flags) => {
        if (flags & Ci.nsIWebProgressListener.STATE_START) {
          // Clear synchronously before a new principal commits. The current principal
          // is consulted again on location/stop; no async label can win a tab race.
          for (const node of this.#rows(win)) {
            named(node.querySelector(".nv-band-header"), "");
          }
          this.#windows.get(win)?.bar.removeAttribute("nv-named");
          this.#markOwnPagePending(win);
        } else if (flags & Ci.nsIWebProgressListener.STATE_STOP) {
          header();
        }
      },
      QueryInterface: ChromeUtils.generateQI(["nsIWebProgressListener", "nsISupportsWeakReference"]),
    };
    // ADR 0009: where the pointer brings the tab list back in Immersive (window-band.css).
    const edge = element(doc, "div");
    edge.id = "nulavio-immersive-edge";
    edge.setAttribute("aria-hidden", "true");
    doc.getElementById("browser").prepend(edge);
    // #346: where the pointer brings back the side panel when it sits on the other side of the page (#527), which
    // in Immersive leaves by its own edge as the tab list does by its.
    const panelEdge = element(doc, "div");
    panelEdge.id = "nulavio-immersive-panel-edge";
    panelEdge.setAttribute("aria-hidden", "true");
    edge.after(panelEdge);
    win.gBrowser.addProgressListener(progress);
    win.gBrowser.tabContainer.addEventListener("TabSelect", header);
    // ADR 0009: a panel or a menu anchored on the toolbar or on the tab list keeps it shown for its whole life.
    const popup = event => {
      this.#stillPanel(event);
      this.#popupHold(win, event);
    };
    for (const type of ["popupshowing", "popupshown", "popuphidden"]) {
      win.addEventListener(type, popup, true);
    }
    // ...and a device that starts or stops being shared in any tab is decided at once.
    const sharing = event => event.detail?.changed?.includes("sharing") && this.#applyImmersive(win);
    win.gBrowser.tabContainer.addEventListener("TabAttrModified", sharing);
    // ...and so is the engine's in-use icon for the location, a serial port or a VR device (#627). The engine marks
    // no tab for those: it sets the browser's sharing state and redraws these icons of the identity box, for the
    // selected tab only (gPermissionPanel.updateSharingIndicator), also when another tab is selected. The capture
    // icon too: the engine draws it for a grace period from the site's permissions, and marks no tab for it (#821).
    const deviceIcons = new win.MutationObserver(() => this.#applyImmersive(win));
    for (const id of [CAPTURE_ICON, ...DEVICE_ICONS]) {
      const icon = doc.getElementById(id);
      if (icon) {
        deviceIcons.observe(icon, { attributes: true, attributeFilter: ["sharing"] });
      }
    }
    // ...and a tab opened in the background is shown for a moment where it went (ADR 0009, decision 4).
    const opened = event => this.#backgroundTab(win, event.target);
    win.gBrowser.tabContainer.addEventListener("TabOpen", opened);
    // ...and a side panel just opened on the other side of the page is shown for a moment there, as a tab opened in
    // the background is (#346); on the same side, the tab list yields at once so the panel stays operable (#1489).
    const sidebarContainer = doc.getElementById("sidebar-container");
    const sidebarBox = doc.getElementById("sidebar-box");
    const panelShow = () => this.#yieldTabsForPanel(win);
    sidebarBox?.addEventListener("sidebar-show", panelShow);
    const panelShown = () => {
      this.#closeCustomizeOnSettings(win);
      this.#panelShown(win);
    };
    win.addEventListener("SidebarShown", panelShown);
    const edgeEnter = () => this.#clearTabsYield(win);
    edge.addEventListener("mouseenter", edgeEnter);
    const tabsTransitionEnd = event => {
      if (event.target === sidebarContainer && event.propertyName === "translate") {
        this.#maybeClearTabsYield(win);
      }
    };
    const tabsFocusIn = () => this.#onTabsFocusIn(win);
    const tabsMouseLeave = () => this.#maybeClearTabsYield(win);
    sidebarContainer?.addEventListener("transitionend", tabsTransitionEnd);
    sidebarContainer?.addEventListener("focusin", tabsFocusIn);
    sidebarContainer?.addEventListener("mouseleave", tabsMouseLeave);
    // #1489: pause native expand-on-hover and keep vertical tabs expanded while Immersive is active,
    // without touching user prefs; restore on exit, fullscreen, customize mode or block.
    const launcherObserver = new win.MutationObserver(() => this.#syncImmersiveLauncher(win));
    launcherObserver.observe(doc.documentElement, {
      attributes: true,
      attributeFilter: ["sidebar-expand-on-hover", "inFullscreen", "inDOMFullscreen", "customizing"],
    });
    if (sidebarContainer) {
      launcherObserver.observe(sidebarContainer, {
        attributes: true,
        attributeFilter: ["sidebar-launcher-expanded", "hidden"],
      });
    }
    win.SidebarController?.promiseInitialized?.then(() => this.#windows.has(win) && this.#syncImmersiveLauncher(win)).catch(() => {});
    // ...and the keyboard in that panel. The panel's page is a document of its own, so the chrome's :focus-within does
    // not see the keyboard there (window-band.css); the window root sees focus move in every document of the window.
    const panelFocus = () => win.setTimeout(() => this.#panelFocusHold(win), 0);
    for (const type of ["focus", "blur"]) {
      win.windowRoot.addEventListener(type, panelFocus, true);
    }
    // ...and the tab list's side or the panel's changing at once, not sliding across the window (#346).
    const sides = new win.MutationObserver(() => this.#sideChanged(win));
    sides.observe(doc.documentElement, { attributes: true, attributeFilter: ["sidebar-positionend", "nulavio-panel-opposite"] });
    // ...and a tab being dragged in it: the engine's drag session takes the hover away from the list, which left
    // under the pointer before the drop (#344).
    const drag = event => this.#dragHold(win, event);
    for (const type of ["dragstart", "dragend"]) {
      win.gBrowser.tabContainer.addEventListener(type, drag);
    }
    // ...as is a prompt that opens or closes on a tab (the engine's tab dialogs), once more after the event
    // because the dialog is still listed while "dialogclose" is dispatched.
    const dialog = () => {
      this.#applyImmersive(win);
      win.setTimeout(() => this.#windows.has(win) && this.#applyImmersive(win), 0);
    };
    for (const type of ["dialogopen", "dialogclose"]) {
      win.addEventListener(type, dialog, true);
    }
    // ...and a download that needs attention, which only marks its button.
    const downloads = new win.MutationObserver(() => this.#downloadHold(win));
    const downloadsButton = doc.getElementById("downloads-button");
    if (downloadsButton) {
      downloads.observe(downloadsButton, { attributes: true, attributeFilter: ["attention"] });
    }
    // ...and a notification bar: the engine's (a blocked pop-up, a page opened past a Safe Browsing warning, a
    // sign-in network) and Nulavio's own (the Guard's). They live in a toolbar of their own, which would go out
    // of view with the others.
    const notices = new win.MutationObserver(() => this.#noticeHold(win));
    const noticesBar = doc.getElementById("notifications-toolbar");
    if (noticesBar) {
      notices.observe(noticesBar, { childList: true, subtree: true });
    }
    // Reserve the actual toolbar height above the tab list, even while only the list is visible (#1198).
    const toolbarSize = () => {
      const bars = doc.querySelectorAll("#navigator-toolbox > toolbar:not(#nulavio-band)");
      const height = [...bars].reduce((sum, each) => sum + each.getBoundingClientRect().height, 0);
      doc.documentElement.style.setProperty("--nulavio-immersive-toolbar-size", `${Math.ceil(height)}px`);
    };
    const sizes = new win.ResizeObserver(entries => {
      toolbarSize();
      // The band's own row changed size: the site may fit now, or no longer (ADR 0009, decision 6).
      if (entries.some(entry => entry.target.id === "nulavio-band") && this.#windows.has(win)) {
        this.#applyImmersive(win);
      }
    });
    for (const each of doc.querySelectorAll("#navigator-toolbox > toolbar")) {
      sizes.observe(each);
    }
    // ADR 0009, #239: in Immersive the toolbar stays while the keyboard is in it. The engine leaves the focus in the
    // address bar after a click on something that takes none (the tab list, the band, an in-process page such as
    // Settings); with the mode off that changes nothing on screen, with it on the toolbar stayed over the page.
    // A click outside the toolbar, with nothing anchored on it open, gives the focus to the page instead, as a
    // click on a web page does. The window root also sees the clicks inside in-process pages.
    const outside = event => {
      const root = doc.documentElement;
      // Something anchored on the toolbar or the tab list keeps them, and the keyboard with them; the side panel's own
      // holds (#346) are about the panel only.
      const held = (root.getAttribute("nulavio-immersive-hold") ?? "").split(" ").some(part => part && part !== "panel");
      if (!event.isTrusted || event.button !== 0 || !root.hasAttribute("nulavio-immersive") || held) {
        return;
      }
      const toolbox = doc.getElementById("navigator-toolbox");
      const target = event.composedTarget ?? event.target;
      const inChrome = target?.ownerDocument === doc;
      if (inChrome && ((toolbox?.contains(target) && !bar.contains(target)) || target.closest?.("panel, menupopup"))) {
        return; // the toolbar itself, or a popup
      }
      if (inChrome && bar.contains(target) && target.closest?.("button, toolbarbutton, [role=button], a")) {
        return; // a control of the band: it decides where the keyboard goes
      }
      if (!toolbox?.matches(":focus-within")) {
        return;
      }
      // After the engine has handled the click (a tab it selects, a page it focuses), only if the keyboard is still there.
      win.setTimeout(() => {
        if (this.#windows.has(win) && toolbox.matches(":focus-within") && root.hasAttribute("nulavio-immersive")) {
          win.gBrowser.selectedBrowser.focus();
        }
      }, 0);
    };
    win.windowRoot.addEventListener("mousedown", outside, true);
    const unload = () => this.#detach(win);
    win.addEventListener("unload", unload, { once: true });
    const reveal = () => this.#showNotice(win);
    const pointer = event => {
      if (event.isTrusted && event.clientY <= 3) {
        reveal();
      }
    };
    fullscreen.addEventListener("focusin", reveal);
    fullscreen.addEventListener("focusout", reveal);
    win.addEventListener("mousemove", pointer, true);
    const screenObserver = new win.MutationObserver(reveal);
    screenObserver.observe(doc.documentElement, { attributes: true, attributeFilter: ["inFullscreen", "inDOMFullscreen"] });
    // ADR 0009: the band's origin follows the engine's identity verdict as soon as it changes.
    const identityObserver = new win.MutationObserver(header);
    const identityBox = doc.getElementById("identity-box");
    if (identityBox) {
      identityObserver.observe(identityBox, { attributes: true, attributeFilter: ["class"] });
    }
    const pointerReturn = this.#toolbarPointerReturn(win, bar.parentNode);
    const menuItem = this.#addViewMenuItem(win);
    this.#windows.set(win, { bar, compact, fullscreen, line, sheet, progress, header, unload, pointer, screenObserver, identityObserver, edge,
      popup, sharing, deviceIcons, opened, drag, dialog, downloads, notices, sizes, outside, pointerReturn, menuItem, panelEdge, panelShow, panelShown,
      panelFocus, sides, sidebarContainer, sidebarBox, edgeEnter, tabsTransitionEnd, tabsFocusIn, tabsMouseLeave, launcherObserver,
      savedLauncher: null, syncingLauncher: false, yieldingFocus: false, yieldTimer: null,
      holds: new Map(), on: false, named: false, noticeTimer: null, safety: null, restoreGroupPalette: this.#groupPalette(win),
      restoreIdentity: this.#ownPagesIdentity(win) });
    this.#downloadHold(win);
    this.#noticeHold(win);
    this.#paint(win);
    this.#unifyStartPage(win);
    this.#closeCustomizeOnSettings(win); // a Customize panel already open (restored, or shown before the Shell started)
  }

  #toolbarPointerReturn(win, toolbox) {
    let entered = null;
    let timer = null;
    const clear = () => {
      entered = null;
      win.clearTimeout(timer);
      toolbox.removeAttribute("nulavio-pointer-return");
    };
    const enter = event => {
      if (event.isTrusted && this.#windows.get(win)?.on) {
        entered = event.timeStamp;
      }
    };
    const leave = event => {
      if (!event.isTrusted || entered === null) {
        return;
      }
      const dwell = event.timeStamp - entered;
      clear();
      if (dwell >= TOOLBAR_DWELL_MS && this.#windows.get(win)?.on) {
        toolbox.setAttribute("nulavio-pointer-return", "");
        timer = win.setTimeout(() => toolbox.removeAttribute("nulavio-pointer-return"), TOOLBAR_RETURN_MS);
      }
    };
    toolbox.addEventListener("mouseenter", enter);
    toolbox.addEventListener("mouseleave", leave);
    return {
      activate() {
        // No mouseenter fires when the shortcut enables Immersive during an existing visit.
        entered = toolbox.matches(":hover") ? win.performance.now() : null;
      },
      clear,
      detach() {
        clear();
        toolbox.removeEventListener("mouseenter", enter);
        toolbox.removeEventListener("mouseleave", leave);
      },
    };
  }

  /**
   * #167: "Imersivo" in the View menu, a checkbox that reads the profile's switch each time the menu opens and turns
   * it on or off as Ctrl+Alt+I does (NulavioLayout.setImmersive: the same pref, the same announcement). Locked by an
   * administrator, it shows the state and cannot be changed. Returns what #detach needs to take it away.
   */
  #addViewMenuItem(win) {
    const doc = win.document;
    const popup = doc.getElementById("menu_viewPopup");
    if (!popup || doc.getElementById(VIEW_MENU_ITEM)) {
      return null;
    }
    const item = doc.createXULElement("menuitem");
    item.id = VIEW_MENU_ITEM;
    item.setAttribute("type", "checkbox");
    item.setAttribute("label", t("menuImmersive"));
    const say = key => win.A11yUtils?.announce({ raw: t(key) }).catch(() => {});
    item.addEventListener("command", () => {
      try {
        lazy.NulavioLayout.setImmersive(!lazy.NulavioLayout.immersive().on, say);
      } catch (e) {
        if (e?.code !== "layout-locked") {
          console.error(e); // locked: the reason was announced
        }
      }
    });
    const showing = event => {
      if (event.target !== popup) {
        return; // a submenu (Toolbars, Zoom, Page Style)
      }
      const { on, locked } = lazy.NulavioLayout.immersive();
      item.setAttribute("checked", String(on));
      item.toggleAttribute("disabled", locked);
    };
    popup.addEventListener("popupshowing", showing);
    // Full Screen is "fullScreenItem" on Linux (the enter/exit pair is macOS's).
    const fullScreen = [doc.getElementById("fullScreenItem"), doc.getElementById("enterFullScreenItem")].find(node => node?.parentNode === popup);
    popup.insertBefore(item, fullScreen ?? null);
    return { item, popup, showing };
  }

  // QA M-2 (UX3E; UX3F A3): the Shell's new tab is the browser's own, so the engine's "Your new tab has
  // changed" notice must not cover it. This records, for the Shell's id only, the same
  // confirmation the notice's "Keep changes" button writes (ExtensionControlledPopup,
  // type "newTabNotification"); the notice re-checks it before opening. Any other add-on
  // that takes over the new tab still gets the notice, and nothing else is affected.
  #confirmOwnNewTab() {
    const store = lazy.ExtensionSettingsStore;
    store.initialize().then(() => {
      if (this.#started && !store.getSetting("newTabNotification", SHELL)?.value) {
        return store.addSetting(SHELL, "newTabNotification", SHELL, true, () => false);
      }
      return null;
    }).catch(console.error);
  }

  // QA M-2 (UX3E; UX3F A3): one new tab. The session's first window, when it starts on the
  // engine's default home page, shows the Shell's new tab in that same tab, so the
  // first window of a new profile already offers the one-time choices, and startup
  // and Ctrl+T look the same. Only the first window, and only an untouched start:
  // a single tab, no history, the home page pref at its default, the Shell's page
  // still the new tab, a non-private window. Later windows (Ctrl+N), links from
  // other apps, session restore and a home page the person set are left alone,
  // and the address bar stays empty (the new tab is an initial page).
  #unifyStartPage(win) {
    if (this.#startPageChecked) {
      return;
    }
    this.#startPageChecked = true;
    const url = policy()?.getURL("newtab/newtab.html");
    if (!url || lazy.PrivateBrowsingUtils.isWindowPrivate(win)
        || Services.prefs.prefHasUserValue("browser.startup.homepage")) {
      return;
    }
    Promise.resolve(win.gBrowserInit?.uriToLoadPromise).then(uri => {
      const start = Array.isArray(uri) ? (uri.length === 1 ? uri[0] : null) : uri;
      const browser = win.gBrowser?.selectedBrowser;
      // UX3G N-4 (provisional): only new profiles; profiles from earlier builds keep about:home.
      if (start !== "about:home" || win.closed || !this.#windows.has(win) || win.gBrowser.tabs.length !== 1
          || !lazy.NulavioLayout.startsOnShellTab()
          || lazy.AboutNewTab.newTabURL !== url || browser.canGoBack || browser.canGoForward
          || !["about:home", "about:blank"].includes(browser.currentURI?.spec)) {
        return;
      }
      // Least privilege: the Shell page loads with the Shell's own principal, not the system's.
      const principal = policy()?.extension?.principal;
      if (!principal) {
        return;
      }
      browser.fixupAndLoadURIString(url, {
        triggeringPrincipal: principal,
        loadFlags: Ci.nsIWebNavigation.LOAD_FLAGS_REPLACE_HISTORY,
      });
    }).catch(console.error);
  }

  #showNotice(win) {
    const state = this.#windows.get(win);
    if (!state || !win.document.documentElement.matches("[inFullscreen], [inDOMFullscreen]")) {
      return;
    }
    win.clearTimeout(state.noticeTimer);
    state.fullscreen.setAttribute("notice", "");
    const hide = () => {
      // A keyboard user keeps the controls until focus leaves, without a moving target.
      if (!state.fullscreen.contains(win.document.activeElement)) {
        state.fullscreen.removeAttribute("notice");
      }
      state.noticeTimer = null;
    };
    state.noticeTimer = win.setTimeout(hide, 4000);
  }

  #rows(win) {
    return [win.document.getElementById(WIDGET)?.firstElementChild, this.#windows.get(win)?.compact].filter(Boolean);
  }

  #header(win) {
    let text = "";
    let trust = false;
    let stage = false;
    try {
      const browser = win.gBrowser.selectedBrowser;
      const global = browser.browsingContext.currentWindowGlobal;
      const principal = global?.documentPrincipal;
      if (!browser.webProgress.isLoadingDocument && principal?.addonPolicy?.id === SHELL) {
        const url = new URL(global.documentURI.spec);
        const key = SURFACES[url.pathname];
        if (key && url.protocol === "moz-extension:" && url.host === new URL(policy().getURL("")).host
            && browser.currentURI.spec === global.documentURI.spec) {
          text = t("bandSystemPage", [t(key)]);
          trust = !PLAIN_SURFACES.has(key);
          // The first run's welcome is the Shell's own new tab in a genuinely new profile: while it is the
          // selected tab the window shows the band and that page only (the band still names it).
          stage = key === "newtabTitle" && !lazy.PrivateBrowsingUtils.isWindowPrivate(win) && lazy.NulavioPrivacy.firstRun().active;
          if (stage) {
            text = t("bandSystemPage", [t("bandSurfaceWelcome")]);
          }
        }
      }
    } catch {
      // Uncommitted/destroyed globals are never trusted.
    }
    for (const row of this.#rows(win)) {
      named(row.querySelector(".nv-band-header"), text);
    }
    const state = this.#windows.get(win);
    state?.bar.toggleAttribute("nv-named", trust);
    const staged = Boolean(state && state.stage !== stage);
    if (staged) {
      state.stage = stage;
      win.document.documentElement.toggleAttribute("nulavio-stage", stage);
    }
    this.#origin(win, Boolean(text));
    if (staged) {
      state.bar.toggleAttribute("nv-neutral", this.#neutral(win));
      if (stage && !state.stageFocused) {
        // The stage's question is in the page: the keyboard starts there, not in an address field that is out of
        // view. Once per window: a tab the person opens later (Ctrl+T) keeps the keyboard in the address field,
        // which shows the toolbar, so what they type goes where they meant it.
        state.stageFocused = true;
        win.gBrowser.selectedBrowser.focus();
      }
    }
    this.#markOwnPagePending(win);
    this.#routeNotice(win);
  }

  /** Immersive (ADR 0009): the mode is on for this window (the person's switch, or the first run's stage). */
  #immersiveWanted(win) {
    return Services.prefs.getBoolPref(PREF_IMMERSIVE, false) || Boolean(this.#windows.get(win)?.stage);
  }

  /**
   * Why a window that wants Immersive shows its full chrome anyway (ADR 0009, decision 6): the first
   * reason that applies, or "". Whenever something must be seen in full, or the band cannot vouch
   * for the page, the toolbar stays.
   */
  #immersiveBlock(win) {
    if (this.#agent) {
      return "agent"; // an AI Workspace
    }
    if (!win.toolbar.visible) {
      return "popup"; // a pop-up or any window without the full toolbar
    }
    // A camera, a microphone or a screen shared from any tab of this window, paused or not: the engine's own
    // indicators are the cue, so the toolbar stays. Read from what those indicators are drawn from (the
    // browser's sharing state; the tab's attribute goes away while a capture is paused).
    if ([...win.gBrowser.tabs].some(tab => tab.linkedBrowser?._sharingState?.webRTC?.sharing || tab.hasAttribute("sharing"))) {
      return "sharing";
    }
    // The location, a serial port or a VR device in use by the selected tab (#627): the engine draws their icon in
    // the identity box, in the toolbar, from the same state, and only for the selected tab, so only that tab
    // counts. The state stays from the site's first use until its document goes (another page, the permission
    // revoked from the identity panel), as the engine's icon does.
    const devices = win.gBrowser.selectedBrowser?._sharingState;
    if (DEVICE_STATES.some(key => devices?.[key])) {
      return "sharing";
    }
    // A camera or microphone grace period on the selected tab (#821): the capture has ended, so neither the
    // sharing state nor the tab says it, but the site may start again without a prompt, and the engine draws its
    // capture icon as paused in the identity box while that lasts. That permission's state is the engine's own
    // (hasMicCamGracePeriodsSolely), so the icon it drew is what counts, for as long as it is drawn.
    if (win.document.getElementById(CAPTURE_ICON)?.hasAttribute("sharing")) {
      return "sharing";
    }
    // A prompt on the selected tab (HTTP authentication, alert, confirm, before-unload). For a cross-site
    // authentication request the engine rewrites the address bar and the tab's label to the site that asks
    // (currentAuthPromptURI): that must be seen, and the band's site would be the wrong one.
    try {
      const browser = win.gBrowser.selectedBrowser;
      const box = browser.tabDialogBox;
      if (browser.currentAuthPromptURI || box?._tabDialogManager?.hasDialogs || box?._contentDialogManager?.hasDialogs) {
        return "prompt";
      }
    } catch (e) {
      console.error("Nulavio band: prompt state", e);
      return "prompt"; // not known: as if one were open
    }
    if (!this.#windows.get(win)?.named) {
      return "page"; // a document the band has no defined name for (about:blank, data:, blob:, view-source:)
    }
    if (!this.#documentIsThere(win)) {
      return "page"; // the address is shown before its document: a tab being restored, an error page
    }
    if (this.#windows.get(win)?.broken) {
      return "connection"; // the engine found the connection broken: its own indicators say how
    }
    if (this.#windows.get(win)?.unfit) {
      return "fit"; // the site's name does not fit the band's row: never cut, never over its neighbours
    }
    return "";
  }

  /**
   * Whether the site fits the band's row as Immersive draws it: its registrable part (which never gives way)
   * and the words about the connection, inside the room the row leaves between the profile and the seals.
   * Measured with the row laid out as with the mode on; the caller sets that up and puts it back.
   */
  #siteFits(win) {
    const origin = this.#rows(win).map(row => row.querySelector(".nv-band-origin")).find(node => node?.checkVisibility());
    if (!origin) {
      return true; // nothing is drawn there to fit
    }
    const room = origin.getBoundingClientRect();
    for (const part of origin.querySelectorAll(".nv-band-origin-host, .nv-band-origin-state")) {
      const box = part.getBoundingClientRect();
      if (box.width && (box.left < room.left - 0.5 || box.right > room.right + 0.5)) {
        return false;
      }
    }
    if (win.document.documentElement.hasAttribute("nulavio-immersive-two-lines")) {
      // Two lines: the rest of the row on the first, the site alone on the second, both inside the band. Were
      // the row itself to need two lines (a long profile name, seals, a narrow window), the site would go to a
      // third, under the band and over the page (review of #342).
      const band = origin.closest("#nulavio-band")?.getBoundingClientRect();
      if (!band || room.bottom > band.bottom + 0.5) {
        return false;
      }
      for (const item of origin.parentElement.children) {
        if (item !== origin && item.checkVisibility() && item.getBoundingClientRect().bottom > room.top + 0.5) {
          return false;
        }
      }
    }
    return true;
  }

  /**
   * Whether the document in the selected tab is the one its address names. The band names the address the
   * engine shows, as the address bar does, and a tab being restored shows its address before its document is
   * there (the page is still about:blank, for as long as the site takes to answer). An error page keeps the
   * address of what failed. Until the document is that site's, the toolbar stays (ADR 0009, decision 6).
   */
  #documentIsThere(win) {
    try {
      const browser = win.gBrowser.selectedBrowser;
      const shown = browser.currentURI;
      const there = browser.browsingContext?.currentWindowGlobal?.documentURI;
      if (!shown || !there) {
        return false;
      }
      if (shown.schemeIs("http") || shown.schemeIs("https")) {
        return there.scheme === shown.scheme && there.hostPort === shown.hostPort;
      }
      return there.spec.split(/[?#]/)[0] === shown.spec.split(/[?#]/)[0];
    } catch {
      return false; // not known: as if it were not there
    }
  }

  #immersive(win) {
    return this.#immersiveWanted(win) && !this.#immersiveBlock(win);
  }

  /** Draw the decision on the window: the mode, why it is held back, and what keeps the chrome shown. */
  #applyImmersive(win) {
    const state = this.#windows.get(win);
    if (!state) {
      return;
    }
    const root = win.document.documentElement;
    const wanted = this.#immersiveWanted(win);
    state.unfit = false;
    root.removeAttribute("nulavio-immersive-two-lines");
    if (wanted && !this.#immersiveBlock(win)) {
      if (!state.on) {
        // #344: the mode coming on (the key, the switch, a page it was held back for gone) takes the toolbar and the
        // tab list out of view at once, without the hold the pointer gets: the list leaves the flow for the band's
        // edge in that same frame, and the toolbar held over it for 0.6 s covered its top (window-band.css). Set
        // before the row is measured below, which already lays the window out with the mode on.
        root.toggleAttribute("nulavio-immersive-entering", true);
        win.requestAnimationFrame(() => win.requestAnimationFrame(() => root.removeAttribute("nulavio-immersive-entering")));
      }
      // Nothing else holds the mode back: does the site fit the row? The row is laid out as with the mode on
      // and measured before anything is painted. When it does not fit, the site gets a line of its own under
      // the row; when that is not enough either, the toolbar stays (ADR 0009, decision 6; #118).
      root.toggleAttribute("nulavio-immersive", true);
      state.bar.toggleAttribute("nv-neutral", false);
      if (!this.#siteFits(win)) {
        root.toggleAttribute("nulavio-immersive-two-lines", true);
        state.unfit = !this.#siteFits(win);
        if (state.unfit) {
          root.removeAttribute("nulavio-immersive-two-lines");
        }
      }
    }
    const block = wanted ? this.#immersiveBlock(win) : "";
    const on = wanted && !block;
    if (on !== state.on) {
      if (on) {
        state.pointerReturn.activate();
      } else {
        state.pointerReturn.clear();
      }
      state.on = on;
    }
    root.toggleAttribute("nulavio-immersive", state.on);
    if (!state.on) {
      this.#clearTabsYield(win);
    }
    this.#syncImmersiveLauncher(win);
    const pin = win.document.querySelector(".nv-band-pin"); // also where customizing put the band's widget
    if (!wanted && pin && state.holds.delete(pin)) {
      pin.setAttribute("aria-pressed", "false"); // the mode turned off: a pin does not wait for the next time
    }
    const mark = (name, value) => (value ? setAttr(root, name, value) : root.removeAttribute(name));
    mark("nulavio-immersive-off", block);
    for (const [node] of state.holds) {
      if (!node.isConnected || node.state === "closed") {
        state.holds.delete(node); // a popup that never opened, or went away without its event
      }
    }
    // #346: the side panel has an edge of its own only on the other side of the page (#527); beside the tabs it stays in
    // the flow (#344), and a hold on it means nothing there.
    const opposite = root.hasAttribute("nulavio-panel-opposite");
    const parts = [...state.holds.values()].flatMap(part => part.split(" ")).filter(part => part !== "panel" || opposite);
    mark("nulavio-immersive-hold", [...new Set(parts)].sort().join(" "));
    const neutral = this.#neutral(win);
    if (state.bar.hasAttribute("nv-neutral") !== neutral) {
      state.bar.toggleAttribute("nv-neutral", neutral);
    }
  }

  /** The band's pin, pressed: the toolbar and the tab list are held in view until it is pressed again (a side panel
      on its own edge too: window-band.css reads the pin's state for it, #346). */
  #togglePin(win, pin) {
    const state = this.#windows.get(win);
    if (!state) {
      return;
    }
    const pinned = !state.holds.has(pin);
    if (pinned) {
      state.holds.set(pin, "tabs toolbar");
      this.#clearTabsYield(win);
    } else {
      state.holds.delete(pin);
    }
    pin.setAttribute("aria-pressed", String(pinned));
    this.#applyImmersive(win);
    if (!pinned && win.document.getElementById("navigator-toolbox")?.matches(":focus-within")) {
      // A click or a tap left the keyboard on the pin, which would keep the toolbar shown: the page takes it back,
      // as a click outside the toolbar gives it (#239).
      win.gBrowser.selectedBrowser.focus();
    }
  }

  /** A tab opened in the background, with the mode on: the tab list at the side (or the toolbar, with the tabs on
      top) comes into view for a moment, so the tab is seen arriving. One the engine selects at once is not this. */
  #backgroundTab(win, tab) {
    win.setTimeout(() => {
      const state = this.#windows.get(win);
      if (!state || !tab.isConnected || tab.selected || !win.document.documentElement.hasAttribute("nulavio-immersive")) {
        return;
      }
      const part = win.gBrowser.tabContainer.getAttribute("orient") === "vertical" ? "tabs" : "toolbar";
      // A notification must not take a same-side panel away from the person using it.
      if (part === "tabs" && win.SidebarController?.isOpen && !win.document.documentElement.hasAttribute("nulavio-panel-opposite")) {
        return;
      }
      state.holds.set(tab, part);
      this.#applyImmersive(win);
      win.setTimeout(() => {
        if (this.#windows.get(win) === state && state.holds.delete(tab)) {
          this.#applyImmersive(win);
        }
      }, BACKGROUND_TAB_MS);
    }, 0);
  }

  /** #1579: the engine's Customize panel links to Settings ("sidebar-customize-firefox-settings") and opens it in a
      tab while the panel stays open beside it. Once the engine has handled that link (a click, or Enter as it reads
      keys), the panel closes. The listener lives on the panel's document (not its window, which outlives each load), and
      goes with it. */
  #closeCustomizeOnSettings(win) {
    const sidebar = win.SidebarController;
    const panel = sidebar?.isOpen && sidebar.currentID === "viewCustomizeSidebar" ? sidebar.browser?.contentDocument : null;
    if (!panel || this.#customizePanels.has(panel)) {
      return;
    }
    this.#customizePanels.add(panel);
    const settings = event => {
      if (event.type === "keydown" && event.code !== "Enter") {
        return;
      }
      const link = event.composedPath().find(node => node.localName === "a" && node.parentNode?.id === "manage-settings");
      const state = this.#windows.get(win);
      if (!link || !state) {
        return;
      }
      win.setTimeout(() => {
        // The Shell may have stopped, or started again, in between: only the attachment that saw the link acts.
        if (this.#windows.get(win) === state && sidebar.isOpen && sidebar.currentID === "viewCustomizeSidebar" && sidebar.browser?.contentDocument === panel) {
          sidebar.hide();
        }
      }, 0);
    };
    for (const type of ["click", "keydown"]) {
      panel.addEventListener(type, settings);
    }
  }

  /** #346: a side panel on the other side of the page (#527) has its own edge in Immersive. One just opened (the
      assistant's key, a launcher button, a menu) comes into view for a moment, as a tab opened in the background does,
      and stays while the pointer or the keyboard is in it. On the same side (#1489), the tab list yields at once. */
  #panelShown(win) {
    const state = this.#windows.get(win);
    const root = win.document.documentElement;
    if (!state || !root.hasAttribute("nulavio-immersive")) {
      return;
    }
    if (!root.hasAttribute("nulavio-panel-opposite")) {
      this.#yieldTabsForPanel(win);
      return;
    }
    const box = win.document.getElementById("sidebar-box");
    const opening = (state.panelOpenings = (state.panelOpenings ?? 0) + 1); // the last opening's moment counts
    state.holds.set(box, "panel");
    this.#applyImmersive(win);
    win.setTimeout(() => {
      if (this.#windows.get(win) === state && state.panelOpenings === opening && state.holds.delete(box)) {
        this.#applyImmersive(win);
      }
    }, BACKGROUND_TAB_MS);
  }

  /** #1489: whether Immersive is actively hiding vertical tabs in this window (not fullscreen, customize or blocked). */
  #immersiveActiveForLauncher(win, state) {
    const root = win.document.documentElement;
    return Boolean(
      state?.on
        && !root.hasAttribute("inFullscreen")
        && !root.hasAttribute("inDOMFullscreen")
        && !root.hasAttribute("customizing")
        && Services.prefs.getBoolPref(PREF_SIDEBAR_VERTICAL, false)
    );
  }

  // The last window backup, SessionStore and newly opened windows all read this per-window
  // snapshot. The expanded strip is temporary, even if the window closes before Immersive ends.
  #preserveCollapsedLauncher(model) {
    const own = Object.getOwnPropertyDescriptor(model, "getProperties");
    const native = model.getProperties;
    function snapshot() {
      return { ...native.call(this), launcherExpanded: false };
    }
    model.getProperties = snapshot;
    return () => {
      if (model.getProperties === snapshot) {
        if (own) {
          Object.defineProperty(model, "getProperties", own);
        } else {
          delete model.getProperties;
        }
      }
    };
  }

  /** #1489: in Immersive with vertical tabs, pause native expand-on-hover and keep the launcher expanded so
      touching the edge reveals titles directly without the narrow icon stage; restore the saved state on exit
      without writing any preference. */
  #syncImmersiveLauncher(win) {
    const state = this.#windows.get(win);
    const sidebar = win.SidebarController;
    if (!state || state.syncingLauncher || win.closed || !sidebar?._state || sidebar.uninitializing) {
      return;
    }
    const root = win.document.documentElement;
    const doc = win.document;
    const active = this.#immersiveActiveForLauncher(win, state);
    const visibility = Services.prefs.getStringPref(PREF_SIDEBAR_VISIBILITY, "");
    state.syncingLauncher = true;
    try {
      if (active) {
        if (!sidebar._state.launcherExpandable) {
          return;
        }
        const hoverOn = root.hasAttribute("sidebar-expand-on-hover");
        const collapsed = sidebar._state.launcherVisible && !sidebar._state.launcherExpanded;
        if (!hoverOn && !collapsed) {
          return;
        }
        if (!state.savedLauncher) {
          state.savedLauncher = {
            visibility,
            expandOnHover: hoverOn,
            expanded: Boolean(sidebar._state.launcherExpanded),
            restoreSnapshot: hoverOn ? null : this.#preserveCollapsedLauncher(sidebar._state),
          };
        } else if (hoverOn) {
          state.savedLauncher.visibility = visibility;
          state.savedLauncher.expandOnHover = true;
          state.savedLauncher.expanded = false;
        }
        sidebar.mouseEnterTask?.disarm?.();
        sidebar._state.launcherHoverActive = false;
        doc.getElementById("sidebar-box")?.removeAttribute("sidebar-launcher-hovered");
        doc.getElementById("tabbrowser-tabbox")?.removeAttribute("sidebar-launcher-hovered");
        if (hoverOn) {
          sidebar.toggleExpandOnHover(false);
        }
        if (sidebar._state.launcherVisible && !sidebar._state.launcherExpanded) {
          sidebar._state.launcherExpanded = true;
        }
        sidebar.updateToolbarButton?.();
      } else if (state.savedLauncher) {
        this.#restoreImmersiveLauncher(win, state);
      }
    } catch (e) {
      console.error("Nulavio band: launcher state", e);
    } finally {
      state.syncingLauncher = false;
    }
  }

  #forgetSavedLauncher(state) {
    if (state?.savedLauncher) {
      state.savedLauncher.restoreSnapshot?.();
      state.savedLauncher = null;
    }
  }

  #restoreImmersiveLauncher(win, state) {
    const saved = state.savedLauncher;
    this.#forgetSavedLauncher(state);
    const sidebar = win.SidebarController;
    if (!saved || win.closed || !sidebar?._state || sidebar.uninitializing) {
      return;
    }
    if (!Services.prefs.getBoolPref(PREF_SIDEBAR_VERTICAL, false) || !sidebar._state.launcherExpandable) {
      return;
    }
    const visibility = Services.prefs.getStringPref(PREF_SIDEBAR_VISIBILITY, "");
    if (saved.expandOnHover && visibility === "expand-on-hover") {
      if (sidebar._state.launcherExpanded) {
        sidebar._state.launcherExpanded = false;
      }
      // Escape can still collapse the native launcher while its mouse tracker is paused.
      // There was no listener to see the pointer leave, so start a fresh hover cycle.
      sidebar._escapedWhileHovered = false;
      sidebar._mouseLeftSinceEscape = false;
      sidebar.toggleExpandOnHover(true);
    } else if (!saved.expanded && visibility === saved.visibility && sidebar._state.launcherExpanded) {
      sidebar._state.launcherExpanded = false;
    }
    sidebar.updateToolbarButton?.();
  }

  #tabsOffscreen(win, container) {
    const box = container.getBoundingClientRect();
    return box.width === 0 || box.right <= 1 || box.left >= win.innerWidth - 1;
  }

  #clearTabsYield(win) {
    const state = this.#windows.get(win);
    if (state?.yieldTimer) {
      win.clearTimeout(state.yieldTimer);
      state.yieldTimer = null;
    }
    win.document.documentElement.removeAttribute("nulavio-immersive-tabs-yield");
  }

  #maybeClearTabsYield(win) {
    const state = this.#windows.get(win);
    const root = win.document.documentElement;
    if (!state || !root.hasAttribute("nulavio-immersive-tabs-yield")) {
      return;
    }
    const container = state.sidebarContainer;
    if (!container || (!container.matches(":hover, :focus-within") && this.#tabsOffscreen(win, container))) {
      this.#clearTabsYield(win);
    }
  }

  #onTabsFocusIn(win) {
    const state = this.#windows.get(win);
    if (state && !state.yieldingFocus) {
      this.#clearTabsYield(win);
    }
  }

  /** #1489: opening a same-side panel from the tab list yields the list at once and hands keyboard focus
      to the panel so its title, controls, content and close button are immediately visible and clickable. */
  #yieldTabsForPanel(win) {
    const state = this.#windows.get(win);
    const doc = win.document;
    const root = doc.documentElement;
    if (!state || !state.on || !root.hasAttribute("nulavio-immersive") || root.hasAttribute("nulavio-panel-opposite")) {
      return;
    }
    // Cancel only background-tab announcements. A drag, menu or explicit pin keeps its own hold.
    let announced = false;
    for (const [node, part] of state.holds) {
      if (part === "tabs" && node.localName === "tab") {
        state.holds.delete(node);
        announced = true;
      }
    }
    const pinned = doc.querySelector("#nulavio-band .nv-band-pin")?.getAttribute("aria-pressed") === "true";
    if (announced) {
      // Select the fast exit *before* removing the hold. A layout read in between would
      // start the ordinary delayed departure and keep its delay for this transition.
      if (!pinned) {
        root.setAttribute("nulavio-immersive-tabs-yield", "");
      }
      this.#applyImmersive(win);
    }
    if (pinned) {
      return;
    }
    const container = state.sidebarContainer;
    if (!container || container.hidden) {
      return;
    }
    const focusedInTabs = container.contains(doc.activeElement);
    const shown = !this.#tabsOffscreen(win, container) || container.matches(":hover");
    if (!announced && !focusedInTabs && !shown) {
      return;
    }
    root.setAttribute("nulavio-immersive-tabs-yield", "");
    if (focusedInTabs) {
      state.yieldingFocus = true;
      try {
        const target = win.SidebarController?.browser ?? doc.getElementById("sidebar");
        if (target?.focus) {
          target.focus();
        } else {
          doc.activeElement?.blur?.();
        }
      } finally {
        state.yieldingFocus = false;
      }
    }
    win.clearTimeout(state.yieldTimer);
    state.yieldTimer = win.setTimeout(() => {
      if (this.#windows.get(win) === state) {
        state.yieldTimer = null;
        this.#maybeClearTabsYield(win);
      }
    }, 260);
    win.requestAnimationFrame(() => win.requestAnimationFrame(() => this.#windows.get(win) === state && this.#maybeClearTabsYield(win)));
  }

  /** #346: the keyboard in the side panel (its page, or the panel's own header) holds the panel on its own edge in view,
      as the keyboard in the toolbar holds the toolbar. Read from the window's focused element: with the keyboard in the
      panel's page, that is the panel's browser. */
  #panelFocusHold(win) {
    const state = this.#windows.get(win);
    if (!state) {
      return;
    }
    const doc = win.document;
    const box = doc.getElementById("sidebar-box");
    const key = doc.getElementById("sidebar"); // the panel's browser: one key for this hold, apart from the others
    const inside = Boolean(box && key && !box.hidden && box.contains(doc.activeElement));
    if (!key || inside === state.holds.has(key)) {
      return;
    }
    if (inside) {
      state.holds.set(key, "panel");
    } else {
      state.holds.delete(key);
    }
    this.#applyImmersive(win);
  }

  /** #346: a permission request of the assistant's task waits as a card in this window's panel (NulavioAI places it
      there while the panel is open). A panel on its own edge is open but can be out of view: it is held in view for as
      long as the card waits, so the request is never answered unseen or left to expire. */
  #panelCardHold(win) {
    const state = this.#windows.get(win);
    if (!state) {
      return;
    }
    // NulavioAI tells of the change before it places the card (#placeApproval): look once that is done.
    win.setTimeout(() => this.#windows.get(win) === state && this.#panelCard(win, state), 0);
  }

  #panelCard(win, state) {
    let waiting = false;
    try {
      waiting = lazy.NulavioAI.assistantRuns(win).some(run => run.pendingApproval);
    } catch {
      waiting = false; // a private window has no assistant's runs
    }
    if (waiting === state.holds.has(state.panelEdge)) {
      return;
    }
    if (waiting) {
      state.holds.set(state.panelEdge, "panel");
    } else {
      state.holds.delete(state.panelEdge);
    }
    this.#applyImmersive(win);
  }

  /** #346: the tab list's side (sidebar.position_start) or the panel's (#527) changed. In Immersive the part that is
      away moves to its new edge at once: its slide would otherwise run across the window while its edge changes. */
  #sideChanged(win) {
    const root = win.document.documentElement;
    if (!this.#windows.has(win) || !root.hasAttribute("nulavio-immersive")) {
      return;
    }
    this.#clearTabsYield(win);
    root.toggleAttribute("nulavio-immersive-entering", true);
    win.requestAnimationFrame(() => win.requestAnimationFrame(() => root.removeAttribute("nulavio-immersive-entering")));
    this.#applyImmersive(win); // the panel's holds count only with the panel on the other side
  }

  /** A tab dragged in the tab list (or the tab strip, with the tabs on top): that part stays shown from the start of
      the drag to its end, wherever it ends. */
  #dragHold(win, event) {
    const state = this.#windows.get(win);
    const container = win.gBrowser.tabContainer;
    if (!state || !event.target?.closest?.("tab")) {
      return;
    }
    if (event.type === "dragstart" && !event.defaultPrevented) {
      state.holds.set(container, container.getAttribute("orient") === "vertical" ? "tabs" : "toolbar");
    } else if (event.type !== "dragend" || !state.holds.delete(container)) {
      return;
    }
    this.#applyImmersive(win);
  }

  /** UX7, "security cues never move" (#319): the engine's security panels open at once, in every window and on every
      desktop. The engine fades an arrow panel in over 180 ms (toolkit popup.css) unless the panel carries
      animate="false", its own per-panel switch (panel.js reads it as the panel starts to show). This sets it on the
      panels of STILL_PANELS, before the panel's own handler runs (this listener captures on the window), so
      the other panels keep the engine's behaviour and no style of a security surface is touched. */
  #stillPanel(event) {
    const panel = event.target;
    if (event.type === "popupshowing" && STILL_PANELS.has(panel?.id) && panel.getAttribute("animate") !== "false") {
      panel.setAttribute("animate", "false");
    }
  }

  /** A panel or menu anchored on the toolbar or on the tab list: that part stays shown from before the
      engine positions it until it is gone. A menu on the page (no anchor in the chrome) holds nothing. */
  #popupHold(win, event) {
    const state = this.#windows.get(win);
    const node = event.target;
    if (!state || event.currentTarget !== win || !["panel", "menupopup"].includes(node?.localName)) {
      return;
    }
    if (event.type === "popuphidden") {
      if (state.holds.delete(node)) {
        this.#applyImmersive(win);
      }
      return;
    }
    const anchor = node.anchorNode ?? node.triggerNode ?? node.parentNode;
    const doc = win.document;
    const part = doc.getElementById("navigator-toolbox")?.contains(anchor) ? "toolbar"
      : doc.getElementById("sidebar-container")?.contains(anchor) ? "tabs"
      : doc.getElementById("sidebar-box")?.contains(anchor) ? "panel" : "";
    if (part && state.holds.get(node) !== part) {
      state.holds.set(node, part);
      this.#applyImmersive(win);
      // A popup whose opening was cancelled sends no "popuphidden": look again once this event is over.
      win.setTimeout(() => this.#windows.has(win) && this.#applyImmersive(win), 0);
    }
  }

  /** A notification bar in this window or on the selected tab: the toolbar stays shown, and the bar with it,
      until it is closed. A bar on a tab in the background holds nothing until that tab is selected. */
  #noticeHold(win) {
    const state = this.#windows.get(win);
    const bar = win.document.getElementById("notifications-toolbar");
    if (!state || !bar) {
      return;
    }
    let shown;
    try {
      const boxes = [win.gNotificationBox, win.gBrowser.readNotificationBox(win.gBrowser.selectedBrowser)];
      shown = boxes.some(box => box?.allNotifications.length);
    } catch (e) {
      console.error("Nulavio band: notification bars", e);
      shown = true; // not known: as if one were shown
    }
    if (shown !== state.holds.has(bar)) {
      if (shown) {
        state.holds.set(bar, "toolbar");
      } else {
        state.holds.delete(bar);
      }
      this.#applyImmersive(win);
    }
  }

  /** A download that needs the person's attention (blocked, or flagged as dangerous) marks its toolbar button
      and opens nothing: the toolbar stays shown until the mark is gone (the person opened the downloads). */
  #downloadHold(win) {
    const state = this.#windows.get(win);
    const button = win.document.getElementById("downloads-button");
    if (!state || !button) {
      return;
    }
    const needs = ["warning", "severe"].includes(button.getAttribute("attention"));
    if (needs !== state.holds.has(button)) {
      if (needs) {
        state.holds.set(button, "toolbar");
      } else {
        state.holds.delete(button);
      }
      this.#applyImmersive(win);
    }
  }

  /** The selected tab's site for the band: the committed document's host as the engine displays it
      (IDN rules included), its registrable part apart, and the connection state in words when it
      is not secure. Never from the page; nothing while a load is committing; Nulavio's own pages
      have the band's trusted name instead. */
  #origin(win, ownPage) {
    let sub = "";
    let host = "";
    let state = "";
    let broken = false;
    try {
      const browser = win.gBrowser.selectedBrowser;
      const uri = browser.currentURI;
      if (!ownPage && uri) {
        if (uri.schemeIs("http") || uri.schemeIs("https")) {
          host = uri.displayHost;
          try {
            // The registrable part is worked out from the host as the network has it (the service answers in
            // punycode) and taken from the host as it is displayed, label for label: a name in another script
            // keeps its emphasis, where comparing the two forms as text found no match (#142).
            const base = Services.eTLD.getBaseDomainFromHost(uri.asciiHost).split(".").length;
            const labels = host.split(".");
            if (labels.length > base && labels.length === uri.asciiHost.split(".").length) {
              sub = `${labels.slice(0, -base).join(".")}.`;
              host = labels.slice(-base).join(".");
            }
          } catch {
            // An IP address or a single label: the whole host is the site.
          }
          // An IPv6 address is shown between brackets, as in an address: without them its last group and a
          // port could not be told apart.
          if (host.includes(":")) {
            host = `[${host}]`;
          }
          // A port that is not the scheme's own is part of what the site is: never left out.
          if (uri.port !== -1) {
            host += `:${uri.port}`;
          }
          // The verdict is the engine's own: the classes its identity handler puts on the address
          // bar's identity box (verified, local, or anything else), never a second opinion. A certificate the
          // person accepted with an exception is "verified" there with a second class, a warning on its padlock
          // and "connection not secure" in its panel: not fine here either.
          const identity = win.document.getElementById("identity-box")?.classList;
          const fine = (identity?.contains("verifiedDomain") && !identity.contains("certUserOverridden"))
            || identity?.contains("localResource");
          state = fine ? "" : t("bandOriginNotSecure");
          // Plainly not secure (http) is said in words and the mode stays. Anything else that is not fine is a
          // connection the engine found broken: an exception the person added to a certificate, mixed content
          // that was loaded, a weak cipher, or a verdict this code does not know. There the engine's own
          // indicators are the cue, as ADR 0009 first had it: the toolbar stays.
          // ("notSecureText" is the engine drawing the words "Not secure" beside the padlock, for the same verdict.)
          const plain = Boolean(identity?.contains("notSecure")) && [...identity].every(name => name === "notSecure" || name === "notSecureText");
          broken = !fine && !plain;
        } else if (uri.schemeIs("file")) {
          host = t("bandOriginFile");
        } else if (uri.schemeIs("about") && uri.spec.split(/[?#]/)[0] !== "about:blank") {
          // "about:blank#x" and "about:blank?x" are about:blank too (a document that inherits its opener).
          host = uri.spec.split(/[?#]/)[0];
        }
        // Anything else (about:blank, data:, blob:, view-source:) has no defined name: full chrome.
      }
    } catch {
      sub = host = state = ""; // an uncommitted or destroyed tab names no site
      broken = false;
    }
    for (const row of this.#rows(win)) {
      const node = row.querySelector(".nv-band-origin");
      setText(node.querySelector(".nv-band-origin-state"), state);
      setText(node.querySelector(".nv-band-origin-sub"), sub);
      setText(node.querySelector(".nv-band-origin-host"), host);
      const label = host ? t(state ? "bandOriginNamedNotSecure" : "bandOriginNamed", [sub + host]) : "";
      setAttr(node, "aria-label", label);
      setAttr(node, "title", label);
      setAttr(node, "data-secure", state ? "false" : "true");
      if (node.hidden !== !host) {
        node.hidden = !host;
      }
    }
    const window = this.#windows.get(win);
    if (window) {
      window.named = ownPage || Boolean(host);
      window.broken = broken;
      this.#applyImmersive(win);
    }
  }

  /** A window with no alert may carry the band inside the navigation row (UX3G A1). A routing notice
      also gives it back its own row, so the notice never squeezes the profile out (review F16). So does
      a failed read of the profile or of its protection: "Identidade do perfil indisponível" and
      "Proteção desconhecida" are shown whole, not cut to the column (audit 2026-11 W-02). */
  #neutral(win) {
    return !this.#immersive(win) && !this.#temporary && !lazy.PrivateBrowsingUtils.isWindowPrivate(win) && !this.#agent
      && this.#guardCount === 0 && !this.#actionError && !this.#windows.get(win)?.routed
      && !this.#profileUnavailable && !this.#protectionUnavailable
      && !lazy.NulavioAI.activityState(win) && !this.#connected.some(c => c.agent !== this.#agent?.id);
  }

  /** "Aberto pela sua regra · Mudar" (D-UX19): only what the group's own rules say about this tab. */
  #routeNotice(win) {
    let ruleId = null;
    try {
      ruleId = lazy.PrivateBrowsingUtils.isWindowPrivate(win) ? null : lazy.NulavioRouting.arrivedBy(win.gBrowser.selectedBrowser);
    } catch (e) {
      console.error(e);
    }
    const state = this.#windows.get(win);
    if (state && state.routed !== Boolean(ruleId)) {
      state.routed = Boolean(ruleId);
      state.bar.toggleAttribute("nv-neutral", this.#neutral(win));
    }
    // UX6: a link the default destination sent says that, not "your rule".
    const name = this.#profile?.name || t("bandProfileDefault");
    const label = ruleId === "default" ? t("bandRoutedDefaultNamed", [name]) : ruleId ? t("bandRoutedNamed", [name]) : "";
    for (const row of this.#rows(win)) {
      const node = row.querySelector(".nv-band-route");
      if (node.hidden !== !ruleId) {
        node.hidden = !ruleId;
      }
      setText(node, ruleId === "default" ? t("bandRoutedDefault") : ruleId ? t("bandRouted") : "");
      setAttr(node, "aria-label", label);
      setAttr(node, "title", label);
    }
  }

  // UX3G: for a moment after Ctrl+T the address bar already holds the Shell's new tab URL
  // while the tab still shows its initial, empty about:blank, and the identity box calls
  // that "Not Secure". Mark only that state: the Shell's exact URL over an initial empty
  // document with no web origin. Any committed page (web, error or the Shell's own) clears
  // it, so a web page's security indicator is never affected (window-band.css).
  #markOwnPagePending(win) {
    let pending = false;
    try {
      const browser = win.gBrowser.selectedBrowser;
      const global = browser.browsingContext.currentWindowGlobal;
      const own = policy()?.getURL("newtab/newtab.html");
      pending = Boolean(own && global) && browser.currentURI?.spec === own
        && global.isInitialDocument && global.documentURI?.spec === "about:blank"
        && global.documentPrincipal?.addonPolicy?.id !== SHELL;
    } catch {
      pending = false;
    }
    win.document.documentElement.toggleAttribute("nulavio-own-page-pending", pending);
  }

  /**
   * #599: the band's row says what it is in the window's first frame. The row is built while the window loads (onBuild)
   * and #attach paints it only at the window's delayed start-up, which the engine runs after the first paint. So the
   * row is painted here as soon as it is built, from the state the last refresh read, and again at #attach. Only what
   * the row itself says: the window's header and Immersive need the window's tabs (gBrowser) and its #attach state.
   * A failure here leaves the row as built and never costs the window its band.
   *
   * #605: the neutral row (nv-neutral) too, where it needs neither: with Immersive not wanted, #neutral never reaches
   * #immersiveBlock (gBrowser) and reads only the state the last refresh read. Otherwise the band was drawn in a row of
   * its own in the window's first frames and moved into the navigation row at #attach. Not during the first run, whose
   * stage (#header, at #attach) may turn Immersive on for the window: there the row is left as built, as before.
   */
  #paintBuilt(win, row) {
    if (!this.#read || !win || win.closed) {
      return;
    }
    try {
      const said = this.#said(win);
      win.document.documentElement.toggleAttribute("nulavio-window-agent", Boolean(said.agent));
      this.#paintRow(win, row, said);
    } catch (e) {
      console.error(e);
    }
    try {
      const bar = win.document.getElementById(AREA);
      if (bar && !this.#immersiveWanted(win) && !lazy.NulavioPrivacy.firstRun().active) {
        bar.toggleAttribute("nv-neutral", this.#neutral(win));
        if (this.#startsOnTrustPage(win)) {
          bar.toggleAttribute("nv-named", true);
        }
      }
    } catch (e) {
      console.error(e);
    }
  }

  /**
   * #607: the window adopts a tab torn off from another window that has already committed a Shell page that asks for
   * trust, read with #header's own conditions on that tab's browser. The engine swaps the browser in before the
   * window's delayed start-up (browser-init.js onLoad, swapBrowsers), so #header names the page at #attach and sets
   * [nv-named] itself. Setting it here too, with [nv-neutral] built as for any other window, gives the band its full row
   * from the first frame, so the row does not change at #attach. In a calm window ([nv-neutral]) the row keeps the
   * neutral row's border (none) from the first frame too; a private window or an active alert is not neutral and keeps
   * its own border, as at #attach.
   * [nv-named] only lays the row out (window-band.css); the page's name in the band still comes only from #header.
   * Residual, not covered (each still moves once, from the navigation row to its own row, as on main since #605): a window
   * opened on a trust page's address and a restored window. Both pages commit only after #attach, so the band cannot be
   * named before it moves: the address is loaded in the delayed start-up (_handleURIToLoad), and SessionStore, which
   * holds a restored window's state from when it opens (getWindowState), puts its tabs back at
   * browser-window-before-show, before the first paint, but their pages load after that. Likewise a torn-off tab whose
   * page had not committed (a lazy or loading tab) and a page that only becomes one after its first load.
   */
  #startsOnTrustPage(win) {
    try {
      // The engine moves the tab to adopt out of arguments[0] in onBeforeInitialXULLayout (getTabToAdopt), before
      // DOMContentLoaded, when the band is built, and nulls arguments[0] there; the tab is in gBrowserInit._tabToAdopt.
      // A tab group or split view in its place has no linkedBrowser, and a lazy tab no browsing context: false.
      const browser = win.gBrowserInit?._tabToAdopt?.linkedBrowser;
      const global = browser?.browsingContext?.currentWindowGlobal;
      if (!global || browser.webProgress.isLoadingDocument || global.documentPrincipal?.addonPolicy?.id !== SHELL) {
        return false;
      }
      const url = new URL(global.documentURI.spec);
      const key = SURFACES[url.pathname];
      return Boolean(key) && url.protocol === "moz-extension:" && url.host === new URL(policy().getURL("")).host
        && browser.currentURI.spec === global.documentURI.spec && !PLAIN_SURFACES.has(key);
    } catch {
      return false;
    }
  }

  /** What the band says of this window, from the state the last refresh read (#paint, #paintBuilt). */
  #said(win) {
    const profile = this.#profile;
    const agent = this.#agent;
    const workspace = agent?.target.kind === "workspace";
    const name = this.#temporary ? t("profilesTemporaryShort") : workspace ? agent.name
      : this.#profileUnavailable && profile?.name ? `? ${profile.name}`
        : profile?.name || agent?.target.profile
          // No registered profile is the ordinary default profile; only a failed read is "unavailable".
          || t(this.#profileUnavailable ? "bandProfileUnavailable" : "bandProfileDefault");
    const protection = t(this.#protection === "unlocked" ? "bandProtected" : this.#protection === "plain" ? "bandUnprotected" : "bandProtectionUnknown");
    const privateWindow = lazy.PrivateBrowsingUtils.isWindowPrivate(win);
    const activity = lazy.NulavioAI.activityState(win);
    return { profile, agent, workspace, name, protection, privateWindow, activity };
  }

  #paint(win) {
    const said = this.#said(win);
    const { agent, name, privateWindow, activity } = said;
    const root = win.document.documentElement;
    root.toggleAttribute("nulavio-window-agent", Boolean(agent));
    this.#applyImmersive(win);
    const state = this.#windows.get(win);
    const kinds = { normal: true, temporary: this.#temporary, private: privateWindow,
      agent: Boolean(agent), guard: this.#guardCount > 0, activity: Boolean(activity) };
    for (const [kind, visible] of Object.entries(kinds)) {
      state.line.querySelector(`.nv-fullscreen-${kind}`).hidden = !visible;
    }
    // UX3G A1: a window with no alert (not private, temporary, agent, Guard or a failed
    // action) may carry the band inside the navigation row (window-band.css); any alert
    // gives it back its own strong row at once.
    state.bar.toggleAttribute("nv-neutral", this.#neutral(win));
    const safety = JSON.stringify([name, this.#protection, privateWindow, this.#temporary, agent, this.#guardCount, this.#actionError]);
    if (state.safety !== safety) {
      state.safety = safety;
      this.#showNotice(win);
    }
    for (const row of this.#rows(win)) {
      this.#paintRow(win, row, said);
    }
    this.#header(win);
  }

  /** One row of the band (the band's own or the full-screen one): its identity, protection and seals. */
  #paintRow(win, row, { profile, agent, workspace, name, protection, privateWindow, activity }) {
    row.dataset.temporary = String(this.#temporary);
    row.dataset.private = String(privateWindow);
    row.dataset.agent = String(Boolean(agent));
    row.dataset.workspace = String(Boolean(workspace));
    // Which outline glyph the protection and the agent status draw (window-band.css); words stay the cue.
    row.dataset.protection = this.#protection === "unlocked" ? "unlocked" : this.#protection === "plain" ? "plain" : "unknown";
    row.dataset.agentStatus = this.#actionError ? "failed" : this.#agentUnavailable ? "unknown"
      : agent?.stopped ? "stopped" : agent?.revoked ? "revoked" : "paused";
    const identity = row.querySelector(".nv-band-identity");
    const color = profile?.color ?? "slate";
    const fill = workspace ? "var(--nv-color-security-agent-ink)" : `var(--nv-color-identity-${color})`;
    if (identity.style.getPropertyValue("--profile-fill") !== fill) {
      identity.style.setProperty("--profile-fill", fill);
      // Calmaria: the neutral row draws the soft tile; alert rows keep the strong fill above.
      identity.style.setProperty("--profile-tile", `var(--nv-color-identityTile-${color})`);
      identity.style.setProperty("--profile-glyph", `var(--nv-color-identityGlyph-${color})`);
    }
    setAttr(identity, "aria-label", t("profilesButtonNamed", [name]));
    setAttr(identity, "title", name);
    const glyph = row.querySelector(".nv-band-flag");
    // The profile's own glyph, the hourglass of a temporary profile or the AI Workspace's; else its
    // initial, and the person glyph for a name with no letter (never "?": that means unknown).
    const d = workspace ? lazy.SPECIAL_GLYPHS.workspace
      : this.#temporary ? lazy.SPECIAL_GLYPHS.temporary : lazy.AVATAR_GLYPHS[profile?.avatar] ?? null;
    const letter = d ? null : lazy.profileInitial(name);
    if (d || !letter) {
      showGlyph(glyph, d ?? lazy.SPECIAL_GLYPHS.person);
    } else if (glyph.firstElementChild || glyph.textContent !== letter) {
      glyph.textContent = letter;
    }
    setAttr(glyph, "aria-hidden", "true");
    setText(row.querySelector(".nv-band-name"), name);
    // "Protegido" fits the Lateral column; the whole "Protegido · desbloqueado" is its name and title.
    const protectionNode = row.querySelector(".nv-band-protection");
    setText(protectionNode, this.#protection === "unlocked" ? t("bandProtectedShort") : protection);
    setAttr(protectionNode, "aria-label", protection);
    setAttr(protectionNode, "title", protection);
    const seal = (kind, visible, text) => {
      const node = row.querySelector(`.nv-band-${kind}`);
      const hadFocus = node === win.document.activeElement;
      if (node.hidden !== !visible) {
        node.hidden = !visible;
      }
      named(node, text);
      if (!visible && hadFocus) {
        row.querySelector(".nv-band-stop").focus();
      }
    };
    seal("temporary", this.#temporary, t("bandTemporary"));
    seal("private", privateWindow, t("bandPrivate"));
    const level = agent?.autonomy ? t(`aiLevel_${agent.autonomy}`) : t("bandLevelUnknown");
    const agentName = agent?.name ?? "";
    const agentText = agent?.target.kind === "profile"
      ? t("bandAgentProfile", [agentName, agent.target.profile || name, level])
      : t("bandAgentWorkspace", [agentName, level]);
    seal("agent", Boolean(agent), agentText);
    seal("status", Boolean(agent && (agent.paused || agent.stopped || agent.revoked || this.#agentUnavailable || this.#actionError)),
      t(this.#actionError ? "bandStopFailed" : this.#agentUnavailable ? "bandAgentUnknown" : agent?.stopped ? "aiStoppedNow" : agent?.revoked ? "aiRevoked" : "aiPaused"));
    seal("guard", this.#guardCount > 0, t("bandGuard", [String(this.#guardCount)]));
    seal("pause", Boolean(agent && !agent.paused && !agent.stopped && !agent.revoked), t("bandPauseAgent", [agentName]));
    seal("stop", Boolean(agent), t("bandStopAll"));
    // A count only once an action ran: never "0 ações" (refused or stopped calls are not actions).
    const acting = !activity?.steps ? t("bandAssistantActingNone")
      : activity.steps === 1 ? t("bandAssistantActingOne") : t("bandAssistantActing", [String(activity.steps)]);  // prettier-ignore
    seal("activity", Boolean(activity), activity?.stopping ? t("bandAssistantStopping") : activity?.waiting ? t("bandAssistantWaiting") : acting);
    row.dataset.activity = String(Boolean(activity));
    // Not where an agent drives this window: it would learn which other agents are connected (review UX5-I F5).
    const others = privateWindow || agent ? [] : this.#connected.filter(c => c.agent !== agent?.id);
    seal("connected", others.length > 0, others.length === 1 ? t("bandAgentConnected", [others[0].name])
      : t("bandAgentsConnected", [String(others.length)]));  // prettier-ignore
    seal("task-stop", Boolean(activity && !activity.stopping), t("bandTaskStop"));
    seal("assistant-pause", Boolean(activity && !activity.stopping), t("bandAssistantPause"));
  }

  refresh() {
    if (!this.#started) {
      return Promise.resolve();
    }
    if (this.#refreshing) {
      return this.#refreshing;
    }
    const generation = this.#generation;
    const agentRevision = this.#agentRevision;
    const refresh = (async () => {
      const [profile, temporary, protection, agent] = await Promise.allSettled([
        lazy.NulavioProfiles.currentForBand(), lazy.NulavioProfiles.temporaryState(),
        lazy.profileLockState(Services.dirsvc.get("ProfD", Ci.nsIFile).path),
        lazy.NulavioAI.windowState(),
      ]);
      const connected = await lazy.NulavioAI.connectedAgents().catch(() => []);
      if (!this.#started || generation !== this.#generation) {
        return;
      }
      if (profile.status === "fulfilled") {
        this.#profile = profile.value;
      }
      this.#profileUnavailable = profile.status === "rejected";
      if (temporary.status === "fulfilled") {
        this.#temporary = temporary.value.temporary;
      }
      this.#protection = protection.status === "fulfilled" ? protection.value : "unknown";
      this.#protectionUnavailable = protection.status === "rejected";
      // An idle snapshot taken before markWorkspace cannot erase its newer warning.
      if (agentRevision === this.#agentRevision) {
        this.#agentUnavailable = agent.status === "rejected" || Boolean(agent.value?.unavailable);
      }
      if (agentRevision === this.#agentRevision && agent.status === "fulfilled") {
        const next = agent.value;
        this.#agent = next?.unavailable && this.#agent?.id === next.id
          ? { ...this.#agent, ...next, name: this.#agent.name, autonomy: this.#agent.autonomy }
          : next;
      }
      this.#guardCount = lazy.NulavioGuard.findings().length;
      this.#connected = connected;
      this.#read = true;
      for (const win of this.#windows.keys()) {
        this.#paint(win);
      }
    })().catch(console.error).finally(() => {
      if (this.#refreshing === refresh) {
        this.#refreshing = null;
      }
    });
    this.#refreshing = refresh;
    return refresh;
  }

  // Only our widget's placement is invariant; all other customization is retained.
  onWidgetMoved(id, area) {
    if (id === WIDGET && area !== AREA) {
      lazy.CustomizableUI.addWidgetToArea(WIDGET, AREA, 0);
    }
  }

  onAreaReset() {
    for (const win of this.#windows.keys()) {
      this.#paint(win);
    }
  }

  #detach(win) {
    const state = this.#windows.get(win);
    if (!state) {
      return;
    }
    this.#windows.delete(win);
    state.launcherObserver.disconnect();
    if (state.savedLauncher) {
      this.#restoreImmersiveLauncher(win, state);
    }
    win.clearTimeout(state.yieldTimer);
    state.sidebarBox?.removeEventListener("sidebar-show", state.panelShow);
    state.edge.removeEventListener("mouseenter", state.edgeEnter);
    state.sidebarContainer?.removeEventListener("transitionend", state.tabsTransitionEnd);
    state.sidebarContainer?.removeEventListener("focusin", state.tabsFocusIn);
    state.sidebarContainer?.removeEventListener("mouseleave", state.tabsMouseLeave);
    state.pointerReturn.detach();
    state.restoreGroupPalette();
    state.restoreIdentity();
    win.gBrowser.removeProgressListener(state.progress);
    win.gBrowser.tabContainer.removeEventListener("TabSelect", state.header);
    win.removeEventListener("unload", state.unload);
    win.removeEventListener("mousemove", state.pointer, true);
    for (const type of ["popupshowing", "popupshown", "popuphidden"]) {
      win.removeEventListener(type, state.popup, true);
    }
    win.gBrowser.tabContainer.removeEventListener("TabAttrModified", state.sharing);
    state.deviceIcons.disconnect();
    win.gBrowser.tabContainer.removeEventListener("TabOpen", state.opened);
    for (const type of ["dragstart", "dragend"]) {
      win.gBrowser.tabContainer.removeEventListener(type, state.drag);
    }
    for (const type of ["dialogopen", "dialogclose"]) {
      win.removeEventListener(type, state.dialog, true);
    }
    state.downloads.disconnect();
    state.notices.disconnect();
    win.clearTimeout(state.noticeTimer);
    state.screenObserver.disconnect();
    state.identityObserver.disconnect();
    state.sizes.disconnect();
    win.windowRoot?.removeEventListener("mousedown", state.outside, true);
    win.document.documentElement.style.removeProperty("--nulavio-immersive-toolbar-size");
    if (state.menuItem) {
      state.menuItem.popup.removeEventListener("popupshowing", state.menuItem.showing);
      state.menuItem.item.remove();
    }
    state.bar.remove();
    state.fullscreen.remove();
    state.edge.remove();
    state.panelEdge.remove();
    win.removeEventListener("SidebarShown", state.panelShown);
    for (const type of ["focus", "blur"]) {
      win.windowRoot?.removeEventListener(type, state.panelFocus, true);
    }
    state.sides.disconnect();
    for (const name of ["nulavio-immersive", "nulavio-immersive-off", "nulavio-immersive-hold", "nulavio-immersive-two-lines",
      "nulavio-immersive-entering", "nulavio-immersive-tabs-yield", "nulavio-stage"]) {
      win.document.documentElement.removeAttribute(name);
    }
    if (state.sheet) {
      state.sheet.remove();
    } else {
      try {
        win.windowUtils.removeSheetUsingURIString(bandSheet.spec, win.windowUtils.AUTHOR_SHEET);
      } catch {
        // The window is already gone.
      }
    }
    this.#sheets.delete(win); // a restarted Shell loads it again
    win.document.documentElement.removeAttribute("nulavio-window-agent");
  }

  /** "Perguntar ao assistente sobre esta página" in the address bar (UX5-H, Q6): typing one of its words, or
      the actions list, offers it; picking it puts this tab's page in the panel's next message and opens the
      panel. Nothing is sent. Not offered in private windows or where an agent drives the browser. */
  #addQuickAction() {
    const top = () => Services.wm.getMostRecentBrowserWindow();
    // Where an agent drives the browser, by NulavioAI's test of the mark: never the pref alone, which a killed bridge
    // leaves behind in one of the user's profiles (#827). isUnsupported is asked synchronously.
    const workspace = () => Boolean(lazy.NulavioAI.workspaceAgentNow());
    try {
      lazy.ActionsProviderQuickActions.addAction(QUICK_ACTION, {
        commands: ["assistente", "perguntar ao assistente", "assistant", "ask the assistant"],
        icon: WebExtensionPolicy.getByID(SHELL)?.getURL("shared/nulavio-symbol-mono.svg") ?? "",
        label: "nulavio-quickaction-assistant",
        isUnsupported: () => {
          const win = top();
          return !win || lazy.PrivateBrowsingUtils.isWindowPrivate(win) || workspace();
        },
        onPick: (_queryContext, controller) => {
          const win = controller?.browserWindow ?? top();
          if (!win || lazy.PrivateBrowsingUtils.isWindowPrivate(win)) {
            return null;
          }
          const tabId = lazy.ExtensionParent.apiManager.global.tabTracker.getId(win.gBrowser.selectedTab);
          lazy.NulavioAI.assistantOffer({ kind: "page" }, tabId).catch(console.error);
          return null;
        },
      });
      lazy.ActionsProviderQuickActions.addAction("nulavio-settings", {
        commands: ["nulavio", "configurações do nulavio", "nulavio settings"],
        icon: WebExtensionPolicy.getByID(SHELL)?.getURL("shared/nulavio-symbol-mono.svg") ?? "",
        label: "nulavio-quickaction-settings",
        isUnsupported: workspace, // an agent's window has no Nulavio settings to open
        onPick: (_queryContext, controller) => {
          const win = controller?.browserWindow ?? top();
          if (win) {
            // One settings page (ADR 0008): the browser's own, with Nulavio's options in it.
            ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioSettings.sys.mjs").NulavioSettings.open(win, "");
          }
          return null;
        },
      });
      lazy.ActionsProviderQuickActions.addAction("nulavio-focus", {
        commands: ["foco", "modo foco", "focus", "focus mode"],
        icon: WebExtensionPolicy.getByID(SHELL)?.getURL("shared/nulavio-symbol-mono.svg") ?? "",
        label: "nulavio-quickaction-focus",
        isUnsupported: () => workspace() || !Services.prefs.getBoolPref("sidebar.revamp", false),
        onPick: (_queryContext, controller) => {
          const win = controller?.browserWindow ?? top();
          if (win) {
            const extension = WebExtensionPolicy.getByID(SHELL)?.extension;
            const say = key => win.A11yUtils?.announce({ raw: extension?.localizeMessage(key) ?? key }).catch(() => {});
            lazy.NulavioLayout.toggleFocus(win, say).catch(() => {}); // announced in the window
          }
          return null;
        },
      });
      // #321: what Ctrl+Alt+I, the profile menu's "Nova janela temporária", the profile button (Alt+Shift+P) and
      // Ctrl+Alt+C already do, found by their words. Each runs in the window it was picked in.
      const icon = WebExtensionPolicy.getByID(SHELL)?.getURL("shared/nulavio-symbol-mono.svg") ?? "";
      const sayIn = win => {
        const extension = WebExtensionPolicy.getByID(SHELL)?.extension;
        return key => win.A11yUtils?.announce({ raw: extension?.localizeMessage(key) ?? key }).catch(() => {});
      };
      lazy.ActionsProviderQuickActions.addAction("nulavio-immersive", {
        commands: ["imersivo", "modo imersivo", "immersive", "immersive mode"],
        icon,
        label: "nulavio-quickaction-immersive",
        isUnsupported: workspace, // never Immersive where an agent drives the window (ADR 0009)
        onPick: (_queryContext, controller) => {
          const win = controller?.browserWindow ?? top();
          if (win) {
            try {
              lazy.NulavioLayout.setImmersive(!lazy.NulavioLayout.immersive().on, sayIn(win)); // a locked pref says so
            } catch (e) {
              // Already announced in the window.
            }
          }
          // The keyboard goes back to the page, as with Ctrl+Alt+I: left in the address bar, it would hold the
          // toolbar shown over the page in the mode that hides it.
          return { focusContent: true };
        },
      });
      lazy.ActionsProviderQuickActions.addAction("nulavio-temporary", {
        // Phrases, not single words: the engine also matches an action's words inside what is typed for a search.
        commands: ["janela temporária", "janela temporaria", "nova janela temporária", "nova janela temporaria",
          "temporary window", "new temporary window"],
        icon,
        label: "nulavio-quickaction-temporary",
        isUnsupported: workspace,
        onPick: (_queryContext, controller) => {
          const win = controller?.browserWindow ?? top();
          const say = win ? sayIn(win) : () => {};
          // As the profile menu's item does: said while it opens, and why when it cannot.
          say("profilesTemporaryOpening");
          lazy.NulavioProfiles.openTemporary().catch(e => {
            console.error(e);
            const extension = WebExtensionPolicy.getByID(SHELL)?.extension;
            const key = `err_${String(e?.code ?? "unexpected").replaceAll("-", "_")}`;
            say(extension?.localizeMessage(key) ? key : "err_unexpected");
          });
          return { focusContent: true };
        },
      });
      lazy.ActionsProviderQuickActions.addAction("nulavio-profiles", {
        commands: ["perfis", "trocar de perfil", "mudar de perfil", "switch profile", "change profile"],
        icon,
        label: "nulavio-quickaction-profiles",
        isUnsupported: workspace,
        onPick: (_queryContext, controller) => {
          const win = controller?.browserWindow ?? top();
          if (win) {
            // The profile menu as the band's name opens it: the button's own action (the tab's site for "always
            // open here"), or the menu in a tab when the person removed the button. It filters profiles by name.
            this.#profiles(win);
          }
          return null;
        },
      });
      lazy.ActionsProviderQuickActions.addAction("nulavio-highlight", {
        commands: ["link para o destaque", "copiar link para o destaque", "copiar um link", "link para o texto",
          "copy link to highlight", "copy a link", "link to highlight"],
        icon,
        label: "nulavio-quickaction-highlight",
        isUnsupported: workspace,
        onPick: (_queryContext, controller) => {
          const win = controller?.browserWindow ?? top();
          if (win) {
            lazy.NulavioLayout.copyLinkToHighlight(win.gBrowser.selectedBrowser, sayIn(win)).catch(() => {});
          }
          return { focusContent: true };
        },
      });
    } catch (e) {
      console.error("Nulavio: quick action", e); // an engine without this API: the other entry points remain
    }
  }

  stop() {
    if (!this.#started) {
      return;
    }
    this.#started = false;
    this.#generation++;
    this.#refreshing = null;
    this.#read = false;
    this.#timer?.cancel();
    this.#timer = null;
    this.#unsubscribe?.();
    this.#unsubscribe = null;
    for (const topic of TOPICS) {
      Services.obs.removeObserver(this, topic);
    }
    Services.prefs.removeObserver(PREF_IMMERSIVE, this);
    Services.prefs.removeObserver(PREF_FIRSTRUN, this);
    Services.prefs.removeObserver(PREF_HIDE_TITLE, this);
    Services.prefs.removeObserver(PREF_SIDEBAR_VISIBILITY, this);
    Services.prefs.removeObserver(PREF_SIDEBAR_VERTICAL, this);
    lazy.CustomizableUI.removeListener(this);
    for (const action of QUICK_ACTIONS) {
      try {
        lazy.ActionsProviderQuickActions.removeAction(action);
      } catch (e) {
        console.error("Nulavio: quick action", e);
      }
    }
    for (const win of this.#windows.keys()) {
      this.#detach(win);
    }
    this.#restoreSidebarRemoval?.();
    this.#restoreSidebarRemoval = null;
    Services.catMan.deleteCategoryEntry(EARLY_WINDOW, EARLY_ENTRY, false);
    lazy.CustomizableUI.destroyWidget(WIDGET);
    lazy.CustomizableUI.unregisterArea(AREA);
    for (const uri of [sidebarFocus, inContent]) {
      if (sheets.sheetRegistered(uri, sheets.AGENT_SHEET)) {
        sheets.unregisterSheet(uri, sheets.AGENT_SHEET);
      }
    }
  }
}

export const NulavioWindow = new WindowUI();
