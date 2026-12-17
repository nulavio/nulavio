# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

## The engine's profile chooser (about:profilemanager), with protected profiles (#43).
## The same words as the Shell's unlock page (_locales: vault*).

nulavio-chooser-locked = Locked
nulavio-chooser-headline = This profile is locked
nulavio-chooser-explain = { $profile } keeps its files encrypted until you unlock it.
nulavio-chooser-password = Profile password
nulavio-chooser-recovery = Recovery code
nulavio-chooser-unlock = Unlock
nulavio-chooser-unlock-recovery = Unlock with recovery code
nulavio-chooser-use-keyring = Use my computer login
nulavio-chooser-use-recovery = Use the recovery code
nulavio-chooser-cancel = Cancel
nulavio-chooser-back = Back
nulavio-chooser-open = Open { $profile }
nulavio-chooser-unlocking = Unlocking…
nulavio-chooser-no-master-key = Nulavio has no master key: without one of this profile's ways to unlock it, nobody can open it, including Nulavio.
nulavio-chooser-wrong-password = That password did not unlock the profile.
nulavio-chooser-wrong-recovery = That recovery code did not unlock the profile.
nulavio-chooser-recovery-malformed = A recovery code has 28 letters and digits, in 7 groups of 4.
nulavio-chooser-recovery-required = This profile has no other way to unlock it now. Type its recovery code below.
nulavio-chooser-keyring-unavailable = Your computer login could not unlock it (the system keyring is not available or no longer has the key). Use the password or the recovery code.
nulavio-chooser-unavailable-headline = Protected profiles are not available
nulavio-chooser-storage-missing = This computer is missing what protected profiles need (gocryptfs and FUSE, or libsodium). Install them, then try again.
nulavio-chooser-gone-headline = This profile no longer exists
nulavio-chooser-gone = It may have been deleted. Nothing was changed.
nulavio-chooser-unread-headline = This profile could not be read
nulavio-chooser-unexpected = Something went wrong. Nothing was changed.
nulavio-chooser-left-open = This profile did not pass Nulavio's check as it was unlocked, and Nulavio could not lock it again after that, so it was left unlocked. Lock the profile, or check what is mounted at its folder.
nulavio-chooser-recovery-finished = A recovery code replacement left unfinished earlier is now finished: the new code opens this profile, the previous one no longer does.
nulavio-chooser-recovery-undone = A recovery code replacement left unfinished earlier was undone: the previous code still opens this profile, the new one does not. To get a new one, replace it again under the profile's unlock methods.
nulavio-chooser-recovery-unsettled = A recovery code replacement left unfinished earlier could not be settled now: both codes still open this profile. It is tried again the next time the profile is unlocked from locked.
nulavio-chooser-recovery-unknown = A recovery code replacement left unfinished earlier may or may not have been settled: the key file could not be written or read back. The profile's unlock methods show which recovery code it has.
nulavio-chooser-not-recorded = The change was saved, but could not be recorded inside the profile. Lock the profile if it is open, then unlock it once to record it.
nulavio-chooser-locked-again = The profile locked again while this was waiting. Unlock it again.
nulavio-chooser-open-unread = Nulavio could not tell whether this profile is still unlocked, so it did not open it.
nulavio-chooser-must-choose = Every profile has a password: Nulavio shows this window every time it starts.
nulavio-chooser-agent-headline = An agent uses this window
nulavio-chooser-agent-window = Open other profiles from one of your own windows. Nothing was changed.
nulavio-chooser-migrating-headline = Protecting this profile is not finished
nulavio-chooser-migrating = Its files are still set aside: a protection is running, or one was stopped and could not be settled now. It is not started until that is done. Try again in a moment.
nulavio-chooser-staging-refused-headline = This profile was not opened
nulavio-chooser-staging-refused = Nothing was deleted. { $entry } was not recognized as this profile's files set aside by a protection, so Nulavio left everything as it is. If no protection of this profile was interrupted, first unmount { $entry } if something is mounted on it; then move it away, keep it, and try again. If one was, or you do not know, move nothing and see “An interrupted protection” in Nulavio's Vault documentation (https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection).
nulavio-chooser-staging-unproven-headline = This profile was not opened
nulavio-chooser-staging-unproven = Nothing was deleted. The records on { $entry } match this profile's interrupted protection, but the protected copy beside it (the folder whose name ends in .vault) could not be shown to be complete, so Nulavio left both as they are. Keep both folders and move neither: { $entry } may hold the only copy of the profile's files that opens. See “An interrupted protection” in Nulavio's Vault documentation (https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection).
nulavio-chooser-profile-folder-refused-headline = This profile was not opened
nulavio-chooser-profile-folder-refused = Nothing was deleted. In place of this profile's folder, { $folder } is a file, a link or a folder of another user's, which no protection leaves there, so { $entry } beside it was not taken for this profile's files set aside by a protection, and Nulavio left everything as it is. Moving { $entry } away does not fix { $folder }: move nothing, and see “An interrupted protection” in Nulavio's Vault documentation (https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection).
nulavio-chooser-staging-mounted-inside-headline = This profile was not opened
nulavio-chooser-staging-mounted-inside = Nothing was deleted. { $entry } has a file system mounted at a folder inside it, so it was not settled as this profile's files set aside by a protection, and Nulavio left everything as it is. Move nothing, the mount included, and see “An interrupted protection” in Nulavio's Vault documentation (https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection).
nulavio-chooser-other-mount-headline = This profile was not opened
nulavio-chooser-other-mount = Another file system (a network folder or a bind mount, say) is mounted on this profile's folder, { $folder }, so Nulavio did not open the profile. Nothing was changed. Unmount what is mounted on { $folder }, then try again.
nulavio-chooser-busy-headline = This profile was not opened
nulavio-chooser-busy = Another change to this profile is in progress (it may be locking), so Nulavio did not open it. Nothing was changed. Try again in a moment.
nulavio-chooser-helper-failed-headline = This profile was not opened
nulavio-chooser-helper-failed = The Nulavio tools did not answer, so Nulavio did not open this profile. Nothing was changed. Try again.
nulavio-chooser-copy-guide = Copy recovery guide address
nulavio-chooser-guide-copied = Address copied.
nulavio-chooser-guide-copy-failed = Could not copy the address.
