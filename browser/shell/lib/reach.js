/* How a held-link page (ask, blocked) sends its link to the profile the person chose: "Open in …", "Try again"
   and "Unlock and open" alike (#1040 review). Always through routing's openIn first, which settles an interrupted
   protection beside that profile (NulavioProfiles.settledForLaunch) and refuses one it cannot settle
   ("migrating", or the code of an entry refused at the staging path, #1186). Only a profile openIn has just read
   as locked gets its unlock page, which opens the link once unlocked: that page's `status` reaches the launcher's
   undo, which takes a file or a link at the staging path for the profile's files (#1032), so it never opens for a
   profile routing refused. Any other failure is the caller's to show. In lib/ since #1067, so that the background
   page imports it too: the variant for a distribution Firefox (scripts/build/make_shell.py) leaves routing/ out,
   and calls neither function there (no nulavioRouting).

   `path`: the directory of the profile the page or the menu's item named, or null (#1105, #1075). Both calls carry
   it, so a new profile that got that profile's id since is refused as gone ("invalid-profile" from openIn,
   "not-found" from the unlock page), and gets neither the link nor, when it is locked, its unlock page with the link. */

export async function openOrUnlock(profileId, href, path = null) {
  const { nulavioRouting: routing, nulavioVault: vault } = browser;
  const checked = path === null ? [] : [path];
  try {
    await routing.openIn(profileId, href, ...checked);
  } catch (e) {
    if (e?.message !== "locked" || !vault) {
      throw e;
    }
    await vault.openUnlockPage(profileId, href, ...checked);
  }
}

/* The link menu's "Open link in profile" (background.js, #1067): the same send, so a profile routing refuses gets no
   unlock page there either. A refusal was only logged, and the person's click did nothing: it is shown now in the
   window that tab is in by then (only logged if it was closed meanwhile), with the message the pages show for it (err_*, lib/ui.js errorText). A
   message that is not one of the Shell's codes is sent as "unexpected", which showRefusal's schema takes. `path`: the
   directory the menu's item names (#1105); a refusal because that profile is gone or its id now names another
   ("invalid-profile", "not-found") is shown like any other (err_invalid_profile, err_not_found). */

const CODE = /^[a-z][a-z-]{0,63}$/;

export async function openFromLinkMenu(profileId, href, tabId, path = null) {
  try {
    await openOrUnlock(profileId, href, path);
  } catch (e) {
    console.error(e);
    if (!Number.isInteger(tabId)) {
      return;
    }
    const code = CODE.test(String(e?.message)) ? e.message : "unexpected";
    await browser.nulavioRouting.showRefusal(tabId, code).catch(console.error);
  }
}
