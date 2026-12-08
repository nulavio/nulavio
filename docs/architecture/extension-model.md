# Extension model

## Classes of extensions

| Class | Examples | Who installs | Source | Updates |
|---|---|---|---|---|
| Default (product) | uBlock Origin | Nulavio setup, disclosed in the plan the user confirms (`--no-ublock` opts out) | Pinned AMO file: SHA-256, size, host allow-list, plus Mozilla signature | Engine auto-update from AMO |
| Provider | Proton Pass, KeePassXC-Browser, Bitwarden | The user, explicitly (`--install-extension` or AMO) | Pinned AMO file (via Nulavio) or AMO directly | Engine auto-update from AMO |
| User | Anything from AMO | The user | AMO | Engine |
| Built-in (Track B) | Nulavio new tab, onboarding, privacy panel | Shipped inside the build | Part of the signed release | With the browser |

No extension is installed silently: everything Nulavio adds is listed in the setup plan or requires an explicit command.

## Optional extensions the documentation names

Tools that are occasional, that an extension does as well without a privilege, and that Nulavio therefore does not build or bundle (the maintainer's decisions in the [feature review](../product/feature-review-2026-11.md) of #453). Nulavio installs none of them: the person installs one from addons.mozilla.org, like any user extension.

| What | Extension | Why this one | Checked |
|---|---|---|---|
| Edit the text of a page in place (`document.designMode`), removed from Nulavio in #459 | [Toggle Document Design Mode (WebExtension)](https://addons.mozilla.org/firefox/addon/toggle-document-design-mode/) 1.0.1resigned1, GPL-3.0, by Andrei Petcu | Of the AMO extensions that turn `designMode` on, the one with the fewest permissions: `activeTab` only. Its toolbar button or Alt+Shift+D runs a 6-line script in the current tab that switches `document.designMode` on or off; nothing else (read from its XPI, SHA-256 `5df0971e…d733d`). Alt+Shift+D is none of Nulavio's keys or the password managers' ([password providers](password-providers.md#extension-shortcuts-and-nulavios-keys)) | 2026-11-17, AMO's API and its XPI; not installed on a Nulavio build |

## Facts verified on Firefox 158

- Release builds enforce Mozilla signatures even if a profile sets `xpinstall.signatures.required` to false. The source launcher audits that preference before launch. In RPM and DEB installations the Shell reports changes to the watched preference after startup.
- A signed XPI placed at `<profile>/extensions/<id>.xpi` is handled per engine build. **Fedora's package** (`extensions.autoDisableScopes=0`) enables it at next start without a prompt. **Mozilla's own builds** (default 15, also Nulavio Track B) keep it disabled until the user approves it from the ☰ menu; the start page and `nulavio doctor` show "waiting for your approval". Nulavio never lowers the value, and Guard warns if a user pref does. On Fedora this is also a same-user tampering vector (residual risk R2).
- Language packs from the distribution (`/usr/lib64/firefox/langpacks/`) are Mozilla-signed. Nulavio copies the one matching the user's locale into the profile and refreshes it when the engine updates.
- Extensions do not run in private windows unless the user allows them per extension ("Run in Private Windows" in Add-ons). In the Nulavio build uBO is the exception: its policy runs it there, see [Track B mechanics](#track-b-mechanics).
- The Marionette remote agent changes many prefs ("recommended prefs") unless `remote.prefs.recommended=false`. Tests set it to false so they exercise the real configuration.

## Permission review

- `extensions.lock.json` keeps the permissions a maintainer reviewed (`reviewed_permissions`). `scripts/upstream/refresh_extensions_lock.py` flags additions before the lock can change.
- Planned (Guard runtime): show high-risk permissions (`<all_urls>`, `cookies`, `webRequestBlocking`, `nativeMessaging`, `clipboardRead`, `privacy`) in plain language at install, and alert when the installed set changes outside the browser UI.

## The lists a new profile starts with

uBlock Origin's own defaults block ads, trackers and malware domains and leave every "annoyances" list off, cookie notices included. For a new profile Nulavio switches on the lists Helium switches on (`browser/distribution/content-filter.json`, the maintainer's decision of 2026-11-12): cookie notices (EasyList, its uBlock filters companion, and AdGuard's), EasyList's newsletter notices and notifications, uBlock filters – Annoyances, AdGuard – Ads and AdGuard/uBO – URL Tracking Protection. A notice is hidden, not answered: nothing is accepted on the person's behalf. More lists use more memory and break more pages than uBlock Origin's defaults; the person switches any of them off in uBlock Origin's "Filter lists", and it stays off.

![uBlock Origin's own "Filter lists" page on a new profile: the cookie notices are ticked beside the stock lists and the list for the person's language](../design/screenshots/content-filter/ublock-lists-new-profile.png)

- **A default, never a lock.** `distribution/policies.json` gives uBlock Origin, as managed storage, only `adminSettings.assetsBootstrapLocation`: its own list registry (`assets/assets.json` of the pinned package, copied unchanged into `browser/distribution/ublock-origin/`) with `"off": false` on those lists. uBlock Origin reads that registry once, when a profile has none, and selects what is not off. Every other managed key (`toOverwrite.filterLists`, `userSettings`, the rest of `adminSettings`) is applied at each start and would undo the person's choice in the dashboard, so none is used; a unit test keeps it that way.
- **No server of Nulavio's.** The registry travels inside `policies.json` as a `data:` address (`scripts/build/make_distribution.py`, `registry_address`, says why it has the form it has). A registry on a web server would let that server choose the filter lists of every new profile.
- **What it does not do.** A profile that already exists keeps its selection: there is no way to add a list there without overwriting, so the person ticks "Cookie notices" in uBlock Origin's "Filter lists" page. When uBlock Origin later fetches upstream's registry, the lists stay selected (`false` keeps them out of the stock default set, which is what uBlock Origin reconciles).
- **When the pin changes.** `refresh_extensions_lock.py --write` re-copies the registry, says when a default list is gone or already on upstream, and reads the new package for the code this rests on; the build stops if the copy is not the pinned version's. What to do when one of those speaks: [dependency updates](../security/dependency-updates.md#ublock-origins-default-lists). `tests/integration/test_content_filter.py` starts a new profile with the signed package: the lists are on beside the stock ones and the one for the person's language, a cookie notice is hidden, upstream's registry update keeps them, and a list switched off in the dashboard stays off after a restart.
- **Checked against Helium 0.21.2.1** (a fresh profile, read from its uBlock Origin 1.75.4, 2026-11-11): it also turns on AdGuard – Ads, AdGuard/uBO – URL Tracking Protection, AdGuard – Cookie Notices, EasyList – Newsletter Notices and Notifications, uBlock filters – Annoyances and two short lists of its own. It has no list against paywalls, and neither does Nulavio. Nulavio's set is Helium's without those two lists of its own; changing it is one line in `content-filter.json`.

## Track B mechanics

- **Implemented.** `distribution/policies.json` → `ExtensionSettings` (`scripts/build/make_distribution.py`, `policies()`; `test_track_b`, `test_policies_install_pinned_filter_without_forcing`): uBO `normal_installed` (user can disable; not removable while the policy stands) with `private_browsing: true`. Other extensions have no entry, so the engine's default (allowed) applies. No `force_installed` for user-facing extensions.
- **uBO in private windows.** The engine grants uBO the private-window permission from that policy at every start, and while the policy sets `private_browsing` the Add-ons page offers no switch to change it (read in the Firefox 161.0 source: `Extension.sys.mjs`, `_setupStartupPermissions`; `XPIDatabase.sys.mjs`, `permissions()`). So uBO filters, and with its `<all_urls>` permission can read, private windows as it does normal ones; the person can only turn it off everywhere. Both gaps #650 found, which changed only the documents, are closed by #1275. The first run says so once uBO is active: "uBlock Origin runs in private windows too. It can only be turned off in every window at once: ☰ menu → Add-ons and themes." (`firstrunFilterPrivate`, in English and Portuguese). It is under the welcome's facts and under the summary of "Tudo pronto", the first run's last step, shown only while the content filter's line says uBO is active and the engine reports that the policy grants it (`NulavioPrivacy.filter()`, `private`: "policy"), read again with every reading of that line (`notePrivate()` in `newtab.js`). On a new profile the policy installs uBO a few seconds after the welcome is drawn: the line then appears in the welcome, also when it does not list the content filter, or in "Tudo pronto", whichever is shown, and is said to a screen reader; the steps between them do not have it. A person who sees neither card while uBO is active is not told: one who leaves the welcome before ("Use the defaults", "Set up in 1 minute" or closing the tab) and does not reach "Tudo pronto". And `tests/integration/test_filter_private_window.py` starts a new profile of the build and checks that the engine grants uBO private windows from the policy with no switch in the Add-ons page, that a private window is filtered as a normal one, and that the welcome shows that line; it fails if the policy drops `private_browsing`.
- **Implemented.** Built-in Nulavio UI as a built-in add-on, `shell@nulavio.net` (no AMO signing needed). The new tab overrides `about:newtab` (`chrome_url_overrides` in `browser/shell/manifest.json`).
- **Decided.** Keep Firefox's add-on application ID so AMO extensions remain compatible (the maintainer's decision of 2026-11-10, [ADR 0001](../adr/0001-engine-selection.md) open item 3; not reviewed by counsel).
