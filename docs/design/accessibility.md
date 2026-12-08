# Accessibility of the Nulavio Shell

Target: WCAG 2.2 AA in both themes, at 100–150 % scaling, with keyboard and screen readers. The rules below are tested where the harness can test them; the rest is listed as pending.

| Requirement | How | Evidence |
|---|---|---|
| Text contrast ≥ 4.5:1 | Token pairs | `scripts/brand/contrast.py`: 256/256 (original 220 preserved) |
| Text contrast on the real window | Rendered colours of the selected/background tab labels, address text | `test_horizon` 02 (light), 03 (dark) |
| Non-text contrast ≥ 3:1 (WCAG 1.4.11) | Field boundary `border.control`; focus ring; selected-tab mark (surface tones alone are below 3:1) | `test_horizon` 02, 03 |
| Focus visible (2.4.7, 2.4.11) | Mint 2 px ring; address bar focus border = focus token | `test_horizon` 08 |
| Native sidebar focus contrast | History, bookmarks and extension-panel header; real focused-state rendering, both themes | `test_sidebar_focus`: 4.60–9.84:1; Horizon off, installed theme and web-content scope checked |
| Target size ≥ 24 px (2.5.8) | Toolbar and tab-strip buttons measured | `test_horizon` 06 |
| No colour-only meaning (1.4.1) | Selection = surface + mark; states use icon + words; "secure" is neutral | design rule, mark tested |
| High contrast | Horizon colours step aside under `prefers-contrast` | `HorizonHighContrastTest` |
| Forced colours | Same guard; the mark uses `SelectedItem` | Not simulable for the window in this harness (pending manual check) |
| Reduced motion | Nothing Nulavio adds moves (the window's route mark and tab labels, the sidebar launcher and its panels, Shell surfaces), and what appears after a delay still appears (new-tab fallback, list placeholders, "still loading") | `test_motion` 01–09, `test_horizon` 12, `test_window_band`, `tests/unit/test_motion_sheet.py` |
| What websites are told | By default a website is not told that the system asks for less motion or more contrast, so that the answer cannot be used to recognise the person; one setting tells sites again, and a bar offers it once when the system has either on ([ADR 0018](../adr/0018-sites-are-not-told-motion-and-contrast-preferences.md)). Nulavio's own pages and window follow the system either way. With the default, pages also scroll smoothly | `test_fingerprinting` 10, `test_privacytests` |
| Scaling 100/125/150 % and 1366×768/1920×1080 | Densities in px tokens; text in the desktop font | [UX7 matrix](screenshots/ux7/matrix.png): the window with five Nulavio pages and the assistant at 100/125/150 %, light and dark, on 1366×768 ([manifest](screenshots/ux7/manifest.json)); the October [matrix-after.png](screenshots/matrix-after.png) is kept as history |
| Keyboard | Native window navigation; Shell primary actions focused, context removal restores focus, a redraw of the assistant's items keeps focus on an item's Remove or hands it to a neighbour (#760), Ctrl+Enter sends | `test_assistant_ui`, `test_ai_ui`, `test_vault_ui`, `test_shell`, `test_assistant` (`PanelChipsTest`) |
| Screen readers | Labelled controls, answer heading, one polite start/end announcement, digit-by-digit phone comparison | DOM assertions in the Shell integration tests; manual Orca pass pending |
| Right-to-left | Logical properties only (`inset-inline-start`, `inline-size`) | `test_horizon_theme.test_rtl_safe_geometry` |
| User choice | `nulavio.horizon.enabled = false` restores upstream; installed themes keep their colours | `test_horizon` 09, 10 |

Pending: manual Orca pass, forced colours on a real high-contrast GTK theme, 125/150 % on real hardware.

## UX2 Shell component checks

The last CSS layer (`nv-accessibility`) guarantees that page/gallery composition
does not replace keyboard focus, high-contrast borders or forced-colour native
inputs. Reduced motion takes the time out of transitions and animations, including
pseudo elements and `::backdrop`, but keeps animation delays, so delayed reveals
still appear (UX7). Critical/warning/refusal signals, destructive confirmations
(`.dialog--danger`), warning and error toasts, the temporary chip and every band
cue are opaque and non-animated even when motion is allowed. Invalid fields have a 2 px critical border and an associated
text error with an octagon; colour is supplemental. Buttons preserve native
disabled semantics, and pressed controls retain a check mark and outline. A
button whose press is being handled (the look-alike warning's Continue, the new
tab's layout card) is `aria-disabled="true"`, never disabled, so it keeps the
keyboard focus; it has a busy cursor and no hover overlay, and is dimmed like a
disabled one, except while it shows the focus ring: the dimming would take the
light theme's ring to 1.95:1, so the ring stays at full contrast and turns
dashed instead. `GrayText` in forced colours (#836, #1281).

The rendered Track B gallery suite measures 1280/390 px in both themes, asserts
focus outline, invalid border, equal primary/secondary radius, and no horizontal
overflow. It separately tests 320/390 px at 200% root font, increased-contrast
focus and forced-colour native switch appearance. Baselines include failure,
refusal and critical-consent specimens. The sample controls are inert and
clearly labelled, so they cannot be mistaken for working permission controls.

The initial component evidence used a copied engine plus `dev_sync.py`;
the [integrated report](design-system.md#ux2-integrated-verification-2026-10-28) identifies the rebuilt package. Neither is
WCAG certification. Automated checks do not prove screen-reader
announcements or physical GTK theme behavior. Manual Orca and real desktop
high-contrast/125–150% checks remain pending. The integrated gallery was
repeated without baseline updates on the rebuilt package after token and
identity integration; all four comparisons were pixel-identical.

The font-enlargement fixture checks actual 320/390 px `innerWidth`; the
forced-colour capture uses browser preferences in a disposable headless window.
The captured document is 378 px wide (390 px viewport minus its scrollbar).
The state inventory also has visually hidden descriptions outside the inert
specimens, so assistive technology can read the examples without exposing fake
actions. The existing 11 px small identity initial is retained (a non-body glyph,
with the profile name beside it); `ui_lint` reports it as the one accepted warning.


## UX3A window checks

The band has a 30 px minimum rather than a fixed height. Names and state words
wrap without removing another warning; interactive controls remain at least
24 × 24 CSS px. The native toolbar order and address/security controls are
retained. Tests measure nonzero geometry, opacity 1, bounds, hit testing,
accessible names, static cues, native keyboard focus/Enter, both themes and
both native tab orientations. Requested 630 px windows remain 638 px wide in
some scaled vertical-tab scenes because of Gecko's native minimum; the
[measurements](screenshots/ux3a/geometry-pt.json) retain actual dimensions.

Temporary/private and agent/Guard combinations are checked through real
owners. The composition test uses a real registry and retained Guard findings;
separate Bridge tests cover pause and global stop. (The raw-automation state,
its marker and its endpoint handover went with raw automation, #463.) This is not evidence that Guard audits new AI Workspaces. Protection
includes a real encrypted/unlocked profile that relocks after its window ends.
The [evidence inventory](screenshots/ux3a/verification.json) distinguishes these
fixtures from real backend operations and records en/pt-BR checks.

Horizon off and an installed theme retain the safety UI while native controls
keep their own appearance. Increased contrast selects system colours; profile SVGs follow the identity
text colour, preserving the glyph on a dark system canvas (the original fixed
ink measured 1.13:1 in the reproduced case). The rendered glyph regression
keeps the 3:1 non-text minimum. Forced-
colour rules preserve border patterns and words. Gecko may exempt chrome from
document forced-colour preferences, so the headless preference check is not a
real GTK forced-colour certification. Reduced motion/transparency leave all
signals opaque and static. Fullscreen's compact line remains visible and
keyboard focus restores its controls; the native fullscreen exit button is
separately hit-tested.

Pending: physical KDE title-bar checks, Orca announcements, real GTK forced
colours/high contrast, hardware scaling and frame-time measurements.
The [rebuilt-package report](screenshots/ux3a/release-verification.json)
records the parent's 207-test local integration run (13 skips) and its
scope; remote CI on distribution Firefox is separate from that evidence.

## UX3B native group checks

The group name remains Gecko's labelled button, with its existing
`aria-expanded`, tab visibility, keyboard collapse/expand and context menu.
A decorative swatch and thin group line do not replace the selected-tab route
mark. Neutral text uses the existing primary-text tokens; all nine group
line/swatch colours use the existing contrast-checked group tokens.

The unavailable orange/purple/red radios and labels are removed together from
the rendered choice set. The currently selected legacy radio remains an honest
visible current-value exception with the original native localized colour name
and tooltip; it is never silently recoloured. Trusted native arrow input skips
unavailable colours, including wraparound and leaving a current legacy value.
The native checked accessible is queried through `nsIAccessibilityService`,
after its asynchronous tree update; focus-visible and the original label/title
are checked too. Native pointer selection, group-label keyboard navigation,
both tab orientations/themes and en-US/pt-BR are covered by
`test_horizon_groups.py`. This does not certify Orca announcements.

Horizon off, an installed theme and the engine accessibility-theme preference
restore all nine choices and the native default-colour behavior. Forced-colour
rules use the same guard; real GTK forced colours remain pending. Main-window
captures exclude native popup widgets, so editor input/accessible-state evidence
is recorded separately in the [verification inventory](screenshots/ux3b/verification.json).
No existing contrast or pixel-comparison threshold is reduced. The parent's
[real-build report](screenshots/ux3b/release-verification.json) adds actual
native popup pixels from four fresh profiles on an isolated Xvfb screen;
physical desktop/screen-reader checks remain pending.

The UX3B parent review reproduced a 1:1 text/icon contrast regression in the
Proton address-bar group action: group ink had replaced both its foreground
and background roles. The correction keeps native ink, inverse, pale and text
roles distinct. The native hover surface stays opaque and adds an underline;
focus/pressed outlines remain native. `test_horizon_groups` 11 measures all nine
colours, light/dark, Proton/Nova, normal/hover/active: 108 real action states,
text at least 4.5:1 and icons at least 3:1. Its original 1:1 failure is retained
in the parent's release evidence. The 36 new token declarations preserve all
220 previously expanded checks without changing their thresholds.


## UX3C native downloads button

The warning uses Gecko's native triangle, with an additional localized
`aria-describedby` description and its original native name/shortcut tooltip.
Other descriptions are preserved, and the owned node/reference are removed
with the last qualifying list item. The accessible tree is queried after its
asynchronous update; tests assert the actual name and full description in
pt-BR/en-US. This does not certify spoken Orca output or an announcement on
background state changes (no live region is added).

Native toolbar keyboard navigation and Enter activation are tested through
trusted key input; the focus ring belongs to `.toolbarbutton-badge-stack`,
not the outer toolbarbutton. The real target measures 36 × 44 CSS px in the
normal scene. Both themes measure the warning token against the toolbar at
≥ 3:1; the existing 256 declared checks and thresholds remain unchanged.
Native severe appearance is preserved. Reduced motion, Horizon off, an
installed theme, the accessibility-theme preference and 638 px windows keep
the warning visible and hit-testable. Real GTK forced colours/hardware scaling
remain unverified; the [inventory](screenshots/ux3c/verification.json) separates
those limits from the headless rendered/accessible-tree checks.
