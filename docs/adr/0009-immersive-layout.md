# ADR 0009 — Immersive layout: the chrome hides, the band keeps the origin on screen

- **Status:** Accepted (2026-11-12): the maintainer follows the recommendation under "Decided" below, and the guarantees are in the [UX principles](../design/ux-principles.md). Built as a prototype and a controller on the engine (below).
- **Related:** [references](../design/references/2026-11/README.md), [UX principles](../design/ux-principles.md), [design system: UX3A band](../design/design-system.md), [ADR 0008](0008-one-settings-page.md).

## Context

In the default layout (Lateral) Nulavio gives the page 80 % of a 1440×900 window: a 44 px row on top and a 224 px column of tabs. Measured on the same day, Zen gives 85 % by default and 97 % in compact mode; Helium about 99 % in frameless mode. The maintainer asks for a mode that hides what is not needed and shows it when needed.

Both references hide everything, the address included. A page that owns every pixel can draw an address bar, a padlock and a permission prompt of its own. Fullscreen has the same problem, which is why browsers announce it. Nulavio's rule so far: "the address-bar trust, tracking and permission indicators stay exactly as upstream; a layout, density, theme or fullscreen never hides them".

Nulavio already has something the references lack: the band, a row only the browser can draw, which names the profile and its protection and is never hidden.

## Options

| Option | Page area at 1440×900 | Origin while hidden | Notes |
|---|---|---|---|
| A. Hide everything until an edge is hovered (Helium, Zen) | 97–99 % | none | Spoofable; breaks the rule above |
| B. **Hide the toolbar and the tabs; the band stays and carries the origin** | 97 % (876 of 900 px high, full width) | host, connection state and profile, always | One 24 px row. The band already exists |
| C. Hide the tabs only (today's Foco) | 84 % | the whole address bar | Already shipped; not what was asked |
| D. Hide all, show a 3 px state line (as in fullscreen) | 99.7 % | state only, no host | The host is the anti-spoofing fact; a colour line is not enough |

## Decision

1. **B, as "Imersivo".** It is a switch on top of the chosen tab layout (Lateral, Abas no topo or Foco), per profile, off by default, with a key and an entry in the layout card. It is never applied by itself and never the default of a new profile.
2. **What never hides.** The band's row: profile and protection on the left, **the origin in the middle**, the state seals (private, temporary, agent, raw automation, Guard) on the right. The origin is the committed document's host with its registrable part emphasised, a connection glyph and, when the connection is not secure, the words. It comes from the engine's own state for the selected tab (`currentURI`, `securityUI.state`), never from the page. For Nulavio's own pages the band's trusted name ("Nulavio · Desbloqueio") is the origin.
3. **What hides.** The navigation toolbar, the tab list (side or top) and the bookmarks bar. They are taken out of the layout and drawn over the page when revealed, so the page never moves.
4. **What reveals them.**
   - the pointer on the band or at the top edge brings the toolbar down; at the side edge, the tab list in;
   - the keyboard: anything that focuses the toolbar (Ctrl+L, Ctrl+T, F6, Alt) or the tab list;
   - the browser itself, while something anchored there is open: the address results, a permission or download panel, a menu, an extension popup, the identity panel;
   - an event the person did not cause: a permission request, a download warning, a blocked pop-up, a tab opened in the background. The toolbar shows for as long as the engine shows its panel or its notification bar. A tab opened in the background brings the tab list (or the toolbar, with the tabs on top) into view for 1.5 s (#118, `test_immersive` 19).
   The original 600 ms hold still applies to the side column. The toolbar distinguishes a brush from a return trip (the #1198 update below). With reduced motion the surfaces appear and disappear without a slide or fade.
5. **What it never does.** No protection pref is written (`shared/options.json` and its test apply). The engine's indicators are not removed or restyled: the toolbar is the engine's own, moved out of view. It is never described as spoof-proof: a page can still draw a fake bar under the band; what it cannot do is draw in the band.
6. **Where it is off: full chrome whenever something must be seen in full or the band cannot vouch for the page.**
   - Fullscreen keeps its own rules (the engine's warning and the 3 px line). Immersive's guarantee about the origin is for windowed browsing only, and Immersive resumes after fullscreen only once the band has the selected document's identity again.
   - Customize mode, an AI Workspace, a window under raw automation.
   - A pop-up or any window without the full toolbar, and picture-in-picture: never Immersive.
   - While the camera, the microphone or the screen is being shared from the window: the engine's own indicators are the cue, so the toolbar stays.
   - **Added 2026-11-26** (#627): while the engine draws its in-use icon for the location, a serial port or a VR device in the identity box for the selected tab, the toolbar stays too (reason `sharing`, `test_immersive` 06d). The engine marks no tab for these: it keeps the state on the browser (`_sharingState.geo`, `.serial`, `.xr`) and draws the icon only for the selected tab, so only the selected tab counts, and the mode comes back when another tab is selected. The location icon stays from the site's first use (with a stored allow, no prompt) until its document goes or the permission is revoked from the identity panel, as the engine's icon does. WebXR is off in this engine (`dom.vr.webxr.enabled`), so the VR case only matters if a person turns it on.
   - **Added 2026-11-28** (#821): while the engine draws its capture icon for a camera or microphone grace period in the identity box for the selected tab, the toolbar stays too (reason `sharing`, `test_immersive` 06e). After a site stops using the camera or the microphone, the engine keeps a temporary permission for the tab (`privacy.webrtc.deviceGracePeriodTimeoutMs`, one hour by default) so that the site may start again without a prompt, and draws `#webrtc-sharing-icon` as paused while it lasts (`hasMicCamGracePeriodsSolely`). Neither the browser's sharing state nor the tab says so, so the Shell reads the icon the engine drew: only the selected tab counts, as for the location, and the mode comes back when the grace period ends, when the permission is removed from the identity panel, or when another tab without one is selected. A site with a stored allow gets no grace icon, as the engine draws none for it.
   - Any document the band has no defined label for. Defined today: `http`, `https`, `file`, Nulavio's own named pages and the engine's `about:` pages. Not defined yet, so full chrome: `about:blank` with an inherited principal, `data:`, `blob:`, `view-source:`. Error and blocked pages keep the full window by the rule below about the document.
   - A connection the engine found broken: mixed content that was loaded, a weak cipher, a certificate the person made an exception for, or a verdict of the engine's identity box that Nulavio does not know. The engine's own indicators say what is wrong there, so the toolbar stays (reason `connection`; since #142, `test_immersive` 09). A plain `http` page is not this: the band says "not secure" in words and the mode stays.
   - When the registrable domain, a non-default port and the seals do not fit the row: the registrable domain is never cut; the row grows to two lines, and if that is not enough the toolbar stays. **Built** (#142, #118): when the site's registrable part and the words about the connection do not fit the room the row leaves them, the site gets a line of its own under the row (the band twice as tall, the toolbar and the tab list below it); when that line is not enough either, the toolbar stays (reason `fit`). Measured with the row laid out as in the mode, again whenever the site or the row's size changes (`test_immersive` 16).
   - At startup and after session restore, until the band, its listeners and the selected tab's committed identity are ready. A restored preference alone hides nothing.
7. **Mechanism.** No engine patch. CSS draws the two states (in the band's sheet: the toolbar and the tab list leave the flow and return over the page; times from the motion tokens, `hold` 600 ms; no transition under reduced motion). A **per-window controller** in `NulavioWindow` decides them, because CSS alone cannot: it computes eligibility (decision 6) and keeps a set of *holds* that keep the chrome shown: pointer, keyboard focus, a pin toggled from the band (the way in for touch and for anyone who cannot hover), the address results, every open panel and its anchor, permission, authentication and before-unload prompts, download warnings, a drag over the edge, an extension popup. The chrome is shown **before** the engine positions a prompt on it and stays for the prompt's whole life. It leaves only when no hold remains. The band's origin comes from one snapshot of the selected tab (committed URI, principal, the engine's identity verdict), taken on location, security and tab-switch events; a stale answer is dropped, and while there is none the chrome is shown.

## Decided (maintainer, 2026-11-12)

Immersive hides the engine's tracking-protection and permission icons while the toolbar is out of view. The origin, the connection state, the profile and active camera/microphone/screen use stay on screen in the band; everything else is one pointer move or one key away, and the browser shows the toolbar itself for every prompt.

This contradicts the letter of two current principles ("a layout never hides them", "there is no toolbar autohide"). **Recommendation: accept it for an opt-in mode, with the guarantees written into the principle** ("in Immersive the band carries the origin and the connection state; the toolbar is back by itself for every prompt, while a device is shared and whenever the band cannot name the page"). The alternative is option C, which Nulavio already ships, and the request stays unanswered.

**Decided on 2026-11-12: accepted as recommended.** The two principle rows carry the exception and its guarantees. The security-visibility matrix is repeated with the mode on (`test_immersive` 09): with the toolbar away no cue of the address bar is restyled and the band says the profile, its protection, the site and, for a connection the engine calls not secure, that it is not; with the toolbar back every cue is drawn as with the mode off, in the same place and size. The pin for touch came with #118; tabs on top and on the right wait until after 1.0, and the mode stays off by default.

## Independent review (2026-11-11)

Reviewed from the source by a second model (Codex, read-only) before the prototype was committed; verdict "accept the opt-in direction with changes". Checked point by point:

| Point | Checked | Result |
|---|---|---|
| The band had no web origin and no security-change listener | Stale: the prototype has both (`#origin`, `onSecurityChange`, the engine's `#identity-box` classes) | None |
| Special schemes, pop-ups, picture-in-picture, session restore, long hosts, ports, bidi | True: the prototype labels only `http`, `https`, `file` and `about:` and cuts nothing but has no rule for overflow | Decision 6 |
| "Never hides" was untrue in fullscreen | True | Title and decision 6 |
| `:has([open])` is not a lifetime contract for prompts; the toolbar must be in place before a prompt is anchored | True: seen in the prototype with the tab list's context menu, which closes the list | Decision 7 (controller and holds) |
| A device-use seal was promised and not built | True | Replaced by a simpler rule: full chrome while capturing (decision 6) |
| Hover-only reveal excludes touch | True | The pin in the band (decision 7) |
| It contradicts "no toolbar autohide" and "a layout never hides them" in the UX principles | True | The maintainer's decision below; the principles change in the same pull request as the feature, not before |

The prototype implements decisions 1 to 5 and the CSS of 7. The controller, the pin and the eligibility rules of 6 are the slice's work, and the security-visibility matrix repeats with Immersive on before it ships.

## Consequences

- The page gets 97 % of the window with an honest origin always on screen, which neither reference has.
- The band becomes the product's signature: the one row that is always there and always true.
- The band's centre holds the origin in Immersive and the trusted page name on Nulavio's own pages; it must update on every committed navigation and security change, synchronously, and show nothing rather than something stale while a load is committing.
- More states to test: every cue of the security-visibility matrix repeats with Immersive on.
- Extensions and password managers keep their toolbar buttons; their popups reveal the toolbar while open.

## Prototype (2026-11-11)

On the alpha's engine (160.0-0.2 build, `dev_sync`), branch `agent/claude/feat-immersive-layout`, at 1440×900:

- Page area 1440×876 (97.3 %); today's Lateral gives 1216×856 (80 %).
- The band shows `en.`**`wikipedia.org`**; a plain `http` site shows "Não seguro" before the host; `localhost` is neutral, as in the address bar. (An expired certificate the person made an exception for showed "Não seguro" in the mode until #142; since then it keeps the toolbar, decision 6.)
- The pointer on the band brings the toolbar down over the page; the left edge brings the tab list; Ctrl+L shows the toolbar with the address field focused.
- Known gaps: everything the review table sends to the slice; the tab list closes under its own context menu; tabs on top and a tab list on the right are not done.

## Controller slice (2026-11-11)

Branch `agent/claude/feat-immersive-controller`, same engine. What decision 7 called the per-window controller now exists in `NulavioWindow`, and the mode can be reached by a person:

| Built | How it is decided | Test (`test_immersive`, on the engine) |
|---|---|---|
| The switch | One profile pref, `nulavio.layout.immersive`, written only by `NulavioLayout.setImmersive`: the switch "Imersivo" in Settings → Layout, the key Ctrl+Alt+I (remappable, no clash with the browser's keys), the same switch in the first run's layout step (#240, offered with Lateral and Foco only) and, since #167, the checkbox "Imersivo" in the View menu, next to Full Screen. Off by default; a locked pref is refused and the reason is said (the menu item is then shown disabled, with the state in effect) | `test_07`, `test_07b`, `test_08`; `test_shortcuts` `test_02b`; `test_newtab_ui` `test_08` |
| Where it is off | The window marks why (`nulavio-immersive-off`): `agent` (an AI Workspace, raw automation included), `popup` (a window without the full toolbar), `sharing` (a camera, a microphone or a screen shared from any tab of the window, paused or not), `prompt` (an authentication request or any other prompt on the selected tab), `page` (a document with no defined name: `about:blank` in any spelling, `data:`, `blob:`, `view-source:`) | `test_03`, `test_05`, `test_06`, `test_06b`; `agent` is in the controller and no test puts the mode in an AI Workspace |
| Holds | A panel or a menu anchored on the toolbar or on the tab list keeps that part shown from `popupshowing`, before the engine positions it, until `popuphidden`: a permission request, the site's identity, downloads, the application menu, an extension's popup. A download that needs attention holds the toolbar while its button is marked. A menu opened on the page holds nothing | `test_04`, `test_06c` |
| The origin | A port that is not the scheme's own is shown with the site | `test_02` |

![Off, on, held by a permission request, the switch in Settings: light, pt-BR](../design/screenshots/experience-2026-11/immersive-sheet-pt-light.png)
![The same, dark, en-US](../design/screenshots/experience-2026-11/immersive-sheet-en-dark.png)

Measured at 1440×900: the page gets 1215×855 with the mode off and 1439×875 with it on; while a permission request is open the toolbar is back by itself, over the page.

### Independent review of the controller (2026-11-11)

A second model (Codex, read-only, closed brief) read the controller against the engine's sources. Each point was checked in the engine's code before use:

| Point | Checked | Result |
|---|---|---|
| HIGH. A cross-site HTTP authentication request: the engine rewrites the address bar and the tab's label to the site that asks (`currentAuthPromptURI`) and shows a tab dialog, not a panel. The toolbar stayed hidden and the band kept the previous site | True (`PromptParent`) | Fixed: a prompt on the selected tab (the engine's tab dialogs, or that state alone) is a reason for the full window, `prompt`. `test_immersive` `test_06b` |
| `about:blank#x` and `about:blank?x` were named and taken as pages the band can vouch for | True | Fixed: they are `about:blank`. `test_03` |
| A download that needs attention only marks its toolbar button; nothing opened, so nothing showed | True (`downloads/indicator.js`) | Fixed: the toolbar is held while the button's mark is "warning" or "severe". `test_06c` |
| A paused capture drops the tab's mark; the state was read from the tab, the engine keeps it on the browser | True | Fixed: read from the browser's sharing state. `test_06` |
| A popup whose opening is cancelled sends no "popuphidden" and could leave a hold until the next change | Plausible, not reproduced | The holds are looked at again right after the event |
| A blocked pop-up with the engine's message bar turned off shows only an icon in the address bar | True, with a pref that is not the default. With the default, the message bar is what is seen: it sits in a toolbar of its own, with every other notification bar (a page opened past a Safe Browsing warning, the Guard's), and that toolbar went out of view with the others until the review of 2026-11-12 found it. A notification bar in the window or on the selected tab now keeps the toolbar shown (`test_immersive` 12) | Open for the pref; fixed for the bars |
| The site's identity while a load is committing | Measured on 2026-11-12 (every change of the mode and of the band's site recorded across navigations, back and forward): at each change of address the band already names the document that was committed, in the same task as the engine's own notice. One case differed, a tab being restored (below) | Fixed: the mode waits for the document; `test_immersive` 10 and 11 |
| IPv6 with a port; a real capture device | Not determined by reading | Open: they need cases on the engine |

Built in #118: the pin for touch, at the end of the band, only in the mode: pressed, it holds the toolbar and the tab list until it is pressed again, and turning the mode off lets it go (`test_immersive` 18); and the tab list shown for a moment for a tab opened in the background (`test_immersive` 19). Built in #118 too: the two-line row for a very long site (`test_immersive` 16). After 1.0 (the maintainer, 2026-11-14): a drag towards the edge; tabs on top and a tab list on the right.

**The mode waits for the document (2026-11-12, decision 6).** The band names the address the engine shows, as the address bar does. A tab that session restore left unloaded shows its address as soon as it is selected and its document only when the site answers: until then the page is `about:blank`, the band named a site that was not there and the toolbar went out of view (35 ms on this machine, and for as long as a slow site takes). An error page keeps the address of what failed while the document is the engine's own page about it. In both the toolbar now stays (`#documentIsThere`, reason `page`): the mode applies only while the document in the tab is the one its address names. `test_immersive` 10 holds the restored tab's request and looks at the window before and after; 11 is the error page; both fail without the change.

Not verified: a real camera, microphone or screen capture. The engine's test mode for capture (fake devices, no prompt) bypasses its own sharing indicators, so the test sets the tab's sharing state where the engine sets it for a real capture.

## Amendment 2026-11-18: raw automation is gone (#463, #509)

Raw automation was removed from the AI Bridge ([ADR 0007](0007-ai-bridge.md), amendment of 2026-11-17). Decisions 2 and 6 still name it: the band has no raw seal any more, and "a window under raw automation" no longer exists. Its design tokens (the red fill, the diagonal-stripes pattern, the fullscreen colour) were removed in #509. An AI Workspace is still never Immersive.

## Amendment 2026-11-18: the tab list on either side, and tabs on top (#346)

The maintainer left tabs on top and a tab list on the right for after 1.0 (2026-11-14); #346 brings them into "Barras". Each part leaves entirely and comes back from its own edge. Left and right below are for a left-to-right interface; in a right-to-left one each side is the other (the start and the end of the line), and the rules follow it (not run in RTL):

- **The tab list on the left** (the default) leaves by the left edge and comes back from it, as before.
- **The tab list on the right** (`sidebar.position_start` false, the engine's own setting) leaves by the right edge and only the right edge brings it back; the left edge brings nothing. It is drawn over the page, which does not move. `test_immersive` 23, and every pointer journey of 20 mirrored by the right edge.
- **The security cues** are the engine's, untouched, with the tab list on the right and with tabs on top, in both themes (`test_immersive` 24, the first part of the matrix in 09).
- **Tabs on top** (Abas no topo) leave and come back with the toolbar, as one block under the band. The side column there is the launcher's, from the left edge, as with the mode off. `test_immersive` 20.

Measured at 1440×900 on a 160.0.1 build of this branch, in all three positions, with every part away: the page gets **1424×868 (95.4 %)**, between the frame margins and under the band; nothing else of the window is in view at either edge. The tab list at rest is entirely past its edge (x −240 on the left, x 1456 on the right). Captures and geometry from the probe that measured it are in the pull request.

The assistant's panel on the side opposite the tabs, with an edge of its own, came after this amendment, once the panel could sit there at all ([#527](https://github.com/nulavio/nulavio/issues/527); the next amendment).

## Amendment 2026-11-18: the side panel on its own edge (#346, #527)

The side panel can sit on the side of the page opposite the tabs. This is a setting in Aparência, off by default, through engine patch 0013 ([#527](https://github.com/nulavio/nulavio/issues/527), the spike in [#249](https://github.com/nulavio/nulavio/issues/249)). The panel can be the assistant, the bookmarks, the history, or any extension's sidebar. #346 gives it an edge of its own in "Barras":

- **With the setting on**, the panel leaves the flow by its own edge, the one away from the tab list, as the tab list leaves by its. Only that edge brings it back, drawn over the page, which does not move. The page keeps the frame margin on both sides.
  - The tab list's edge never brings the panel, and the panel's edge never brings the tab list.
  - The toolbar never covers the panel's top: it starts under the toolbar while the toolbar is shown, as the tab list does.
  - The tab list is drawn over the panel, never the reverse. In a window too narrow for both, the panel shown would be drawn over the tab list's edge, by the order of their layers (not run).
  - The panel's splitter goes with it: the panel is resized with the mode off.
  - `test_immersive` 25 runs the journeys of 20 by both edges and the toolbar, with the tabs on either side.
- **What keeps it in view, as for the toolbar:**
  - the pointer in it;
  - the keyboard in it;
  - a menu or a panel anchored in it (hold `panel`);
  - the band's pin;
  - a moment (1.5 s) after it is opened, as for a tab opened in the background: the assistant's key, a launcher button, a menu;
  - a permission request of the assistant's task waiting as a card in it. The panel is open, so the request goes there and not to a tab in front, and it must not wait unseen in a panel that is out of view (`test_immersive` 27; the focus, the menu and the pin: 26).
- **A change of side** (the tab list's `sidebar.position_start`, or the panel's setting) moves the part that is away to its new edge at once. Before, its slide ran while its edge changed, and it was seen crossing the window (#539's review). The engine changes the side inside a view transition, whose snapshot of a named part moves from the old place to the new one: a part that is away has no view-transition name, so no snapshot of it crosses either (`test_immersive` 28 reads the live boxes and the snapshots' animations).
- **In a window too short for the frame margin**, the panel's 4 px edge lies over the page's scroll bar on that side, as the tab list's edge on the right does: reaching for the scroll bar there brings the panel. With the margin, the edge sits in it.
- **With the setting off** the panel stays beside the tabs, in the flow, as #344 decided (`test_immersive` 20, unchanged).

Decision 7 said "no engine patch". That still holds for Immersive itself, its controller and its sheet. The panel's side is the engine's, through patch 0013.

With the panel away, the page has the same area as in the previous amendment: the panel takes no room. At 1440×900 the page is 1424 px wide between the frame margins (`test_immersive` 25, `test_panel_opposite` 03). Its height is unchanged, since the panel is drawn over the page and never beside it.

Not run: RTL (the rules mirror as the tab list's do), a real touch screen, and a real permission request in the panel. Test 27 stands in for that request: it gives the window what `NulavioAI` says of a waiting card, then sends its notice.

## Pointer travel between the column and toolbar (#1198)

The column starts below the space the native toolbars occupy when open, including the tab row with tabs on top. Its controls keep their height during a diagonal trip in either direction. The area above the column belongs to the page whenever the toolbar is hidden.

The toolbar still opens as soon as the pointer reaches the band. A visit shorter than 160 ms leaves the page operable immediately on exit and the toolbar fades out over the fast motion token (120 ms). After a longer visit the controls stay drawn and operable for a 280 ms return trip, including with reduced motion. Focus, the pin and native panels keep their existing holds. The regression tests compare the column before and after opening the toolbar and return to the address field without crossing the band again.

## Revealed toolbars and removing the sidebar toolbar button (#1490)

Every revealed native toolbar below the band (`#TabsToolbar`, `#nav-bar`, `#toolbar-menubar`, `#PersonalToolbar`, `#notifications-toolbar`) paints the theme's window frame and artwork over opaque `Canvas`, adding `--toolbar-background-color` only on toolbars that are not `.browser-titlebar`. When a person explicitly chooses tabs on top (`Abas no topo`), the revealed horizontal tab strip stays opaque over any page colour in both themes and with integrated window controls, while leaving native indicators untouched (`test_immersive_toolbar`).

In Firefox 161+, `SidebarManager.onWidgetRemoved` forces `sidebar.verticalTabs` to `false` and closes all sidebars when `sidebar-button` is removed from every toolbar area (Bugzilla 1970015). Because Immersive reveals vertical tabs through the side edge, keyboard focus and the band's pin, `NulavioWindow` guards `SidebarManager.onWidgetRemoved` in the Shell (no engine patch, matching decision 7) to return early while `nulavio.layout.immersive` is `true`, without introducing new preferences (it marks Firefox's own `browser.toolbarbuttons.introduced.sidebar-button` so a first-session removal survives restart) or restoring the removed button. Outside Immersive, native Firefox behaviour is unchanged, and explicit tab-orientation changes remain available in both modes (`test_immersive_toolbar`).

## Direct tab titles and same-side panels (#1489)

In Immersive with vertical tabs, the controller pauses the engine's native `expand-on-hover` interaction and keeps the launcher expanded while the mode is active, without writing any sidebar preference. Touching the side edge therefore reveals tab titles directly rather than a narrow icon-only strip followed by a second delay; leaving Immersive (or entering fullscreen, customize mode or a blocked state) restores the window's prior expansion and `expand-on-hover` state unless the user changed `sidebar.visibility` or `sidebar.verticalTabs` in the meantime.

When a side panel opens on the same side as the tabs (`nulavio-panel-opposite` off) — including from the launcher's own buttons for Customize, History or Bookmarks — the unpinned tab list yields immediately (`pointer-events: none`, fast exit without the 600 ms hover hold, keyboard focus handed to the panel) so the panel's title, controls, content and close button are immediately visible and clickable, while the 4 px side edge and keyboard focus keep the tab list reachable without shifting the page on hover. With the band's pin pressed in windows at least 32 rem wide, the tab list docks in flow beside the same-side panel so both stay visible and operable without overlap (`test_immersive` 33 and 34).
