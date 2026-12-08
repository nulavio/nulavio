# ADR 0003 — Nulavio Profiles and Smart Profile Routing

- **Status:** Accepted (2026-10-25). Profiles implemented in Track B (2026-10-26). Routing M4a (links from other apps) and M4b (typed addresses, "Open link in profile") implemented (2026-10-26); temporary profile implemented (2026-10-26); M5 (links clicked in pages) reviewed and implemented as an opt-in (2026-10-27).
- **Related:** [ADR 0002](0002-nulavio-search.md), [trust boundaries](../architecture/trust-boundaries.md).

## Context

Firefox 158 ships profile management (`browser.profiles.enabled=true`, `browser/components/profiles/SelectableProfileService.sys.mjs`):
- profiles grouped in a shared store (`Profile Groups/<storeID>.sqlite`), each with a name, avatar and theme colours;
- upstream pages to create, edit and delete profiles, with confirmations;
- `launchInstance(profile, urls)`, which first asks the running instance through the engine's local remote service (`nsIRemoteService.sendCommandLine`) and otherwise starts the binary with an argument list (`nsIProcess.runw`, `--profile <path>`), never a shell.

Verified on the Nulavio build: it works when the current profile is **registered** in `$XDG_CONFIG_HOME/nulavio/nulavio/profiles.ini`. The Track A launcher starts unregistered paths (`--profile <dir>`), so it stays out of this feature.

## Decision

1. **The engine owns profiles in Track B.** Nulavio Profiles is a thin module (`NulavioProfiles.sys.mjs`) in the built-in Shell add-on over `SelectableProfileService`. It adds:
   - **templates**: Personal, Work, Banking, Research; each is a name, avatar and colour, never a mandatory profile;
   - an **always-visible toolbar selector** that shows the current profile's colour and initial;
   - one-click switching (`launchInstance`) and a keyboard shortcut (Alt+Shift+P opens the selector);
   - routing (below).

   Create, edit and delete use the upstream pages, which keep their confirmations and safe deletion: a running profile cannot be deleted.
2. **Full profiles, not containers.** Each profile is a separate engine instance with its own directory, which isolates cookies, storage, history, extensions, credentials and preferences. Containers (contextual identities) only split cookies and storage inside one profile; they share history, extensions and preferences. Both stay available, and the UI never calls a container a profile.
3. **Search and passwords per profile** follow from the profile directory: `search.json`, installed extensions (Proton Pass, KeePassXC-Browser), and `logins.json`.
4. **Temporary profile: offered only with deletion on close implemented and tested** (see [Temporary profile](#temporary-profile-implementation)). It is an action ("New temporary window"), not a template.

## Smart Profile Routing (designed, staged)

Local router, explicit rules only, never inferred.

**Precedence:**
1. The user's explicit choice for this navigation.
2. An exact host rule.
3. A registrable-domain rule. The domain is computed with the engine's Public Suffix List (`Services.eTLD`); subdomains match only when the rule enables them.
4. The workspace or profile policy. For links from other apps (M4a) this is the default destination chosen in Settings (UX6, below); typed addresses and links in pages have none.
5. Stay in the current profile.

**Rule actions:**
- `open-in <profile>`;
- `ask` (dialog with "remember");
- `never-switch`.

Private windows have a separate policy: the default is never to switch, and rules apply only if enabled for private.

**Normalisation:** lower-case, IDN to punycode (`Services.io.newURI().asciiHost`), trailing dot removed. IP literals match only exact rules.

**Where it runs (staged, safest first):**
- **M4a External links (implemented).** URLs from the desktop handler reach the engine as a command line, through the remote service or at start-up. The router decides **before any network request**. If another profile is the target, the link goes there with the routed flag and nothing opens in the current one. See [M4a implementation](#m4a-implementation).
- **M4b Typed URLs (implemented).** The decision runs on the address-bar submission, before navigation, with the same hand-off. Links clicked inside pages are moved only by an explicit choice: "Open link in profile" in the link's menu. See [M4b implementation](#m4b-implementation).
- **M5 In-page navigation (implemented, opt-in).** After the [security review](../security/routing-m5-review.md): top-level, user-initiated `GET` navigations to `http(s)` that a top-level web page starts, to another site; never forms, redirects, frames, pop-ups with an opener or private windows; one per click. Off by default. See [M5 implementation](#m5-implementation).

**Never transferred:**
- `POST`, downloads and redirects mid-flight;
- `javascript:`, `data:`, `blob:`, `file:` and internal (`about:`, `moz-extension:`) URLs.

**Failure is conservative.** If a mandatory rule's target cannot start or does not confirm, the URL is **not** opened in the wrong profile. The user sees an error with "open here anyway" as an explicit choice. The original tab is kept until the target confirms. Session cookies or tokens are never moved; a sign-in does not follow the user to another profile.

**No duplicate instances:** the remote service is tried first, and the profile lock decides the race (`launchInstance` behaviour). Since #1093 the Shell's own launches (routing: "Open link in profile", the ask, blocked and unlock pages, rules; the engine's menus under the Shell's check) also share one start per profile directory (`NulavioProfiles.sendOrStart`): once one of them starts an engine, the start stays in flight until a command line reaches that engine or 15 seconds pass, and a launch of the same profile meanwhile starts nothing, sends its own command line again every 250 ms and is delivered once the engine answers. Other profiles never wait, and a start that cannot be made (the engine cannot be run) holds nothing. Limits: an engine that takes longer than 15 seconds to answer can still get a second one beside it, as before. The deadline is the only end the Shell sees besides a command line reaching the engine: one that started and exited, or that came up and was closed again before any launch reached it, holds the next launch of that profile until the 15 seconds have passed. Its window alone (the menus' Profiles lists, the profile panel's "Open") goes through the engine's own `launchInstance`, which asks a running engine first and starts one otherwise; the Shell cannot tell which it did, so it holds that as a start in flight either way (#1093 review). A launch of a profile whose engine was running already is sent there at once, which ends the hold; but one whose window was brought forward and which is then closed within the 15 seconds holds its next launch until they have passed, as above. The start in flight is kept by the Shell of each running engine: launches of one profile made at the same moment from two different running profiles are not coordinated, and the profile lock decides between them, as before. Every send through the remote service is synchronous (on Linux a D-Bus call that the sending window waits on, `nsDBusRemoteClient`): to an engine that has taken its bus name and does not answer, one holds that window until D-Bus gives up, as a launch's one send did before #1093 and the engine's own `launchInstance` does. So the waiting adds few of them (#1093 review): after a send to the directory that failed slowly (longer than 250 ms; with nothing at the name it fails at once), no launch sends there while a start is in flight until four times that long has passed or something shows that nothing there holds the name without answering (a send there that fails at once or is answered, or the engine's own `launchInstance` for its window returning at once: #1093 review, round 2), and a launch whose wait ends at the deadline sends nothing itself before its caller reads the profile again. For an engine that never answers, each launch still makes the send it made before, and a start in flight adds one more blocked send, the one that finds it so. A send that does not block the window would need an engine patch (an asynchronous remote client), which is not made. All of this was checked under Node with stand-ins for the engine, not on a build.

## Interfaces

```
browser.nulavioProfiles (experiment API, built-in Shell only; logic in browser/shell/modules/NulavioProfiles.sys.mjs)
  list() -> {available, reason: null|"unregistered"|"disabled", profiles: [{id, name, avatar, color, isCurrent}]}
  options() -> {templates: [{id, avatar, color}], colors, avatars}
  create({name, templateId?, avatar?, color?}) -> id      // not launched
  update(id, {name?, avatar?, color?})
  switchTo(id) -> {action: "current"|"launched"}          // SelectableProfileService.launchInstance, through the
                                                          // menus' check; "launched" only when started or reached,
                                                          // else fails: locked, migrating, staging-refused, not-found
  remove(id)                                              // refuses the current one and running ones (engine lock)
  openManager() ; openCurrentPage("edit"|"delete")        // upstream pages
  avatarSvg(avatar, ink)                                   // the engine's icon for extension pages
  onChanged
Identity colour: pref nulavio.profiles.colors (JSON id -> colour key), tracked by the engine's shared-prefs
store so every profile of the group sees it. Reading never creates the group store.

NulavioRouter.sys.mjs (pure decisions, no state or I/O)
  normalizeHost(urlOrHost) -> {host, registrable, isIP, display}
  validateRule({site, match: "host"|"domain", action: "open-in"|"ask"|"stay", profileId?}) -> {match, value, action, profileId}
  decide({url, rules, enabled, currentProfileId, currentProfilePath, isPrivate, explicitProfileId})   // path: #1128
    -> {action: "stay"|"open-in"|"ask", profileId, ruleId, reason, profilePath?}   // a rule's destination directory (#1105)
  parseCommandLine(args) -> {supported, items: [{start, end, value}]}

NulavioRouting.sys.mjs (rules in shared prefs, command lines, hand-off) and browser.nulavioRouting:
  state() ; setEnabled(bool) ; addRule({site, match, action, profileId?}) ; removeRule(id)
  setRuleAction(id, action) ; ruleFor(url) ; openIn(profileId, url, path?)   // explicit choice; path: the profile named
  setInPage(bool)                                                       // M5 opt-in; state().inPage
  onChanged
NulavioRouter: pageNavigationRefusal(facts) -> null | reason ; siteOf(url) // M5
```

Verification: `tests/integration/test_profiles.py` runs a registered profile in a disposable home (`harness.GeckoProfileSession`) and drives the second instance the switch starts: a cookie and `localStorage` set in one profile are absent in the other, a second switch keeps one process, a running profile cannot be deleted, the popup switches with one click, the settings page asks before deleting and the toolbar follows a rename (10/10).

### Farol identity upgrade (UX2, 2026-10-28)

The offered keys are `lima`, `sky`, `violet`, `coral`, `sand`, `slate`. Mint is reserved for the brand and active controls (D-UX3/D-UX15). On an existing group, legacy `mint` becomes `lima` and `rose` becomes `coral`; other entries, profile names, avatars and directories are preserved. Old implicit colours are migrated once too. A new group starts on the new palette without a migration notice.

`nulavio.profiles.colors.farol` is a separate shared JSON record (`version: 2`, `mint: [profile ids]`). It records which profiles need the inline Settings note and prevents reinterpreting later implicit choices as old ones. The notice is recorded before replacing legacy keys, so a retry after interruption can still complete the upgrade; repeated reads only replace legacy keys, never a person's new colour. A newer record version or malformed colour map is left untouched. Saving a colour or deleting the profile clears its notice. `list()` adds `colorMigration: "mint-to-lima" | null`; Settings provides the real colour picker via “Trocar cor”, with keyboard focus on the current choice.

`test_profile_colors` exercises legacy choices, implicit colours, later edits and a process restart, plus the Settings note/picker in both themes, on a disposable registered Track B group. These are colour preferences only; no routing, encryption, permissions or protection settings change.

## M4a implementation

- **Hook.** `browser/branding/nulavio/components.conf` registers `NulavioCommandLine.sys.mjs` as the command-line handler `l-nulavio-routing`. Handlers run in alphabetical order, so it runs before the browser opens URLs (`m-browser`, `x-default`), both at start-up and for command lines from the remote service. It is registered at build time from Nulavio's branding directory: no Mozilla file is patched, and it works before the Shell add-on starts.
- **What is routed.** Only plain URL command lines: bare URLs, `-url`, `-new-tab`, `-new-window`, with `http`/`https` after the engine's own URL fixup. A command line with any other flag (`-private-window`, `-search`, `-kiosk`, files...) is left entirely to the browser.
- **Running instance.** The rules in this profile's prefs are current (the engine pushes shared-pref changes to running instances), so the decision is immediate; only the links that move are removed from the command line.
- **Start-up.** The group's rules may be newer in the group store than in this profile, so web links are held until the engine's profile service has loaded them; links that belong here then open in a new tab next to the start page. The tabs a command line from another app opens here (at start-up those links; at start-up and in a running instance, the pages that hold a link) open in its order, each after the links before it went where they go: so one may wait for an earlier link's interrupted protection to be settled (#1066 review), or for an earlier link to a profile with a start in flight (#1093 review): one an earlier link in the same command line began, or one begun outside it ("Open link in profile", another command line, the menus' window). Each such link waits until that engine answers or the 15 seconds of [no duplicate instances](#smart-profile-routing-designed-staged) pass, and one destination's links go one after the other, so the waits add up.
- **Window.** A held link that stays, and the local pages below, open as the engine opens a link from another app: in a normal window of this profile, a new one when only private windows are open, never in a private window that happens to be the last one used (#670; with permanent private browsing every window is private).
- **Hand-off.** `--nulavio-routed -new-tab <url>` through the engine's remote service (D-Bus on Linux), or a new instance started with an argument list. The flag marks an explicit or routed open: the receiving profile never routes it again, so rules cannot loop. While a start of the target is in flight, the link waits for that engine instead of starting another (#1093, [no duplicate instances](#smart-profile-routing-designed-staged)). The receiving engine may answer before its window has finished starting: the Shell then takes the link off the command line and opens it in that window once its start-up has loaded the window's first page, which would otherwise load over the link's tab (#1377).
- **Identity.** A rule keeps its destination's directory beside the id (`profilePath`, #1105), as the default destination does: the engine can give a deleted profile's id to a new one, and a rule whose id names a profile at another directory is a missing target (an "open in" rule's link is held on the blocked page; an "ask" rule's page offers no profile). The pages that hold a link (ask, blocked, unlock) name their profile by id and directory (the blocked page, the one the link was held for; `state()` gives each rule's `targetPath`), and every send from them, and from the link menu, carries that directory: routing (`openIn`) and the Vault refuse another profile with the id before they read it. The profile that got the id reads the rule the same way (#1128): `decide()` takes this profile's directory too, so the rule is not "already here" there (its link is held as missing, or goes to its ask page, as in any other profile), the band's "Aberto pela sua regra" never credits it, and the new tab's "Você está em" line does not count it. A rule stored before has no directory and names the profile with the id, as it did.
- **Failure.** A missing target profile, a failed start or an internal error opens a local Nulavio page that shows the address as text, loads nothing, and offers "Try again" or "Open in this profile anyway" (the user's explicit choice). "Ask" rules open a local question page, with "Remember for this site".
- **Rules UI.** Settings → Profiles → Smart routing (global switch, rules list with the target profile, add/remove); the toolbar selector offers "Always open <site> in this profile" for the active tab (`activeTab`, only after a click): it replaces the rule that decides for the site, in that rule's scope (a host rule stays a host rule, #1141), and with no rule adds one for the registrable domain. Nothing creates a rule without one of these actions.
- **Verification.** `tests/integration/test_routing.py`: decision matrix on the engine's PSL and IDN, rule validation, command-line forms, and end-to-end links delivered through the remote service: the link loads once and only in the rule's profile; a running target gets it without a second instance; "ask" loads nothing until the choice; routed and private command lines are not moved; routing off; a deleted target never falls back silently; a link that starts the browser waits for the rules; the rules editor. `tests/integration/test_held_links.py` 08–10: with a private window on top, the question page and a held link that stays open in a normal window, and a new normal window opens when only private ones are left.

## M4b implementation

- **Hook.** Patch 0005 adds one call in `UrlbarParentController.loadURL`, the single parent-side place where every address-bar load starts (`initiatedByURLBar`), to `resource:///modules/nulavio/NulavioUrlbarRouting.sys.mjs` (branding directory). It returns false ("load here") unless a rule moves the address or asks first; then the current tab is left as it is and the address bar reverts. The module catches its own errors: if routing is unavailable, typing still works.
- **Never routed:** POST loads (search engines that POST), `save` (downloads), private windows, non-web schemes, and instances whose profile group is not loaded yet.
- **Link menu.** "Open link in profile" (WebExtension `menus`, `http(s)` links only, hidden in private windows) lists the other profiles; choosing one is an explicit choice, sent with the routed flag, so no rule moves it again. Only the address moves; cookies and sessions stay in each profile. Like every `NulavioRouting.openIn` (a choice on the ask or blocked page, the held-back address opened after an unlock), it is also marked `--nulavio-route-by explicit`, so the band there never says a rule opened it, even in the profile the site's rule names (#791; `test_routing` 07b, `tests/unit/test_routing_open_in.py`). A locked profile gets its unlock page; any other refusal (an interrupted protection, "migrating"; an agent's window; a profile that is gone; a failed launch) is said in a bar of the window that tab is in when the bar is shown (a tab closed before then, or still being moved to a new window 5 s after the refusal: only logged), with the message the ask and blocked pages show for it; refusals are shown in the order they came, so the bar left is the last one's (#1067, #1167; `test_routing` 14c).
- **The engine's own menus.** "Move tab to profile" and the profile chooser opened from a window start the other profile through `SelectableProfileService.launchInstance`, which sends bare `-new-tab <address>` pairs. The Shell's lock check stands in front of it (`NulavioProfiles.guardLaunches`) and, for a profile it lets start, sends the addresses with the routed flag too (#715): the person chose that profile, so its rules neither send the tab back nor ask, and, marked `--nulavio-route-by explicit`, its band never says a rule opened it there. `test_routing` 06b (a moved tab whose site has a rule stays, running or cold), 06c (moved to its rule's profile, no "your rule" notice) and `tests/unit/test_profiles_launch.py`.
- **Verification.** `test_routing` 11–14: a typed address with a rule opens once, only in the rule's profile, and this tab does not navigate; "ask" holds it; private, POST, download and internal addresses are not routed; the real link context menu opens a link in the chosen profile.

## M5 implementation

- **Hook.** `http-on-opening-request` in the parent process, for top-level document channels: the engine announces each load there once, before the request is sent, and never for redirects. A load that a rule moves is cancelled there and handed to the target profile like an M4a link (routed flag, so it is never routed again); `ask` rules show the question page. A `target=_blank` link leaves an empty tab, which is closed.
- **Only when asked for.** The observer exists only while "Also for links clicked in pages", routing and a profile group are all on.
- **Never routed:** see the [review](../security/routing-m5-review.md) (no gesture, forms, redirects, frames, pop-ups with an opener, same site, private windows, a second navigation within one gesture, middle-click and Ctrl+click).
- **Verification.** `test_routing` 15–22.

## Default destination for links from other apps (UX6, 2026-11-04)

- **What.** Settings → Smart routing → "Onde abrem links de outros aplicativos sem regra": "Último perfil usado (padrão)", today's behaviour, or "Sempre em {perfil}" for a profile of the group. Shared by the group (`nulavio.routing.fallbackProfile`, 0 for the last profile used).
- **Where it applies.** Step 4 of the precedence, for M4a only: a rule always wins, and typed addresses (M4b) and links clicked in pages (M5) never use it, as the [M5 review](../security/routing-m5-review.md) requires. It applies only in the instance that receives links from other apps: the group's default profile as `profiles.ini` says when the command line arrives (the last profile whose window had focus). The engine's in-memory copy is not used, because every instance makes itself the default when it starts; so a command line sent to a profile on purpose (its `--profile` path, the engine's "Move tab to" a profile, the start-up selector) is never moved by it. Routing off, private windows and routed command lines ignore it.
- **Safety.** The destination is kept by id and directory: a new profile that reuses a deleted destination's id is not it, and its links stop at the warning page. It reuses the M4a hand-off: a locked target opens the Vault's unlock page with the link held (no engine starts on the locked directory), a missing target or a failed start opens the local warning page (its held link is marked as from the default destination, `by: "default"`), and the routed flag stops loops. The target's band says "Aberto pelo destino padrão · Mudar" while the tab shows that site (D-UX19).
- **Verification.** `test_routing` 23–29 (decision matrix, a link opens once and only in the chosen profile with the band notice, a rule / a typed address / routing off ignore it, a missing destination loads nothing, the Settings choice, a command line sent on purpose to another profile is not moved, running or cold, and a reused id gets no links) and `test_vault_profiles` (a locked destination asks to unlock instead of starting it); `tests/unit/test_personalisation.py` pins that only the two M4a call sites pass it.

## Temporary profile implementation

A new, empty engine profile in its own instance, deleted when that instance exits.

- **Where.** `$XDG_RUNTIME_DIR/nulavio/temporary/tmp-<random>/` (0700). On systemd desktops that is a per-user tmpfs: the profile is kept in memory and also disappears at logout or reboot. The runtime directory is used only if it is the user's own and private; otherwise the profile goes to the cache directory on disk. The marker file records which case applies (`/proc/self/mountinfo`) and whether a swap area on disk is active (`/proc/swaps`; a zram device without a backing device is memory, checked by its device number and `backing_dev`, #958); the UI says "kept in memory only" only when both hold.
- **Who deletes it.** The Nulavio tools (`launcher/nulavio_launcher/temporary.py`), never the browser. They create the folder and take an exclusive `flock` on its guard file; the holder deletes it: the supervising `nulavio run --temporary`, or, when the browser opens one ("New temporary window" in the selector or in Settings → Profiles), a detached watcher that inherits the lock, waits for the engine to take the profile (2 minutes at most) and then for it to exit. A folder with a free guard lock and no engine is an orphan (its watcher was killed) and is deleted the next time a temporary profile is created, or with `nulavio temporary clean`. Deletion is limited to marked folders directly under the temporary root, never through a symlink (`shutil.rmtree`'s fd-based version).
- **What it is.** Not part of the profile group, so no switching or routing from it (rules neither move pages into nor out of it). The engine's own defaults and policies apply (the Nulavio build installs uBlock Origin by policy; the launcher installs the pinned copy for distribution Firefox). Prefs that follow from "deleted on close": downloads stay out of the desktop's recent files, the password manager does not offer to save (a saved password would be deleted), no crash restore, no "what's new" page. Nothing that protects the user is changed.
- **Identity.** A dashed ring with "T" on the toolbar button and in Shell pages, the tooltip "Temporary profile (deleted on close)", and a bar in every window: "Temporary profile: nothing here is kept." plus where it is kept.
- **Verification.** `tests/unit/test_temporary.py` (18: storage detection, private runtime directory, marker and prefs, guard lock, orphans, refusals, the real watcher, `nulavio run --temporary` deleting the profile after the engine exits or fails); `tests/integration/test_temporary.py` (real engine): the selector starts an ordinary instance (no automation flags) whose folder is deleted after it exits; inside it the identity, the storage note, no switching or routing, and the prefs; Settings offers it; a dry run of `nulavio run --temporary` leaves nothing. The supervised run on a real engine is opt-in (`NULAVIO_TEST_HEADFUL=1`) because the launcher never starts the engine headless. A probe of the disposable home after a temporary session (cookies and site storage written) found no new or changed file outside the deleted folder except the launcher's log ("created", "deleted"; no addresses).
- **Limits** ([R37](../security/residual-risks.md)): files saved to Downloads and data kept by other apps (password managers through native messaging, the clipboard) are not part of the profile; memory may be written to a swap area on disk; a crash leaves the folder until the next temporary profile, logout or reboot.

## Risks

| Risk | Mitigation |
|---|---|
| Upstream profile management changes (it is new) | Thin module; integration tests use the real service in an isolated home |
| Track A and Track B profile models differ | Documented: Track A keeps launcher profiles (CLI); Track B uses engine profiles |
| A user thinks a switch keeps them signed in | UI copy: "Each profile has its own sessions; you will sign in again" |
| Routing loops (A sends to B, B rule sends back) | The decision carries `source`; a routed open is always treated as an explicit choice in the target |
| Leaking which sites a user visits through rules | Rules stay local (profile group store or prefs) and are never logged with URLs |
| An explicit `-P <profile>` on a command line cannot be told apart from a link (the engine consumes it before handlers run) | Routing applies; turn routing off or use "Never switch" for that site. In-browser explicit choices carry the routed flag: Nulavio's own menus, and the engine's "Move tab to profile" and profile chooser through the Shell's check in front of `launchInstance` (#715) |
| A link that starts the browser opens next to the start page when it stays | Documented ([R22](../security/residual-risks.md)); the alternative (reading the group database synchronously at start-up) was rejected |
| A user expects a temporary profile to leave no trace anywhere | The UI says where it is kept and that only the profile is deleted; [R37](../security/residual-risks.md) lists what stays outside it |
| Upstream behaviour on the first extra profile: the engine turns its own chooser on at start-up. That page knows nothing of the Vault: a protected profile is listed like any other, and choosing it gave a black window, then "Nulavio is already running, but is not responding", then the browser quit (seen 2026-11-11 on the 160.0-0.2 build started with no flags) | Nulavio turns the chooser off once per profile group (`nulavio.profiles.startChooserAdopted`, shared by the group): the browser starts in its default profile, and profiles are switched and unlocked from the band's menu. A later choice of the person (the engine's checkbox) stays. `test_profiles` `test_02b`. Since #43 (patch 0011) the chooser, turned back on or opened from "Gerenciar perfis", shows a locked profile as locked and asks for its secret before it starts it (`browser/shell/chooser/`, `test_profile_chooser`). Since the second slice of #43 a person can keep every profile behind a password: the last profile without one is deleted from a window of a protected profile (Settings says what follows first), the chooser is then kept on, and a plain start asks which profile to open and for its password. What that does and does not protect is in [R18](../security/residual-risks.md) |
| Upstream behaviour at every start and window activation: the engine makes the profile used last the one a plain start opens (it rewrites the group's entry in `profiles.ini`). A protected profile is locked again when it closes and its folder is then empty: at the next plain start the engine made a new, empty profile outside the group, with the first run again and no way back to the person's profiles from that window (seen 2026-11-12 on 160.0 with the chooser off; nothing was written into the locked folder, and the profile still unlocked afterwards) | While a profile without a password exists, a protected profile is never left as the start-up profile: Nulavio gives the engine's own function the unprotected profile used last (`nulavio.profiles.startProfile`, shared by the group), or the oldest one. The engine's write inside that call does not reach `profiles.ini` while the write it made as the profile started is under way, so the entry is written again at once, six seconds later and when the instance closes. `test_vault_ui` 14. The stand-in is worked out from the group as it is each time (a profile deleted since is never chosen, and never the profile the engine is deleting), and a profile whose state cannot be read is not taken for unprotected. With only protected profiles left every plain start made a new, empty profile (seen 2026-11-12), so the last unprotected profile went only with the chooser (#43, second slice): the profile of the window itself is still refused (`err_last_unprotected`, through the engine's own delete page too; `test_vault_ui` 15), and from a window of a protected profile it goes after Settings says what follows, with the start-up chooser written to `profiles.ini` first. From then on the start-up entry is a protected profile and the chooser, which asks for its password, is what a plain start shows (the row above; `test_profile_chooser`). Still open ([R18](../security/residual-risks.md)): the first second or two of a protected profile's start, a group whose every profile is protected with the chooser switched off outside Nulavio, two instances acting at the same moment, and a write of the start-up entry that fails after the last unprotected profile went (the entry still names that profile and the engine makes its empty folder again; a plain start still shows the chooser) |
