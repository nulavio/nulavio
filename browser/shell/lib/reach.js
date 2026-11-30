/* How a held-link page (ask, blocked) sends its link to the profile the person chose: "Open in …", "Try again"
   and "Unlock and open" alike (#1040 review). Always through routing's openIn first, which settles an interrupted
   protection beside that profile (NulavioProfiles.settledForLaunch) and refuses one it cannot settle
   ("migrating"). Only a profile openIn has just read as locked gets its unlock page, which opens the link once
   unlocked: that page's `status` reaches the launcher's undo, which takes a file or a link at the staging path for
   the profile's files (#1032), so it never opens for a profile routing refused. Any other failure is the caller's
   to show. In lib/ since #1067, so that the background page imports it too: the variant for a distribution Firefox
   (scripts/build/make_shell.py) leaves routing/ out, and calls neither function there (no nulavioRouting). */

export async function openOrUnlock(profileId, href) {
  const { nulavioRouting: routing, nulavioVault: vault } = browser;
  try {
    await routing.openIn(profileId, href);
  } catch (e) {
    if (e?.message !== "locked" || !vault) {
      throw e;
    }
    await vault.openUnlockPage(profileId, href);
  }
}

/* The link menu's "Open link in profile" (background.js, #1067): the same send, so a profile routing refuses gets no
   unlock page there either. A refusal was only logged, and the person's click did nothing: it is shown now in the
   window that tab is in by then (only logged if it was closed meanwhile), with the message the pages show for it (err_*, lib/ui.js errorText). A
   message that is not one of the Shell's codes is sent as "unexpected", which showRefusal's schema takes. */

const CODE = /^[a-z][a-z-]{0,63}$/;

export async function openFromLinkMenu(profileId, href, tabId) {
  try {
    await openOrUnlock(profileId, href);
  } catch (e) {
    console.error(e);
    if (!Number.isInteger(tabId)) {
      return;
    }
    const code = CODE.test(String(e?.message)) ? e.message : "unexpected";
    await browser.nulavioRouting.showRefusal(tabId, code).catch(console.error);
  }
}
