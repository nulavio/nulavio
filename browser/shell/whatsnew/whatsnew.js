/* What's new in this version (#198): the installed version's packed notes, shown as text
   (textContent only), and the switch for the bar after an update. Nothing is fetched: the
   link to every version's notes opens only when clicked. */

import { localize, t } from "../lib/i18n.js";

/* Each list and the short words drawn beside its items. The part's heading says the same to a
   screen reader, once, so the words beside an item are hidden from it. */
const LISTS = {
  breaking: "whatsNewBreaking",
  action: "whatsNewAction",
  new: "whatsNewNew",
  fixed: "whatsNewFixed",
  security: "whatsNewSecurityItem",
};

function row(label, text) {
  const li = document.createElement("li");
  const kind = document.createElement("span");
  kind.className = "whatsnew__kind";
  kind.setAttribute("aria-hidden", "true");
  kind.textContent = label;
  const body = document.createElement("span");
  body.className = "whatsnew__text";
  body.textContent = text;
  li.append(kind, body);
  return li;
}

function fill(id, items) {
  const part = document.getElementById(`part-${id}`);
  const label = t(LISTS[id]);
  part.querySelector("ul").replaceChildren(...items.map(text => row(label, text)));
  part.hidden = items.length === 0;
}

function show(id, text) {
  const element = document.getElementById(id);
  element.textContent = text;
  element.hidden = false;
}

async function render() {
  localize();
  const language = browser.i18n.getUILanguage();
  const portuguese = language.toLowerCase().startsWith("pt");
  document.getElementById("history").href = portuguese ? "https://nulavio.net/novidades/" : "https://nulavio.net/en/whats-new/";
  const notes = await browser.nulavioWhatsNew.notes(language).catch(() => ({ state: "unreadable" }));
  const article = document.querySelector(".whatsnew");
  if (notes.state === "ok") {
    show("version", notes.version);
    const date = new Date(`${notes.date}T12:00:00Z`).toLocaleDateString(language, { dateStyle: "long", timeZone: "UTC" });
    document.getElementById("meta-engine").textContent = t("whatsNewEngine", [notes.firefox]);
    document.getElementById("meta-channel").textContent = notes.channel;
    document.getElementById("meta-date").textContent = date;
    document.getElementById("meta").hidden = false;
    show("summary", notes.summary);
    for (const id of Object.keys(LISTS)) {
      fill(id, notes[id] ?? []);
    }
  } else {
    show("missing-text", t(notes.state === "none" ? "whatsNewNone" : "whatsNewUnreadable"));
    document.getElementById("missing").hidden = false;
  }
  // The headline is the version; with no notes to show, the page's own name takes its place.
  article.dataset.state = notes.state === "ok" ? "ok" : "missing";
  const notice = document.getElementById("notice");
  notice.checked = (await browser.nulavioWhatsNew.setting()).notice;
  notice.addEventListener("change", () => browser.nulavioWhatsNew.setNotice(notice.checked).catch(console.error));
  article.removeAttribute("aria-busy");
}

render().catch(console.error);
