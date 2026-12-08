// Nulavio baseline preferences (Track A preview, engine: upstream Firefox).
//
// Format: Firefox `user_pref(name, value);` lines. Each pref is preceded by
// annotations that the launcher and the tests read:
//
//   @mode      seed    -> considered once when first seen in a profile. The
//                         user can change it later in Settings and the change
//                         sticks (privacy by default, reversible by design).
//                         A value nobody changed follows this file: when a
//                         seed pref's value changes here, put the old value
//                         in seed-history.json (a unit test asks for it).
//              enforce -> re-written to user.js on every launch. Reserved for
//                         settings the preview needs to function.
//   @seed      ordinary   -> preserve a different value already in prefs.js.
//              protective -> replace it once. Use for a control that directly
//                            protects data, restricts network contact or limits
//                            remote changes. Classify by the effect in @why,
//                            independently of the category or Guard severity:
//                            showing a chatbot menu is ordinary; preventing an
//                            automatic request for feature-tip artwork is protective.
//   @category  privacy | tracking | https | network | ui | theme
//   @why       one-line rationale shown by `nulavio prefs explain`.
//   @tradeoff  what the user gives up, if anything.
//
// Rules for contributors (enforced by tests/unit/test_prefs_and_guard.py):
//   * never weaken sandboxing, TLS, signature checks, Safe Browsing or updates;
//   * every pref must exist in the supported engine (integration test);
//   * no pref may make the browser, on its own, contact a Nulavio server.
// Values like "@STARTPAGE_URL@" are substituted by the launcher.

// --- Data collection: nothing leaves the machine unless the user opts in ---

// @mode seed
// @seed protective
// @category privacy
// @why Do not upload Firefox health/usage telemetry; Nulavio is opt-in only.
// @tradeoff Mozilla loses usage signal from this install. Re-enable in Settings > Privacy.
user_pref("datareporting.healthreport.uploadEnabled", false);

// @mode seed
// @seed protective
// @category privacy
// @why Master switch for data submission (same pref the DisableTelemetry policy sets).
// @tradeoff None for browsing.
user_pref("datareporting.policy.dataSubmissionEnabled", false);

// @mode seed
// @seed protective
// @category privacy
// @why Disable the separate daily "usage" ping introduced in Firefox 135+.
// @tradeoff None for browsing.
user_pref("datareporting.usage.uploadEnabled", false);

// @mode seed
// @seed protective
// @category privacy
// @why Do not keep a local archive of telemetry pings that are never sent.
// @tradeoff None.
user_pref("toolkit.telemetry.archive.enabled", false);

// @mode seed
// @seed protective
// @category privacy
// @why No remote studies/experiments change this browser's behaviour silently.
// @tradeoff Mozilla experiments are not received. Security updates are unaffected (they ship via the engine package).
user_pref("app.shield.optoutstudies.enabled", false);

// @mode seed
// @seed protective
// @category privacy
// @why Disable Normandy remote pref changes. Remote Settings (OneCRL, CRLite, add-on blocklist, Safe Browsing lists) stay ON.
// @tradeoff Mozilla cannot flip prefs remotely on this profile; fixes arrive with engine updates instead.
user_pref("app.normandy.enabled", false);

// @mode seed
// @seed protective
// @category privacy
// @why No Nimbus rollouts switch features on remotely (Mozilla's AI features are one rollout away). Remote Settings (OneCRL, CRLite, add-on blocklist, Safe Browsing lists) stay ON.
// @tradeoff Features Mozilla rolls out gradually arrive with engine updates instead.
user_pref("nimbus.rollouts.enabled", false);

// @mode seed
// @seed protective
// @category privacy
// @why No personalised extension recommendations based on browsing.
// @tradeoff None.
user_pref("browser.discovery.enabled", false);

// @mode seed
// @seed protective
// @category privacy
// @why Crash reports are never submitted automatically; the user decides per crash.
// @tradeoff Upstream gets fewer crash reports.
user_pref("browser.crashReports.unsubmittedCheck.autoSubmit2", false);

// @mode seed
// @seed protective
// @category privacy
// @why Send the Global Privacy Control signal (legally meaningful in several jurisdictions).
// @tradeoff None known; sites may treat it as an opt-out of sale/sharing.
user_pref("privacy.globalprivacycontrol.enabled", true);

// @mode seed
// @seed protective
// @category privacy
// @why Tracking parameters people meet that the engine's lists miss (#158; table and sources in docs/research/clean-links.md). The engine adds this list to its query stripping, so "Copy Clean Link" drops them, and so does a navigation in Strict mode.
// @tradeoff A link from an ad, a share button or a newsletter no longer tells its sender who clicked; nothing a site needs to show the page is on it.
user_pref("privacy.query_stripping.strip_list", "dclid igsh igshid rdt_cid fb_action_ids fb_action_types __twitter_impression oly_anon_id oly_enc_id vero_id wickedid");

// @mode seed
// @seed protective
// @category privacy
// @why Prevent the engine's new tab from contacting the sponsored shortcuts service if this page is re-enabled.
// @tradeoff None.
user_pref("browser.newtabpage.activity-stream.showSponsoredTopSites", false);

// @mode seed
// @seed ordinary
// @category privacy
// @why No sponsored content in the Firefox new tab.
// @tradeoff None.
user_pref("browser.newtabpage.activity-stream.showSponsored", false);

// @mode seed
// @seed ordinary
// @category privacy
// @why No sponsored suggestions in the address bar.
// @tradeoff None.
user_pref("browser.urlbar.suggest.quicksuggest.sponsored", false);

// --- Tracking & fingerprinting ---

// @mode seed
// @seed protective
// @category tracking
// @why Enhanced Tracking Protection "Strict": blocks trackers, cross-site cookies, cryptominers and known/suspected fingerprinters in all windows.
// @tradeoff Some embeds/logins may break; the shield icon in the address bar disables it per site, and Mozilla's compatibility exceptions stay enabled.
user_pref("browser.contentblocking.category", "strict");

// --- HTTPS ---

// @mode seed
// @seed protective
// @category https
// @why HTTPS-Only Mode: upgrade every connection; plain HTTP requires an explicit, per-site, revocable exception.
// @tradeoff An interstitial appears for HTTP-only sites; "Continue to HTTP site" adds a site exception.
user_pref("dom.security.https_only_mode", true);

// @mode seed
// @seed protective
// @category https
// @why A TLS 1.2 connection to a server without secure renegotiation (RFC 5746) is shown as not secure instead of secure: "Not Secure" in the address bar, and the site's panel warns that the connection is not secure (its details say the encryption is weak); TLS 1.3 is not affected.
// @tradeoff A very old server is shown as not secure: in the address bar and the site's panel, in Nulavio's band ("Not secure"), and in Immersive the toolbar stays shown on that site. Its page still loads (security.ssl.require_safe_negotiation, which would refuse it, stays at the engine's default, off).
user_pref("security.ssl.treat_unsafe_negotiation_as_broken", true);

// --- Fingerprinting (docs/research/fingerprinting.md) ---

// @mode seed
// @seed protective
// @category privacy
// @why Adds to the engine's fingerprinting protection: noise on every canvas and WebGL read, no graphics card model, no toolbar or window position, standard system colours, no motion sensors, the same processor count (4) on every computer, UTC as the time zone, and no word to pages of the system's motion and contrast preferences. The last two entries are targets of the Nulavio build's own engine patch (rendered audio differs per site; one screen size): distribution Firefox does not know them and skips them.
// @tradeoff A page that reads canvas pixels back gets them changed by one step in a few places; sites that pick settings by graphics card use their defaults; a page that starts one worker per processor starts 4, also on a larger machine; pages show hours in UTC until the site is exempted; sites animate and pages scroll smoothly even when the system asks for less motion (the Nulavio build has a setting that gives sites these preferences again); exempt a site with the shield in the address bar (the Nulavio build also has a switch there for the time zone alone).
user_pref("privacy.fingerprintingProtection.overrides", "-EfficientCanvasRandomization,+WebGLRendererConstant,+WebGLVendorSanitize,+WindowOuterSize,+WindowScreenXY,+WindowInnerScreenXY,+MouseEventScreenPoint,+UseStandinsForNativeColors,+DeviceSensors,+NavigatorHWConcurrency,+JSDateTimeUTC,+CSSPrefersReducedMotion,+CSSPrefersContrast,+CSSPrefersReducedTransparency,+AudioRandomization,+ScreenSizeConstant");

// --- Network leaks ---

// @mode seed
// @seed protective
// @category network
// @why Do not open speculative connections to hosts the user has not chosen to visit.
// @tradeoff Slightly slower first byte on some navigations.
user_pref("network.http.speculative-parallel-limit", 0);

// @mode seed
// @seed protective
// @category network
// @why Do not pre-connect to address-bar suggestions while typing.
// @tradeoff Slightly slower navigation from suggestions.
user_pref("browser.urlbar.speculativeConnect.enabled", false);

// @mode seed
// @seed protective
// @category network
// @why Do not pre-connect when hovering bookmarks/history entries.
// @tradeoff Slightly slower navigation from bookmarks.
user_pref("browser.places.speculativeConnect.enabled", false);

// @mode seed
// @seed protective
// @category network
// @why Do not ask Mozilla's location service which country this computer is in (the request shows its address to Mozilla).
// @tradeoff The engine uses its region-neutral defaults instead of regional ones (search engine list, form autofill).
user_pref("browser.region.network.url", "");

// @mode seed
// @seed protective
// @category network
// @why Do not repeat the region lookup on a timer.
// @tradeoff None beyond the lookup itself.
user_pref("browser.region.update.enabled", false);

// @mode seed
// @seed protective
// @category network
// @why Do not ask Google's component update service about the Widevine DRM module at every media plugin check; DRM is off until the person switches it on.
// @tradeoff None for playback: once DRM is switched on, the module comes from the address, size and hash in the list Mozilla serves.
user_pref("media.gmp-widevinecdm.allow-chromium-update", false);

// @mode seed
// @seed protective
// @category network
// @why WebRTC only offers the default route's address, so local/VPN-side interfaces are not exposed to peers.
// @tradeoff Rare peer-to-peer setups on multi-homed hosts may need a TURN relay.
user_pref("media.peerconnection.ice.default_address_only", true);

// --- Search (docs/adr/0002-nulavio-search.md) ---

// @mode seed
// @seed protective
// @category privacy
// @why Do not send what you type in the address bar to a search engine while you type. In the Nulavio build, suggestions are switched on per provider in Nulavio search settings.
// @tradeoff No remote search suggestions until you opt in. History, bookmark and open-tab suggestions still work; they stay on the device.
user_pref("browser.search.suggest.enabled", false);

// @mode seed
// @seed protective
// @category privacy
// @why Do not ask the search engine for "trending searches" each time the address bar is focused.
// @tradeoff No trending list in an empty address bar.
user_pref("browser.urlbar.suggest.trending", false);

// @mode seed
// @seed ordinary
// @category privacy
// @why Allow a separate default search engine for private windows (the engine's own feature, off by default upstream).
// @tradeoff None; both defaults start as the same engine.
user_pref("browser.search.separatePrivateDefault.featureGate", true);

// @mode seed
// @seed ordinary
// @category privacy
// @why Private windows use their own default search engine, chosen independently in Settings.
// @tradeoff None.
user_pref("browser.search.separatePrivateDefault.enabled", true);

// --- Mozilla AI features (decision D-UX7; the Nulavio assistant follows ADR 0007) ---

// @mode seed
// @seed protective
// @category privacy
// @why Mozilla's AI chatbot sends the selection or the page to a third-party chatbot site from the sidebar; off.
// @tradeoff No chatbot in the sidebar. Turn it on again in Settings > AI controls.
user_pref("browser.ml.chat.enabled", false);

// @mode seed
// @seed protective
// @category privacy
// @why No "summarise this page" with the chatbot (it sends the page text to the chatbot site).
// @tradeoff None while the chatbot is off.
user_pref("browser.ml.chat.page", false);

// @mode seed
// @seed ordinary
// @category privacy
// @why No "Ask an AI chatbot" item in the page context menu.
// @tradeoff None while the chatbot is off.
user_pref("browser.ml.chat.menu", false);

// @mode seed
// @seed ordinary
// @category privacy
// @why No chatbot shortcut button over selected text.
// @tradeoff None while the chatbot is off.
user_pref("browser.ml.chat.shortcuts", false);

// @mode seed
// @seed protective
// @category privacy
// @why Firefox's AI controls show the chatbot as blocked (the value its own "Blocked" choice writes).
// @tradeoff None; changeable in Settings > AI controls.
user_pref("browser.ai.control.sidebarChatbot", "blocked");

// @mode seed
// @seed protective
// @category privacy
// @why Firefox's AI controls show smart tab groups (a downloaded model that names and fills groups) as blocked.
// @tradeoff Tab groups still work; names and suggestions are yours to choose.
user_pref("browser.ai.control.smartTabGroups", "blocked");

// @mode seed
// @seed protective
// @category privacy
// @why Firefox's AI controls show Link Preview key points (a downloaded model summarising linked pages) as blocked.
// @tradeoff None while Link Preview is off.
user_pref("browser.ai.control.linkPreviewKeyPoints", "blocked");

// @mode seed
// @seed protective
// @category privacy
// @why Firefox's AI controls show Smart Window (an AI window with an online assistant) as blocked.
// @tradeoff None; changeable in Settings > AI controls.
user_pref("browser.ai.control.smartWindow", "blocked");

// @mode seed
// @seed protective
// @category privacy
// @why No smart tab grouping (suggested names and tabs from a downloaded model).
// @tradeoff Tab groups still work without suggestions.
user_pref("browser.tabs.groups.smart.enabled", false);

// @mode seed
// @seed protective
// @category privacy
// @why No Link Preview: it fetches the linked page in the background with an identifying header before you open it.
// @tradeoff No preview card on long-press or shortcut; open the link to see the page.
user_pref("browser.ml.linkPreview.enabled", false);

// @mode seed
// @seed protective
// @category privacy
// @why Extensions cannot run Mozilla's local AI models (browser.trial.ml), which are downloaded on demand.
// @tradeoff Extensions that need this API do not work.
user_pref("extensions.ml.enabled", false);

// --- Nulavio shell (preview) ---

// @mode seed
// @seed ordinary
// @category ui
// @why Open the Nulavio start page on launch (generated per profile, local file, no network).
// @tradeoff None; changeable in Settings > Home.
user_pref("browser.startup.homepage", "@STARTPAGE_URL@");

// @mode seed
// @seed ordinary
// @category ui
// @why Calm, empty new tab until the Nulavio built-in new tab ships (Track B).
// @tradeoff No shortcuts grid on new tabs.
user_pref("browser.newtabpage.enabled", false);

// @mode seed
// @seed ordinary
// @category ui
// @why Nulavio provides its own onboarding; avoid two competing first-run flows.
// @tradeoff None.
user_pref("browser.aboutwelcome.enabled", false);

// @mode seed
// @seed ordinary
// @category ui
// @why The preview must never ask to become the default browser (that would register the system Firefox).
// @tradeoff None.
user_pref("browser.shell.checkDefaultBrowser", false);

// @mode seed
// @seed ordinary
// @category ui
// @why Skip the upstream "what's new" tab so the Nulavio start page is shown.
// @tradeoff Release notes are still reachable from Help > About.
user_pref("browser.startup.homepage_override.mstone", "ignore");

// @mode seed
// @seed protective
// @category ui
// @why No feature tips from Mozilla's messaging system (Settings' "Recommend features as you browse"): since Firefox 161 the tab group tips come back with Mozilla's artwork from its CDN.
// @tradeoff No tip the first time a tab group is made, nor after a restart with saved groups; changeable in Settings > Tabs and browsing.
user_pref("browser.newtabpage.activity-stream.asrouter.userprefs.cfr.features", false);
