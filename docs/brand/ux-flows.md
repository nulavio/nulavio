# UX flows

Status: **Prototype.** Flows and mockups define behaviour for the Track B built-in UI. In the Track A preview, parts exist as CLI commands, local pages or upstream engine UI, noted per flow. Mockups are HTML/CSS using the design tokens: [`mockups/index.html`](mockups/index.html), rendered by `scripts/brand/render_mockups.py`. Numbers in mockups are sample data.

## Principles applied

- Familiar layout for Firefox/Chrome users (tabs on top, URL bar, toolbar on the right). Conventional shortcuts: Ctrl+L, Ctrl+T, Ctrl+Shift+P, Ctrl+Shift+Y, Ctrl+Shift+A.
- Progressive disclosure: one sentence first, details on demand.
- Every warning has a safe primary action, an informed secondary action, and "why am I seeing this?".
- Never green-only "safe": the secure state is neutral; warnings use icon + words + colour.
- Keyboard: every control is reachable, and the focus ring (2 px, mint/mint-700) is never removed. Screen readers get labelled controls with no colour-only meaning. Layout respects scaling and Wayland fractional scaling (rem units, no fixed heights).

## Main window

![Main window with privacy panel](assets/mockups/main-window.png)

```
┌ tabs: [| News — news.example ×] [| Tickets] [Docs] [+]          ( ● Trabalho ) ┐  ← profile pill + per-tab context bar
├ ‹ › ⟳  [⚙ news.example/mundo/hoje                         ☆]  [N] 🔑 ⤓ 🧩 ≡    ┤  ← N = privacy panel (Nulavio route)
│                                                     ┌ news.example ─────────────┐│
│                                                     │ Tracking protection  [on] ││
│                                                     │ Content filter       [on] ││
│                                                     │ Connection  HTTPS  Details││
│                                                     │ Cookies  isolated   Clear ││
│                                                     │ Camera·Location   Revoke  ││
│                                                     │ Something broke?  Settings││
│                                                     └───────────────────────────┘│
```

Address-bar security states: neutral site-info (HTTPS valid) · **"Not secure"** label + warning colour (HTTP) · full-page interstitial (certificate error) · "Requesting camera" pill (active permission request) · file / extension / internal page icons.

## A. First run

1. Launch shows a **one-screen welcome** ([mockup](assets/mockups/onboarding.png)): what is already on (blocking, HTTPS-Only, nothing sent to Nulavio) plus one honest limit.
2. "Continue": **import** (optional; from Firefox/Chromium profiles, on demand only).
3. **Passwords** (flow B).
4. **Done**: start page with the profile facts.

- *Customise* jumps to settings with the same explanations.
- *Skip* is always available. No step is mandatory.
- **Track A today:** `nulavio setup` prints the full plan (engine, profile path, defaults, filter with hash, provider, theme, "nothing is sent") and asks for confirmation. The start page shows the profile facts.

## B. Configure Proton Pass

1. Passwords step lists providers with **real status**: installed, not installed, or desktop app missing ([mockup](assets/mockups/provider-chooser.png)).
2. Pick **Proton Pass**. If missing, "Install official extension" shows the pinned version and source (AMO) and asks for one confirmation.
3. Explain: *engine save prompts turn off in this profile; saved logins are kept; you can switch back.*
4. The Proton Pass popup opens on its own sign-in screen. Nulavio never touches the vault.
5. Success: "Proton Pass will offer to fill on matching sites."

- Error states: install failed (network) → retry, plus "use the built-in manager for now". Extension disabled by the user → banner in Settings › Passwords.
- **Track A today:** `nulavio provider set proton-pass --install-extension`. Verified: install, signature, popup. Pending: login certification.
- **Track B (implemented, S17):** Settings › Passwords lists the browser's manager, Proton Pass, KeePassXC and Bitwarden with real state (installed, on, desktop app found) and how many logins the browser keeps (a count). Choosing an extension asks once, installs the version Nulavio pins from addons.mozilla.org (SHA-256 checked, Mozilla signature required), turns it on and turns the browser's own prompts off. Verified on the real engine (`test_passwords`; the download from AMO runs with `NULAVIO_NETWORK_TESTS=1`).

## C. Site blocked by mistake

1. Something looks broken. Open the **N** panel → "Something broke on this site?"
2. Two independent switches, each scoped **to this site only**: *Content filter* (uBO) and *Tracking protection*. The page reloads after a change.
3. Confirmation: "Filter off for news.example. Turn back on anytime from this panel." It is listed in Settings › Site exceptions.
4. Optional: "Report to the filter list maintainers" opens uBO's own reporter. Nulavio sends nothing.

- **Track B (implemented):** the address bar's site panel is the engine's own trust panel: what tracking protection blocked on the page (the engine's log, no invented numbers) and a per-site switch. Settings › Site exceptions lists every site where a protection is off, by the user or by the browser itself, each removable, and opens uBlock Origin's own trusted-sites page (its per-site switch stays in its button; Nulavio never edits its data).
- **Track A today:** uBO's toolbar popup (power button = per-site), Firefox's shield panel (per-site ETP). The start page explains both.

## D. Login on a suspicious domain

1. User focuses a password field on `paypa1-secure.example`.
2. A **local** check compares the origin with the user's saved-login sites: confusable characters, small edit distance, or added brand + keyword. Nothing leaves the machine.
3. On a match, an interstitial ([mockup](assets/mockups/suspicious-login.png)) offers: **Go to paypal.example** (primary) · Continue anyway · Why am I seeing this?
4. If the user continues, autofill stays off on that page; the user can still type.

- False-positive control: dismissal per site pair, remembered locally. The heuristic is never applied to the site's own saved origin.
- **Track B (implemented, S17):** an engine window actor (no content script in pages) notices the person's first use of a password field in a document of the tab's page, the page itself or any frame of it: a click or a key in the field, or the field getting the focus while the engine records the person's own input in that document (its transient user activation; a focus the page gives itself does not count); the parent takes the addresses from the engine and compares the site of the field's document and of each document around it up to the tab's page, nearest first (a document's own address, or for about:blank, about:srcdoc and blob: its principal's site), with the sites of the logins the browser's own manager keeps (with a Primary Password set, only once the person has entered it in this session: reading the logins would ask for it; until then nothing is compared, and the next use of a password field after it is entered is checked): confusable characters (Latin, Cyrillic, Greek look-alikes, "rn"/"m"), one edit (two for names of eight letters or more), the brand plus a login word, or the brand as a subdomain of another site. On a match the tab shows the warning page first, if it still shows that page and the document found is still on the same site when the comparison ends (a change of address inside the page does not cancel it; a page the tab has left is not replaced, and is checked again when it comes back): **Go to <real site>** (focused) · Continue and don't warn again for this pair · Why. What continuing changes, and where to undo it, sits right under the buttons. Continuing opens the site, or, when the field was in a frame, goes back in the tab's history to the page around it (also for a tab's page checked by its principal, such as a blob: page, which has no address of its own to open again; offered only on the warning Nulavio opened in that tab, while the tab shows it; a page shown again from the back-forward cache is checked again on the next input), and, in a normal window, remembers the pair of sites the page showed in this profile. Settings › Passwords › Sites you confirmed lists each pair with a Remove button that brings the warning back. If the choice cannot be saved, or the saved logins changed while the page was open and no longer give that pair for the address, nothing is remembered, the page says so and the site is not opened. Not done: autofill of third-party managers cannot be held back on that page, and their vaults are not read, so only logins kept by the browser's manager are compared ([R41](../security/residual-risks.md)).

  A pair confirmed in a private window stays in memory and applies only to private windows. It lasts until the last private window closes in ordinary private browsing, or until the browser process exits in permanent private browsing. With `browser.privatebrowsing.autostart` enabled, Gecko skips the [notification on last private context exit](https://github.com/mozilla-firefox/firefox/blob/9c70d5d48c866afc2e581d6b7ff6de98a1371d99/docshell/base/CanonicalBrowsingContext.cpp#L109-L126). Restarting the private browsing session also [clears the pair](https://github.com/mozilla-firefox/firefox/blob/9c70d5d48c866afc2e581d6b7ff6de98a1371d99/toolkit/components/cleardata/ClearDataService.sys.mjs#L2517-L2541) in either mode. The private pair stays out of the profile and the Settings list. A pair confirmed in a normal window also suppresses the warning in private windows.

## E. Potentially dangerous download

1. The file is saved to the selected download directory. Its [permissions](../security/hardening.md#download-permissions) depend on the engine’s umask and the destination.
2. For a recognized program suffix such as `.AppImage`, `.sh`, `.deb` or `.rpm`, the downloads panel and Library use **Show in folder** as the default action. They disable **Open** and **Always open similar files**.
3. Safe Browsing verdicts, when present, replace the generic text with the specific reason.

- **Track B (implemented, Nulavio Shell):** when such a download completes and a window in the same browsing mode is available, the Shell opens a [warning page](assets/mockups/download-warning.png) in that window. It shows the file name, size and source, explains the warning, and offers **Show in folder** (primary, focused) and **Delete**. When a verdict says the file is dangerous, the page turns critical: its own headline, the octagon icon in the critical colour, and **Delete file** as the primary, focused action, before Show in folder. There is no Open action. Firefox's downloads API reports every download as safe today, so the critical state shows only once a verdict reaches the API (no download reputation yet, [R15](../security/residual-risks.md)). Patch 0007 implements the panel and Library actions and the panel’s program-file status line. Classification uses the filename alone. Gecko handles MIME associations separately.
- **Track A preview:** the engine downloads panel and Safe Browsing page lists.

**UX3C / D-UX18 (2026-10-29).** The native downloads button now adds a generic
warning triangle while its public/private Downloads API list contains a program
item, whether active, completed, canceled or failed. It is not a malware or
reputation verdict. Panel acknowledgement does not remove it; removing/clearing
the last eligible list item does. The last private-window cleanup cannot leave
a ghost type warning in a fresh private window. Native progress and more severe
attention keep their priority/appearance. The original localized button name
and tooltip remain, with an additional honest type description in pt-BR/en-US.
The panel/Library no-Open guards and safe actions are unchanged.
[Lifecycle, current-build evidence and limits](../design/design-system.md#ux3c-native-downloads-type-warning-2026-10-29).

## F. Camera or microphone request

1. The page requests a device. A doorhanger names the site and device, and the URL bar shows a "Requesting camera" pill ([mockup](assets/mockups/camera-permission.png)).
2. Choices: **Allow** (this visit) · Block · "Remember for this site" (off by default).
3. While in use, an indicator stays visible. Revoke from the N panel or Settings.
4. Devices come through PipeWire and portals on Wayland (Fedora default).

- **Track A today:** engine prompts and indicators (PipeWire camera enabled by Fedora).

## G. Separate profile for work

1. Settings › Profiles › **New profile** → name ("Trabalho"), colour, optional provider (e.g. KeePassXC with the work database).
2. Each profile is a separate directory: cookies, extensions and history do not mix. A pill in the tab strip shows the active profile, and tabs carry its colour ([mockup](assets/mockups/main-window.png)).
3. A desktop entry per profile is optional.

- **Track A today:** `nulavio setup --profile work`, `nulavio run --profile work`.

## H. Turning off an integration

1. Settings › Passwords › **Disable integration** ([mockup](assets/mockups/settings-passwords.png)).
2. The explanation states what changes: engine prompts return; the extension is **not** removed; the vault is untouched.
3. Confirm, then "Undo" stays available in the same place.

- **Track A today:** `nulavio provider set builtin` (requires the profile to be closed; tested to be reversible).
- **Track B (implemented, S17):** Settings › Passwords › **Disable integration** (with confirmation) returns the prompts to the browser; the extension stays installed and its vault untouched.

## I. KWallet / Secret Service missing or failing

1. Settings › Passwords shows "System vault: **not found**" with a calm explanation: nothing depends on it for web passwords, and what it is (local app secrets, no per-app isolation) ([mockup](assets/mockups/settings-passwords.png)).
2. Actions: **Check again**, **Learn more**. No modal, no blocking.
3. If a future feature needs it (P1), the dependent feature alone shows as unavailable with the same explanation.

- **Track A today:** `nulavio doctor` reports the Secret Service provider (`ksecretd` on the reference machine) and KWallet status.

## J. Ask the assistant about the page you are on

1. In the side panel, **+ Incluir esta página: Guia** (the page's title) is an offer; nothing is included until the user clicks it.
2. The panel shows the page as an item that goes with the next message, for example "Texto, título e endereço da página · só da aba “Guia” · https://docs.example/guia/integracao": the address as it goes with the text, origin and path, never its query or fragment (#653). It names the recipient and has a remove control (×).
3. **Enviar** (or Ctrl+Enter) sends the question with that tab's text. The status says "Enviado para 127.0.0.1…" (the recipient, here a local model) with no check mark, then "Resposta pronta." The answer sits under a "Resposta" heading, and a receipt says what went ("N caracteres do texto desta página, com o título e o endereço…" or "Só a pergunta…").
4. The item leaves with that message, and every follow-up goes without it until the user includes a page again. **Resumir esta página** includes the page shown at that moment, for that one message.
5. If the user selects another tab while the panel shows the item, the item leaves, and the panel says "“Guia” era de outra aba e saiu da mensagem" and offers the new page; a question sent after that goes without the page ("Só a pergunta…"). A Send pressed while the panel still checks the new tab waits for that check, so the question goes without the page then too (#816). A Send pressed in the moment before the panel hears of the new tab reaches the browser, which checks the selected tab itself: nothing is sent, the panel says "Outra aba foi selecionada antes de a mensagem sair…", keeps the question and offers the new page (#861). If the included tab goes to another address or closes, the item leaves the same way ("… não está mais nesta aba …"). If the included tab goes to another address, closes or leaves the window before the panel notices, nothing is sent and the panel asks the user to include the page again. An item the panel has not drawn yet (it was closed, or still opening) is checked against the tab selected when the panel draws it: after a trip to another tab and back it is still there, shown before anything can send it (#790).

- **Where the assistant is off:** in private windows, the panel explains instead of showing the composer. With the emergency stop on, or the assistant's agent paused or revoked, the panel says so and links to Settings to resume. No question or page leaves in those states.
- **Tasks:** progress has no check mark. "Parou após 8 passos sem concluir" names the step limit. If a task ends without an answer, the panel says that actions may have happened in the Área de IA, links to Atividade, and never says "Nada foi alterado".
- **Track B (implemented, UX1):** `browser/shell/assistant/`, ADR 0007 "Implementation (UX1)".

## States reference

| State | Example | Rule |
|---|---|---|
| Empty | No exceptions yet | One sentence + one action ("Sites you allow will appear here") |
| Loading | Provider status check | Skeleton; spinner only after 400 ms |
| Error | Extension install failed | What happened, what we did, what you can do, plus retry |
| Success | Provider switched | Inline confirmation + undo |
| Disabled | KeePassXC option without the app | Reason shown inline, with a link to set it up |
