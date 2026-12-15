/* The page shown instead of a locked profile (S6). It unlocks with the
   profile's own methods (password, this computer's login, recovery code),
   then opens the profile, with the address that was held back if there was
   one. The address is shown as text and never loaded here. It is not taken
   from this page's own address, which any installed extension can open with
   parameters of its choosing: the page gets an id (`h`) and reads the link
   and its profile back from the routing module, with the directory that
   profile had when the link was held: every Vault call here carries it, so a
   new profile that got the id since is refused as gone (#1105). A bare `p`
   names a profile to unlock, with no link: the page binds itself to the
   directory its first read of that profile found (#1169). States are on
   <body data-state>: loading, idle, unlocking, unlocked, error,
   device-unavailable, recovery-required, storage-unavailable, not-locked. */

import { localize, t } from "../lib/i18n.js";
import { recoveryGuide } from "../lib/recovery-guide.mjs";
import { qrSvg } from "../lib/qr.js";
import { closeOwnTabSoon } from "../lib/tabs.js";
import { announce, chip, errorText, h } from "../lib/ui.js";

const vault = browser.nulavioVault;
const params = new URLSearchParams(location.search);
let profileId = Number(params.get("p"));
let url = null;
// The held profile's directory (#1105), or with no held link the one the first `status` read (#1169): every Vault call
// and "Open" carry it. Undefined only until that first read, as the Vault's calls take it.
let profilePath;
const byId = id => document.getElementById(id);

let profile = null;

function webUrl(raw) {
  try {
    const parsed = new URL(raw ?? "");
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed : null;
  } catch {
    return null;
  }
}

function setState(state, message = "", level = "info", error = null) {
  guide.hidden = !["staging-refused", "staging-unproven", "profile-folder-refused", "staging-mounted-inside"].includes(error?.message ?? error);
  guideFeedback.textContent = "";
  document.body.dataset.state = state;
  announce(message, level);
}

function busy(on) {
  for (const control of document.querySelectorAll("input, button")) {
    control.disabled = on;
  }
}

/* A refused secret marks its field (the 2 px critical edge of accessibility.md) and the status line
   under the form is the field's description, so a screen reader hears the reason with the field.
   The mark and the message belong to that attempt: they go when the person types again or moves
   to the other form, where a message about the first field would be wrong. */
function clearRefusal() {
  for (const id of ["password", "recovery"]) {
    byId(id).removeAttribute("aria-invalid");
  }
  if (document.body.dataset.state === "error") {
    setState("idle");
  }
}

function showRecovery(show) {
  clearRefusal();
  byId("recovery-form").hidden = !show;
  byId("password-form").hidden = show || !profile.methods.some(m => m.method === "password");
  byId("alternatives").hidden = show;
  (show ? byId("recovery") : byId("password"))?.focus();
}

function closeSoon() {
  // Long enough to read when the profile locks again (the success message says it). In a window's
  // only tab, the window stays open on a new tab (lib/tabs.js).
  closeOwnTabSoon(2500);
}

// A recovery code replacement left unfinished is settled by the unlock (#187); the page says which
// way, and stays until it is closed so that can be read.
const SETTLED = { finished: "vaultRecoveryFinished", undone: "vaultRecoveryUndone", unsettled: "vaultRecoveryUnsettled", unknown: "vaultRecoveryUnknown" };

/** The words for what the unlock settled, or "" when it settled nothing. */
function settledWords(settled, warning) {
  const note = SETTLED[settled];
  if (!note) {
    return "";
  }
  const unrecorded = warning === "not-recorded" ? ` ${t("err_not_recorded")}` : "";
  return ` ${t(note)}${unrecorded}`;
}

async function unlocked(settled, warning) {
  const note = settledWords(settled, warning);
  if (note) {
    setState("unlocked", `${t("vaultUnlocked", [profile.name])}${note}`, "warn");
    return;
  }
  setState("unlocked", t("vaultUnlocked", [profile.name]), "ok");
  closeSoon();
}

/* The unlock worked and the window after it was refused (#1389): the Vault answers that refusal (`refused`) instead
   of failing, so the page does not say it as a failed unlock. showFailure() says it, with what the unlock settled. */
const afterUnlock = ({ refused, settled, warning }) =>
  Object.assign(new Error(refused), { unlocked: { settled, warning } });

async function attempt(method, secret = null) {
  setState("unlocking", t("vaultUnlocking"), "progress");
  busy(true);
  let result;
  try {
    result = await vault.unlock(profileId, method, secret ?? undefined, url?.href, profilePath);
  } catch (e) {
    busy(false);
    const code = String(e?.message ?? e);
    if (code === "keyring-missing" || code === "keyring-unavailable") {
      setState("device-unavailable", t("vaultKeyringUnavailable"), "error");
      (byId("password-form").hidden ? byId("recovery") : byId("password"))?.focus();
    } else if (code === "wrong-secret" || code === "wrong-key") {
      setState("error", t(method === "recovery-code" ? "vaultWrongRecovery" : "vaultWrongPassword"), "error");
      const field = method === "recovery-code" ? byId("recovery") : byId("password");
      field.value = "";
      field.setAttribute("aria-invalid", "true");
      field.focus();
    } else if (code === "recovery-code-malformed") {
      setState("error", t("vaultRecoveryMalformed"), "error");
      byId("recovery").setAttribute("aria-invalid", "true");
      byId("recovery").focus();
    } else {
      await showFailure(e);
    }
    return;
  }
  if (result.refused) {
    busy(false); // no field is marked: the secret was right
    await showFailure(afterUnlock(result));
    return;
  }
  await unlocked(result.settled, result.warning);
}

// -- unlock with the phone (Nulavio Companion, S11) ------------------------------------------

let phoneSession = null;
let phoneTimer = null;
const PHONE_ENDINGS = {
  declined: "vaultPhoneDeclined",
  expired: "vaultPhoneExpired",
  unreachable: "vaultPhoneUnreachable",
  cancelled: "vaultPhoneCancelled",
  gone: "vaultPhoneCancelled",
};
const PHONE_LEVELS = { declined: "warn", expired: "warn", cancelled: "info", gone: "info" };

function showPhone(show) {
  byId("phone-panel").hidden = !show;
  byId("password-form").hidden = show || !profile.methods.some(m => m.method === "password");
  byId("alternatives").hidden = show;
  if (!show) {
    clearInterval(phoneTimer);
    phoneTimer = null;
    phoneSession = null;
  }
}

async function phonePoll() {
  const status = await browser.nulavioVault.phoneSession(phoneSession, "status");
  if (status.state === "approve-on-phone") {
    if (document.body.dataset.state !== "unlocking") { // polled every second: announce the change once
      byId("phone-qr").hidden = true;
      byId("phone-hint").textContent = t("vaultPhoneApprove");
      setState("unlocking", t("vaultPhoneWaitingApproval"), "progress");
    }
  } else if (status.state === "unlocked") {
    showPhone(false);
    const opened = await vault.phoneOpen(profileId, url?.href, profilePath);
    if (opened.refused) {
      await showFailure(afterUnlock({ ...status, refused: opened.refused }));
      return;
    }
    await unlocked(status.settled, status.warning);
  } else if (PHONE_ENDINGS[status.state] || status.state === "failed") {
    showPhone(false);
    if (status.state === "failed") {
      await showFailure(new Error(status.error), status.error === "not-found" ? "error" : "device-unavailable");
      return;
    }
    // Declined or expired on the phone is not a failure of this page; cancelled is just information.
    const level = PHONE_LEVELS[status.state] ?? "error";
    setState("device-unavailable", t(PHONE_ENDINGS[status.state]), level);
  }
}

/* One start at a time (#844): each starts a helper whose request replaces the profile's earlier one, so a second
   press while the first was pending showed whichever answer came last, maybe a QR already replaced. While a start is
   pending, "Use phone" is aria-disabled and another press does nothing; it is not disabled, so the keyboard focus
   stays on it (#836). Usable again once the start answers, either way. */
let phoneStarting = false;

async function startPhone() {
  if (phoneStarting) {
    return;
  }
  phoneStarting = true;
  const button = byId("use-phone");
  button?.setAttribute("aria-disabled", "true");
  setState("unlocking", t("vaultPhoneStarting"), "progress");
  try {
    const started = await vault
      .phoneStart(profileId, "unlock", profilePath === undefined ? undefined : { path: profilePath })
      .finally(() => {
        phoneStarting = false;
        button?.removeAttribute("aria-disabled");
      });
    phoneSession = started.session;
    byId("phone-qr").replaceChildren(qrSvg(started.qr, t("phoneQrLabel"), started.code));
    byId("phone-qr").hidden = false;
    byId("phone-hint").textContent = t("vaultPhoneScan");
    showPhone(true);
    setState("waiting", t("phoneScanStatus"), "progress"); // the hint above already says what to do
    phoneTimer = setInterval(() => phonePoll().catch(e => showFailure(e)), 1000);
  } catch (e) {
    await showFailure(e);
  }
}

/** The held link this page was opened for, if the routing module has it: its profile and address win. */
async function heldLink() {
  const id = params.get("h");
  const held = id ? await browser.nulavioRouting.held(id, "vault/unlock.html").catch(() => null) : null;
  if (held && Number.isInteger(held.p)) {
    profileId = held.p;
    url = webUrl(held.u);
    profilePath = typeof held.path === "string" ? held.path : undefined;
  }
}

async function render() {
  const capabilities = await vault.capabilities();
  if (!capabilities.storage || !capabilities.sodium) {
    byId("headline").textContent = t("vaultUnavailableHeadline");
    setState("storage-unavailable", t("vaultStorageMissing"), "error");
    return;
  }
  profile = await vault.status(profileId, profilePath);
  // A bare `p` (the popup, Settings, a new profile) names a profile by id alone: the page binds itself to the directory
  // this first read found (#1169). A profile deleted, and its id given to a new one, after that (while the helper
  // unlocks, the phone is asked, or before "Open" is pressed) is then refused as "not-found" and shown as gone, never
  // as the new profile, not locked, with its "Open".
  if (profilePath === undefined && typeof profile.path === "string") {
    profilePath = profile.path;
  }
  byId("who").replaceChildren(chip(profile, "lg"), h("span", { class: "popup__name", text: profile.name }));
  if (url) {
    byId("url").textContent = url.href;
    byId("url").hidden = false;
  }
  if (!profile.encrypted || !profile.locked) {
    notLocked();
    setState("not-locked");
    return;
  }
  // Its own headline: read again after "Open" was refused as locked (#1062), the "not locked" one is no longer true.
  byId("headline").textContent = t("vaultLockedHeadline");
  byId("explain").textContent = url ? t("vaultExplainLink", [profile.name, url.host]) : t("vaultExplain", [profile.name]);
  const kinds = new Set(profile.methods.map(m => m.method));
  byId("password-form").hidden = !kinds.has("password");
  const alternatives = [];
  if (kinds.has("phone") && capabilities.phone) {
    const onclick = () => startPhone();
    alternatives.push(h("button", { class: "button button--secondary", type: "button", id: "use-phone", text: t("vaultUsePhone"), onclick }));
  }
  if (kinds.has("os-keyring")) {
    const onclick = () => attempt("os-keyring");
    alternatives.push(h("button", { class: "button button--secondary", type: "button", id: "use-keyring", text: t("vaultUseKeyring"), onclick }));
  }
  if (kinds.has("recovery-code")) {
    const onclick = () => showRecovery(true);
    alternatives.push(h("button", { class: "button button--quiet", type: "button", id: "use-recovery", text: t("vaultUseRecovery"), onclick }));
  }
  byId("alternatives").replaceChildren(...alternatives);
  if (!kinds.has("password") && !kinds.has("os-keyring") && !kinds.has("phone")) {
    showRecovery(true);
    setState("recovery-required", t("vaultRecoveryRequired"), "warn");
    return;
  }
  setState("idle");
  (kinds.has("password") ? byId("password") : byId("use-phone") ?? byId("use-keyring"))?.focus();
}

/* The profile is not locked: its "Open" button, and no field for a secret. On load nothing else is shown; read again
   after an unlock whose window was refused (#1389), the forms and the phone's panel shown for the unlock go. */
function notLocked() {
  byId("headline").textContent = t("vaultNotLockedHeadline", [profile.name]);
  byId("explain").textContent = t("vaultNotLocked");
  for (const id of ["password-form", "recovery-form", "phone-panel"]) {
    byId(id).hidden = true;
  }
  // A refusal is said here, not dropped: switchTo() fails with "migrating" for a protection it cannot settle (#1043),
  // with the code of an entry refused at the staging path (#1186; the recovery guide is offered for it),
  // and with "locked" for a profile locked since this was shown, whose methods the page then shows (#1062). Bound to a
  // directory, with no link too: a profile that got the id since is refused as "not-found", and shown as gone (#1169).
  const open = () =>
    (url ? browser.nulavioRouting.openIn(profileId, url.href, profilePath) : browser.nulavioProfiles.switchTo(profileId, profilePath)).then(
      closeSoon,
      e => showFailure(e)
    );
  byId("alternatives").replaceChildren(
    h("button", { class: "button button--primary", type: "button", text: t("vaultOpenProfile", [profile.name]), onclick: open })
  );
  byId("alternatives").hidden = false;
}

byId("password-form").addEventListener("submit", event => {
  event.preventDefault();
  attempt("password", byId("password").value);
});
byId("recovery-form").addEventListener("submit", event => {
  event.preventDefault();
  attempt("recovery-code", byId("recovery").value);
});
byId("recovery-back").addEventListener("click", () => showRecovery(false));
for (const id of ["password", "recovery"]) {
  byId(id).addEventListener("input", clearRefusal);
}
byId("phone-cancel").addEventListener("click", () => {
  if (phoneSession) {
    browser.nulavioVault.phoneSession(phoneSession, "cancel").catch(() => null);
  }
  showPhone(false);
  setState("idle");
});

const UNAVAILABLE = new Set(["tools-missing", "storage-unavailable", "helper-failed"]);

const isGone = e => String(e?.message ?? e) === "not-found";
// "Open" was refused because the profile was locked after the page showed it as not locked (#1062).
const isLocked = e => String(e?.message ?? e) === "locked";
// The held link's send refused its profile: deleted, or its id now names a new one (#1105).
const isRefused = e => String(e?.message ?? e) === "invalid-profile";

/** The words for a failure after the page loaded. `not-found` is the profile or one of its ways to unlock, and the
    code does not say which: the page is read again, and what it finds says. The profile is gone: the page says what
    it says on load and leaves nothing to type into. A way is gone: the page now shows what is left (#547). A send
    the profile was refused for is read again the same way, so a profile that is gone leaves no "Open" to retry. A send
    refused as "locked" is read again too: the page shows the locked state with its unlock methods, as it does on load,
    without a reload (#1062). The refusal is said unless it was the Open button's and the profile now reads as locked,
    which the page then shows: after an unlock (the profile locked again before it opened), it is said. Any other
    refusal of the window after an unlock (`unlocked` on the error, #1389) is said after the words that the profile is
    unlocked, once it is read again and reads as not locked; when it cannot be read again, the page does not say that. */
async function showFailure(e, state = "error") {
  if (e?.unlocked && !isLocked(e) && !isGone(e) && !isRefused(e)) {
    await refusedAfterUnlock(e, state);
    return;
  }
  if (isLocked(e)) {
    // Shown with its Open button: an unlock and its open (attempt(), the phone) end here too, and say it.
    const opening = !profile.encrypted || !profile.locked;
    const failed = await render().then(
      () => null,
      again => again
    );
    if (failed) {
      if (isGone(failed)) {
        unreadable(failed);
      } else {
        setState(state, errorText(failed), "error", failed);
      }
    } else if (!opening || !profile.encrypted || !profile.locked) {
      setState(state, errorText(e), "error", e);
    }
    return;
  }
  if (!isGone(e) && !isRefused(e)) {
    setState(state, errorText(e), "error", e);
    return;
  }
  try {
    await render();
  } catch (again) {
    if (isGone(again)) {
      unreadable(again);
      return;
    }
    setState(state, errorText(again), "error", again);
    return;
  }
  setState(state, isRefused(e) ? errorText(e) : t("vaultMethodGone"), "error");
}

/* #1389: unlocked, then its window was refused. The profile is read again: one that reads as not locked is shown as
   such, with its Open button and no field for a secret, and the page says it is unlocked before the refusal. One that
   reads as locked again says only the refusal, as the locked one does in showFailure(); one that is gone says so. One
   that cannot be read now (its `status` refused, say, by the same entry at the staging path, which a lock request goes
   on past while it closes the profile) is not drawn in a state the engine did not report: neither "unlocked" with its
   Open button nor locked with its fields. The page says that the unlock went through, that the window was refused and
   that the profile could not be read again, and offers to read it again, which runs this again. */
async function refusedAfterUnlock(e, state) {
  const failed = await render().then(
    () => null,
    again => again
  );
  if (failed && isGone(failed)) {
    unreadable(failed);
    return;
  }
  if (!failed && profile.encrypted && profile.locked) {
    setState(state, errorText(e), "error", e);
    return;
  }
  // Not "already open or not protected" (nor "locked", when it cannot be read): the status line says what happened.
  // The secret did its work: not kept.
  byId("explain").textContent = "";
  for (const id of ["password", "recovery"]) {
    byId(id).value = "";
  }
  if (failed) {
    byId("headline").textContent = t("vaultUnreadHeadline");
    for (const id of ["password-form", "recovery-form", "phone-panel"]) {
      byId(id).hidden = true;
    }
    const onclick = () => refusedAfterUnlock(e, state);
    byId("alternatives").replaceChildren(h("button", { class: "button button--secondary", type: "button", text: t("vaultReadAgain"), onclick }));
    byId("alternatives").hidden = false;
  }
  byId("alternatives").children[0]?.focus(); // its Open button, or "Check again", where the hidden form had the focus
  const lead = t(failed ? "vaultUnlockedNotReadAgain" : "vaultUnlockedNotOpened", [profile.name]);
  // A refusal with no words of its own (an uncoded error, answered as "unexpected"; a code with no message) would read
  // "Something went wrong. Nothing was changed.", untrue of an unlock that just changed the profile's state.
  const said = errorText(e);
  const why = said === t("err_unexpected") ? t("vaultNotOpenedUnexpected") : said;
  setState(state, `${lead} ${why}${settledWords(e.unlocked.settled, e.unlocked.warning)}`, "error", e);
}

/* The profile could not be read (it was deleted, or the read failed): the page says that, not
   "locked", and leaves no field to type a secret into (audit 2026-11 S-01). */
function unreadable(e) {
  const gone = isGone(e);
  clearInterval(phoneTimer); // nothing to poll for any more
  phoneTimer = null;
  phoneSession = null;
  byId("headline").textContent = t(gone ? "vaultGoneHeadline" : "vaultUnreadHeadline");
  for (const id of ["explain", "url", "password-form", "recovery-form", "phone-panel", "alternatives"]) {
    byId(id).hidden = true;
  }
  document.querySelector("details.why").hidden = true;
  document.body.dataset.secret = "none"; // no field left: pages.css takes the "look at the band first" line away
  setState("error", gone ? t("vaultGone") : errorText(e), "error", e);
}

localize();
const guide = byId("recovery-guide");
const [guideButton, guideFeedback] = recoveryGuide(document, t("vaultCopyGuide"), t("vaultGuideCopied"), t("vaultGuideCopyFailed"));
guideButton.className = "button button--secondary";
guide.append(guideButton, guideFeedback);
heldLink()
  .then(render)
  .catch(e => {
    if (UNAVAILABLE.has(String(e?.message))) {
      byId("headline").textContent = t("vaultUnavailableHeadline");
      setState("storage-unavailable", t("vaultStorageMissing"), "error");
    } else {
      unreadable(e);
    }
  })
  .finally(() => {
    document.documentElement.dataset.ready = "true";
  });
