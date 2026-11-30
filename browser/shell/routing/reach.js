/* How a held-link page (ask, blocked) sends its link to the profile the person chose: "Open in …", "Try again"
   and "Unlock and open" alike (#1040 review). Always through routing's openIn first, which settles an interrupted
   protection beside that profile (NulavioProfiles.settledForLaunch) and refuses one it cannot settle
   ("migrating"). Only a profile openIn has just read as locked gets its unlock page, which opens the link once
   unlocked: that page's `status` reaches the launcher's undo, which takes a file or a link at the staging path for
   the profile's files (#1032), so it never opens for a profile routing refused. Any other failure is the caller's
   to show. */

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
