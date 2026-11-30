/* How a held-link page (ask, blocked) sends its link to the profile the person chose: "Open in …", "Try again"
   and "Unlock and open" alike (#1040 review). Always through routing's openIn first, which settles an interrupted
   protection beside that profile (NulavioProfiles.settledForLaunch) and refuses one it cannot settle
   ("migrating"). Only a profile openIn has just read as locked gets its unlock page, which opens the link once
   unlocked: that page's `status` reaches the launcher's undo, which takes a file or a link at the staging path for
   the profile's files (#1032), so it never opens for a profile routing refused. Any other failure is the caller's
   to show.

   `path`: the directory of the profile the page named, or null (#1105, #1075). Both calls carry it, so a new profile
   that got that profile's id since is refused as gone ("invalid-profile"), and gets neither the link nor, when it is
   locked, its unlock page with the link. */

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
