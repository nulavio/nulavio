# Changelog

Published release notes are recorded below automatically through a pull request. Earlier releases and security details:

- **[GitHub releases](https://github.com/nulavio/nulavio/releases)**: what each version brings, how to install or update it, and the signing key's fingerprint.
- **[Security changelog](docs/security/changelog.md)**: for each version, the Firefox release inside it and Mozilla's advisories it ships, how long it took to ship after Mozilla's release, and the weaknesses fixed in Nulavio's own code, with what a user should do, if anything. Security advisories for Nulavio's own code are on the [Security tab](https://github.com/nulavio/nulavio/security/advisories).

Versions are `<Firefox version>-<Nulavio release>`, for example `160.0-0.2`: the Firefox release inside, then Nulavio's revision of it. Each version is a git tag (`v160.0-0.2`).

Update an installed Nulavio with `sudo dnf upgrade nulavio`. Only the latest release receives fixes ([SECURITY.md](SECURITY.md#supported-versions)).

<!-- releases -->

<!-- release:v162.0.2-0.1 -->
## [162.0.2-0.1](https://github.com/nulavio/nulavio/releases/tag/v162.0.2-0.1) — 2027-01-02

Nulavio 162.0.2-0.1, built from Firefox 162.0.2 (commit 647b4810619b).

### What's new

The alpha moves to Firefox 162.0.2, which fixes crashing tabs, blank pages and Hebrew and Arabic text. New profiles get uBlock Origin 1.78.2, which fixes a security flaw in the extension.

#### Fixes

- The engine moves to Firefox 162.0.2. Mozilla published no security advisory for this version.
- Tabs no longer crash on sites with certain SVG text effects, and some sites no longer show a blank page after you follow a link.
- Hebrew and Arabic text shows its letters in the right order again on X and YouTube. Incoming calls work again in some web phone systems.
- Deleting many history entries at once in the Library no longer crashes the browser.
- New profiles install uBlock Origin 1.78.2, which fixes a security flaw in 1.77.4 and holds page requests better while it loads its lists. In existing profiles the extension updates itself.
- In a new profile, the new tab no longer says that no filter is installed while uBlock Origin is still starting.
- The Customize panel closes when its link opens Nulavio's Settings.
- Nulavio Companion 0.2.4 reads the pairing QR code with a newer version of its library, which checks its input better.

In Portuguese and English: https://nulavio.net/novidades/162.0.2-0.1/ and https://nulavio.net/en/whats-new/162.0.2-0.1/

### Features

- release: kms\_setup.sh --check reads the signing account first (#1578) ([c75c445ef6f1](https://github.com/nulavio/nulavio/commit/c75c445ef6f1bb7633679992bb076e65fde7953b))

### Fixes

- shell: the Customize panel closes once its Settings link opens Settings (#1581) ([69e1161e8993](https://github.com/nulavio/nulavio/commit/69e1161e8993dce2305bdd27bab3411d67fef752))
- brand: validate resolved colours before generating files (#1584) ([156b9541a0a0](https://github.com/nulavio/nulavio/commit/156b9541a0a0c3bf57272a19448882e2699bef21))
- security: limit local secret scans to HEAD and the index (#1586) ([7dab0f9db675](https://github.com/nulavio/nulavio/commit/7dab0f9db67542c58246c8c99f75a5b70dfc2654))
- deps: clear the dependency gate: uBlock Origin 1.78.2, four extensions, Gradle build tools (#1594) ([6bdc06a2ea3e](https://github.com/nulavio/nulavio/commit/6bdc06a2ea3ed50088e1446d9f1741306889c9d4))
- shell: read the content filter again when it is still starting (#1602) ([c4dd0f243d43](https://github.com/nulavio/nulavio/commit/c4dd0f243d430a34c889791f2f3f21976cccc2d5))

### Documentation

- security: 162.0.1-0.1 published 60.4 h after Firefox 162.0.1 (#1574) ([08de2fc6c8cb](https://github.com/nulavio/nulavio/commit/08de2fc6c8cb573ca00974a3096b97ff9d667d6b))
- site: uBlock Origin's first install checks the hash since 162.0.1-0.1 (#1577) ([a838858cba5b](https://github.com/nulavio/nulavio/commit/a838858cba5b22661a4d061c55264dffda8dcc25))
- perf: measure the Shell share of the startup gap (#1587) ([b6d7d8a92e77](https://github.com/nulavio/nulavio/commit/b6d7d8a92e774af742ee7924dab617a037ee6955))

### Tests

- site: verify\_live checks the deployed media's type and nosniff (#1580) ([cbb2e1f54cc9](https://github.com/nulavio/nulavio/commit/cbb2e1f54cc9cee9c977074b9bd6c4ae7bb8a7c7))
- launcher: isolate the temporary profile locale (#1583) ([5b6a475e6422](https://github.com/nulavio/nulavio/commit/5b6a475e6422c0899c3f26999628d1bc2dd96247))
- chooser: open the unlocked profile after the recovery note (#1585) ([569dca22b105](https://github.com/nulavio/nulavio/commit/569dca22b10514a9299168bd15fb2e4715ca0e5a))
- chooser: ask for a fork server child only where the engine has one (#1595) ([62ca5800c1da](https://github.com/nulavio/nulavio/commit/62ca5800c1da2e447b656cfb5c6af777a7f5065a))
- ai: only the approver's thread plays the person in the cancelled-answer test (#1599) ([9cd4eb1e4007](https://github.com/nulavio/nulavio/commit/9cd4eb1e40076732621676b092fce0265652872a))
- shell: the copied-link test puts the tracking parameters on after the page loads (#1605) ([647b4810619b](https://github.com/nulavio/nulavio/commit/647b4810619bf22ff03ab71dbc41347623d8a3d2))

### Maintenance

- release: record v162.0.1-0.1 (#1573) ([d2440556032e](https://github.com/nulavio/nulavio/commit/d2440556032e12daaa33c648b006552a63e32fa3))

### Build and CI

- deps: ZXing 3.6.0 and Gradle 9.9.4 for the Companion (#1597) ([075cf8d34e63](https://github.com/nulavio/nulavio/commit/075cf8d34e638394529dd89f0fb874b7ed9891e1))
- deps: January's updates of the actions, Python tools and wrangler (#1600) ([d2c1f282aaa3](https://github.com/nulavio/nulavio/commit/d2c1f282aaa3f3c0d4b7c6d1b046df8fc6ec3c55))
- engine: prepare the alpha for Firefox 162.0.2 (#1604) ([9b3a13905f36](https://github.com/nulavio/nulavio/commit/9b3a13905f360aa23bdb991d7c0a665fbe1ded1a))
- deps: raise ws in the site's uploader to 8.23.4 (#1603) ([0ba573bf6dc0](https://github.com/nulavio/nulavio/commit/0ba573bf6dc01d6a4bf93d747474e4a3e03e5a2a))

[Full changelog](https://github.com/nulavio/nulavio/compare/v162.0.1-0.1...647b4810619bf22ff03ab71dbc41347623d8a3d2)

### Install and verify

Install or upgrade on Fedora or Ubuntu: https://nulavio.net/en/download/

On Ubuntu, `nulavio.sources` from the download page has the SHA-256 `f77857a1515bcf9cb07a5e213f0525e36784e1d47bafb700f9d3e158fc537745`.

Nulavio Companion, the Android app for phone unlock: `nulavio-companion-0.2.4.apk`. Its signing certificate's SHA-256 is `d78d255ac7d83cc3e70d946921a5921c76dd92d9b865fcd12893b36d2ae9d3be` (`apksigner verify --print-certs nulavio-companion-0.2.4.apk` prints it).

`SHA256SUMS` lists every release asset except itself and its detached signature, `SHA256SUMS.asc`. First verify the signature with key `298A9093BAABB26F79BB29F4BF47E5FA9EDB8DB1` as shown on the download page. Every release asset also has a GitHub build-provenance attestation from the release workflow on `main`. Verify it with both options below.

```sh
gh attestation verify <file> --repo nulavio/nulavio \
  --signer-workflow nulavio/nulavio/.github/workflows/release.yml --source-ref refs/heads/main
```

[Build and test run](https://github.com/nulavio/nulavio/actions/runs/53274458738).

[Security changelog](https://github.com/nulavio/nulavio/blob/main/docs/security/changelog.md) and [published advisories](https://github.com/nulavio/nulavio/security/advisories). Commit categories are not a vulnerability assessment.


<!-- release:v162.0.1-0.1 -->
## [162.0.1-0.1](https://github.com/nulavio/nulavio/releases/tag/v162.0.1-0.1) — 2026-12-18

Nulavio 162.0.1-0.1, built from Firefox 162.0.1 (commit 207df1242cf8).

### What's new

An urgent security update of the alpha, with the engine on Firefox 162.0.1 and Mozilla's security fixes from two high-severity advisories. It also adds warnings for TLS connections without secure renegotiation, an updated What's new layout, and fixes in search, extension installs, protected profiles, page translation and AI agents.

#### What to do

- Update Nulavio Companion to 0.2.3, which comes with this version, together with Nulavio: it confirms a pairing or a phone unlock only when the computer's last message is sealed, which an earlier Nulavio does not do. Phones already paired keep working.

#### What is new

- TLS 1.2 connections without secure renegotiation are now shown as not secure in the address bar and site panel, keeping the toolbar visible in Immersive mode.
- The What's new page now displays the version as its main headline with each item's kind beside it.

#### Fixes

- The engine moves to Firefox 162.0.1, with the security fixes of Mozilla's advisories mfsa2026-136 (Firefox 162.0) and mfsa2026-142 (Firefox 162.0.1), both of high severity.
- The screen-sharing prompt no longer lists every open tab, and MitID chip security keys are detected on Linux.
- Context menus show their labels after updates. Pages no longer jump while you type on affected sites. On GNOME 51 and later, windows return to their saved positions when you restore the previous session.
- The new tab clearly states which host searches go to and sends the search only to the displayed search engine.
- On a new profile, uBlock Origin is installed only when the downloaded file has the pinned version and checksum; if it does not, the new tab says no filter is installed. The chosen password manager's extension now has its ID checked before it is installed.
- The profile menus and the unlock page now explain why a profile or held link could not be opened.
- Always open here replaces the site's existing routing rule instead of adding a shadowed one.
- Translate page sends only the address of the page where you opened the menu. The profile icon in the toolbar now updates when you switch between light and dark themes.
- A profile does not start while it is being protected, or while an interrupted protection is undone, including in confined mode. If an unlock fails and Nulavio cannot lock the profile again, the message now says it was left unlocked and what to do.
- Protected profiles (Vault) and AI agents include reliability and safety fixes for mounting, locking, session shutdown, phone unlock and keyring cleanup.

In Portuguese and English: https://nulavio.net/novidades/162.0.1-0.1/ and https://nulavio.net/en/whats-new/162.0.1-0.1/

### Features

- shell: What's new reads as release notes, with the version as the headline and each item's kind beside it (#1325) ([f25fa9d94beb](https://github.com/nulavio/nulavio/commit/f25fa9d94beb034ca2f6b021e12c0140cd316885))
- prefs: a TLS connection without secure renegotiation is shown as not secure, and the Guard stops reporting launcher seeds the engine did not save (#1326) ([5347e740e33a](https://github.com/nulavio/nulavio/commit/5347e740e33af91e54a12d5ed947983dce7a64cc))
- shell: the first run says uBlock Origin runs in private windows (#1370) ([85b8d6c50dfb](https://github.com/nulavio/nulavio/commit/85b8d6c50dfb1a334548832afec7fc3ee6b779b4))

### Fixes

- research: an interrupted write of the KeePassXC report is made again, and a failed link never replaces a late entry (#1273) ([e0afb8ffead0](https://github.com/nulavio/nulavio/commit/e0afb8ffead04d570f4a310448d5e4af56839719))
- release: tie rehearsal SBOMs to their RPMs and debs (#1252) ([c9bcc6b33850](https://github.com/nulavio/nulavio/commit/c9bcc6b33850dc72ce870a03b8ccd77252d4080b))
- site: stamp the captured package's Shell and give each capture its own folder (#1257) ([772227108e13](https://github.com/nulavio/nulavio/commit/772227108e1347314df849c841f7924b4f75c428))
- ai: reopen profiles after their engine closes (#1229) ([f96984e10ba9](https://github.com/nulavio/nulavio/commit/f96984e10ba93a86f7ed8efc7ed5a751d1a628da))
- vault: require proof before recovering a staged profile (#1206) ([5e8861a31aad](https://github.com/nulavio/nulavio/commit/5e8861a31aad41b0e8a7e6630bffa02d3f254dd1))
- settings: say on the chooser when ticked suggestions go from normal windows only (#1264) ([d7de0ba199b3](https://github.com/nulavio/nulavio/commit/d7de0ba199b3a16168156899186200ef11392fac))
- release: the updates probe tells an updater without the #713 fix apart (#1270) ([1dbc3d1ed952](https://github.com/nulavio/nulavio/commit/1dbc3d1ed95255dc24b7d743c15bbf91ed440368))
- release: the engine-update tools refuse a version, day, digest or advisory id ending in a line feed (#1274) ([687a40aa708a](https://github.com/nulavio/nulavio/commit/687a40aa708a8f648bd6e8e2390bde2a6a50644b))
- shell: the band keeps the descenders of a clipped profile name (#1282) ([a20f0cee41f8](https://github.com/nulavio/nulavio/commit/a20f0cee41f87f2135ba7bd73e123406e8701878))
- passwords: the look-alike warning keeps the focus on Continue after a failed save (#1283) ([1bee2561efee](https://github.com/nulavio/nulavio/commit/1bee2561efeec34178bd4c3d4b6935e57e9437b8))
- profiles: "Always open here" replaces the site's rule instead of adding a shadowed one (#1284) ([f073aab6e2f1](https://github.com/nulavio/nulavio/commit/f073aab6e2f156969e59875832c28aa9cdf54c27))
- assistant: a deeply nested quote no longer breaks the panel (#1258) ([55a696162637](https://github.com/nulavio/nulavio/commit/55a696162637cb6151ec8bf4929b1fb4a30f8da8))
- chooser: describe every notice dialog by its text (#1291) ([b4b871b77a72](https://github.com/nulavio/nulavio/commit/b4b871b77a724777d956654fa89b93f215e4963f))
- ai: a script's Map keeps every entry, as \[key, value\] pairs (#1292) ([708c85274892](https://github.com/nulavio/nulavio/commit/708c85274892328174c85468a0ee4ac4cc926d51))
- launcher: doctor reports a profile folder its owner cannot write to or enter (#1290) ([1a1c2b7ef365](https://github.com/nulavio/nulavio/commit/1a1c2b7ef365bc411befa6ca6997d044ae7590bf))
- launcher: listing a profile's extensions no longer stops on Python 3.12 when its folder cannot be entered (#1296) ([9e881990cf92](https://github.com/nulavio/nulavio/commit/9e881990cf92c316c20e275d70b908708946d192))
- assistant: a tool's result cut at 20,000 characters says so (#1297) ([7502b9120a65](https://github.com/nulavio/nulavio/commit/7502b9120a656b90af36e28481105f500e604b5d))
- ai: the Bridge's log keeps its state per stderr stream (#1298) ([ea1d73f25999](https://github.com/nulavio/nulavio/commit/ea1d73f25999894e099eaf0d3529ba05bf0706d9))
- ai: page\_read's text says when it cut the page at max\_chars (#1299) ([2e8032f7e6e1](https://github.com/nulavio/nulavio/commit/2e8032f7e6e1039d2093b2ebf8d48c4cc42bedfb))
- release: the publish job reads the APT index only once it verifies (#1300) ([9820190a1a60](https://github.com/nulavio/nulavio/commit/9820190a1a6007da9080d20389fa2b6a33bf64a3))
- release: release\_metadata fails precisely on links, fetch errors and a late interrupt (#1301) ([3a54bf4e8e62](https://github.com/nulavio/nulavio/commit/3a54bf4e8e62b2d12022f202e2d739bfff873680))
- launcher: the way back for a refused profile folder gives the name rules and stays one line (#1305) ([9189aa6f0049](https://github.com/nulavio/nulavio/commit/9189aa6f0049eacc68a8c3ef1b136159c25b8abc))
- vault: nulavio vault says a --path folder's name in one line of printable characters (#1306) ([9507bb25fdb7](https://github.com/nulavio/nulavio/commit/9507bb25fdb7614d60a1383c8c183af864e96f07))
- launcher: nulavio run names a profile folder it cannot enter and gives the chmod (#1304) ([750055eeb566](https://github.com/nulavio/nulavio/commit/750055eeb566aa485c176aff68739fe49977fa8c))
- ai: an upload name that cannot be resolved after its question is a tool error (#1307) ([9f7c78283ba2](https://github.com/nulavio/nulavio/commit/9f7c78283ba25f6f0507b691bea857cae5e0190b))
- ai: BiDi sends nothing for a cancelled call and drops late replies (#1308) ([21ccf59bc993](https://github.com/nulavio/nulavio/commit/21ccf59bc993cff0eea0fda6d72da63669ffb199))
- ai: a destination's host is not looked up when the call is refused for navigate anyway (#1309) ([60a0da71f3f5](https://github.com/nulavio/nulavio/commit/60a0da71f3f56d52dcab9cfc59283a3390be3c67))
- vault: the key file's version and secret-tool's error are printed in printable characters (#1312) ([71715b4baaf8](https://github.com/nulavio/nulavio/commit/71715b4baaf809543e79e3d7e0e0fbe562035e16))
- launcher: a bidi control in a profile's parent path is written out, in the CLI and the chooser (#1313) ([bd42319aa546](https://github.com/nulavio/nulavio/commit/bd42319aa546d35cb15cf91a4c5ac188e4fc07c9))
- launcher: nulavio run names a nulavio folder it cannot enter and gives the chmod (#1311) ([2b9b8c3eee89](https://github.com/nulavio/nulavio/commit/2b9b8c3eee897171b15dd7ee8b5fea90dc3f5ca2))
- ai: a request for a session whose key was replaced closes at once and keeps no answer (#1317) ([4d1d78e4e092](https://github.com/nulavio/nulavio/commit/4d1d78e4e092c146891555d6ef63e4371028a0e8))
- shell: the chooser's staging notices write out every unprintable character in the entry's path (#1318) ([2600fefc9e95](https://github.com/nulavio/nulavio/commit/2600fefc9e9545d5556b536f9b2282f83fa153b1))
- ai: a call's host lookups have a deadline, and those that word a result are checked against the call (#1316) ([514841b0e274](https://github.com/nulavio/nulavio/commit/514841b0e2745b2e643128cd434a8a8b5f1275c2))
- shell: a profile that got a deleted destination's id does not take that destination's rules as its own (#1320) ([15344e48478f](https://github.com/nulavio/nulavio/commit/15344e48478f531a8eca90c3ce409c0c2c460b89))
- launcher: the profile listings say an entry they cannot look at and list the others (#1322) ([5afbd0f094a0](https://github.com/nulavio/nulavio/commit/5afbd0f094a05bc11b96cf7bfe7330f38cf4a054))
- ai: a session held while a navigation's arrival is checked says the navigation was done (#1330) ([a20642e454c4](https://github.com/nulavio/nulavio/commit/a20642e454c40f725ea5d46280e5d2380093f333))
- ai: a killed bridge's requests are neither shown nor listed, and an open request page notices its request is gone (#1332) ([911a33ad66ba](https://github.com/nulavio/nulavio/commit/911a33ad66ba714d25da9d645cccb55423996541))
- vault: a computer-login key the keyring keeps is cleared or said, never left without a word (#1324) ([778adaf0f3a8](https://github.com/nulavio/nulavio/commit/778adaf0f3a8e746fb25ee206e566ffa6023feac))
- shell: Translate page sends the page the menu was opened on (#1335) ([0147cf97b198](https://github.com/nulavio/nulavio/commit/0147cf97b1989d5ed426b94e6c25a4c377e35eea))
- vault: a lock whose P.vault is refused at the second check unmounts without looking through it (#1336) ([c0137f14b260](https://github.com/nulavio/nulavio/commit/c0137f14b26039c7df74719a96ae969f856d68bb))
- ai: an engine start still running when the bridge ends gives up and stops its engine (#1331) ([79c7c9e71d12](https://github.com/nulavio/nulavio/commit/79c7c9e71d12cebe0b7d2b02432c46f445feb4af))
- vault: a computer-login key stored before a failed create or add-keyring save is taken back (#1342) ([fe65c3ed41d2](https://github.com/nulavio/nulavio/commit/fe65c3ed41d29bda5a40e28fb8ed5289fd1c6d7b))
- ai: three more refusals after a navigation say what was already done (#1341) ([fb789323551e](https://github.com/nulavio/nulavio/commit/fb789323551e4b36d14ea5918fc073b00a67f6a9))
- ai: a request page says answered only for an answer the call took (#1340) ([6982924ab5f6](https://github.com/nulavio/nulavio/commit/6982924ab5f61df7f1da975f392067de7d4426b6))
- shell: the link menu's refusal bar goes to the tab's window when shown, within 5 s, and the last one stays (#1344) ([b07fd0c34c1c](https://github.com/nulavio/nulavio/commit/b07fd0c34c1cfde7fd27d0a7f4989b8ef065b267))
- ai: a held form and a link's question are checked again after the read they act on (#1346) ([b8cbbb17626a](https://github.com/nulavio/nulavio/commit/b8cbbb17626a6ae4fbf07ade3adfc61276f19259))
- profiles: launches of one closed profile share one engine start (#1337) ([afa96f71bdde](https://github.com/nulavio/nulavio/commit/afa96f71bddeb883c4796e28472bf624655ac77a))
- vault: name and take back a computer-login key only the .bak held (#1348) ([f3523a0888b6](https://github.com/nulavio/nulavio/commit/f3523a0888b628a988b8edf6e56754fde4f6d232))
- ai: a quitting profile engine gets the time a clean shutdown takes (#1349) ([720e6f48f0f0](https://github.com/nulavio/nulavio/commit/720e6f48f0f0a501958b0917e913a81ab7598f0b))
- profiles: answer what open did when the profile changes under it (#1352) ([8b464eb430c9](https://github.com/nulavio/nulavio/commit/8b464eb430c98a9fb481b74d9c0bcceb444a1088))
- ai: a protected profile is open only with its volume at its folder (#1354) ([6a8cff4f3591](https://github.com/nulavio/nulavio/commit/6a8cff4f3591126d386d8c2066c3febb5789fdc0))
- ai: an approval request is published after its last check (#1347) ([0bb7aa814173](https://github.com/nulavio/nulavio/commit/0bb7aa8141737ded246c0411a9d6392ddc15075f))
- ai: two more refusals after a navigation say it was done (#1353) ([e29f2d9c1fd5](https://github.com/nulavio/nulavio/commit/e29f2d9c1fd5469198b33fbb6d449f8d4ea2aed8))
- vault: name a refused profile folder, unmount before moving (#1357) ([aa93076221a7](https://github.com/nulavio/nulavio/commit/aa93076221a76bc1fe5d99abcbbb36db2c41addb))
- ai: a traceback or an unread terminal never holds nulavio ai serve (#1356) ([da5ad58b78e9](https://github.com/nulavio/nulavio/commit/da5ad58b78e9703bc8e6a0e0090290a867b3853c))
- passwords: offer continue again on a look-alike page from bfcache (#1355) ([56f6c30f959b](https://github.com/nulavio/nulavio/commit/56f6c30f959bded565c8089e74c77be95ed73aba))
- ai: a protected profile's lock outlasts the end's clean-up (#1359) ([76e0242c18bc](https://github.com/nulavio/nulavio/commit/76e0242c18bc3fb3eaaccf2205540059a75606bf))
- shell: settings say a protected profile's files stay encrypted (#1365) ([a71c1916bf48](https://github.com/nulavio/nulavio/commit/a71c1916bf48171628beaccd32966eaad6a36e33))
- ai: tool errors after a navigation say what was done (#1368) ([ed0af9373d6c](https://github.com/nulavio/nulavio/commit/ed0af9373d6c64a22c50ad557604e9edf701688b))
- ai: a profile engine whose frame was refused gets a clean quit (#1361) ([02dd08d63436](https://github.com/nulavio/nulavio/commit/02dd08d634369e2e4130f7e2ad4c14aa02a39b3a))
- vault: the watcher looks again at a mount table it cannot read (#1373) ([d27769e656d0](https://github.com/nulavio/nulavio/commit/d27769e656d0e4f979d744db6b2a9892e61d86e7))
- shell: a profile change wakes the Shell's suspended page (#1381) ([0767454ea2b3](https://github.com/nulavio/nulavio/commit/0767454ea2b391aa9525fef122ff30300bcfc572))
- routing: hold a routed link until its window has started (#1382) ([2bf3ad34cf4f](https://github.com/nulavio/nulavio/commit/2bf3ad34cf4fb24a01419a0891136affbaf6625e))
- vault: a link loop at a profile's folder is storage-failed (#1374) ([7794245413bc](https://github.com/nulavio/nulavio/commit/7794245413bc7c996fbb61d4528e69226fabb168))
- ai: say why removing the assistant stopped at the system keyring (#1380) ([49227e3593b1](https://github.com/nulavio/nulavio/commit/49227e3593b12397adbc8c897c874448915cce63))
- profiles: a window brought forward from the menus holds nothing (#1360) ([afb9548bbe20](https://github.com/nulavio/nulavio/commit/afb9548bbe208f9d9de914dc13e4c69e1115ac44))
- shell: name a staging-path refusal wherever it is met (#1390) ([36af5647937d](https://github.com/nulavio/nulavio/commit/36af5647937d26fcdee4a236b9737761a2929a16))
- ai: the BiDi reader refuses non-object and too-deep JSON (#1386) ([7911d47865c1](https://github.com/nulavio/nulavio/commit/7911d47865c10893bb11918e74ec346fe6d1eaeb))
- ai: a tab gone while a form is settled says what was done (#1387) ([54b3ba686041](https://github.com/nulavio/nulavio/commit/54b3ba6860411e8b55251f6d155541186313c3e3))
- shell: a Shell page's close reads its tab and count in one look (#1393) ([88a508383045](https://github.com/nulavio/nulavio/commit/88a508383045905c9d942c99b5e6002a23909101))
- routing: held-link pages say what a refused send and Remember did (#1392) ([4761b3cb27da](https://github.com/nulavio/nulavio/commit/4761b3cb27dab5afc0fc35877f7d8e4d8ebf34d3))
- assistant: a render from before a pause draws nothing on resume (#1391) ([f6797424b61c](https://github.com/nulavio/nulavio/commit/f6797424b61c2d41735b7d3255901673ba98ae55))
- ai: free a tool call's id once it has its result (#1395) ([7cf5fbb2fba1](https://github.com/nulavio/nulavio/commit/7cf5fbb2fba104ea0b6f012ffa40f12e7ef15174))
- shell: the chooser asks for no secret it cannot use (#1396) ([dc0a547d69e6](https://github.com/nulavio/nulavio/commit/dc0a547d69e621b0653e41db94f9c3c0f907624c))
- ai: resolve a profile given by a link, refuse an unsafe user.js (#1397) ([a787a7f91a94](https://github.com/nulavio/nulavio/commit/a787a7f91a941b07e3a413fabcf708c18ca1a2e8))
- ai: keep open dialogs and downloads out of the 500-event buffer (#1402) ([02e69c0b63ee](https://github.com/nulavio/nulavio/commit/02e69c0b63ee80d6d32837a462d6df1f73ff3061))
- vault: keep the phone request record out of the backed-up folder (#1401) ([8c2468cb4c55](https://github.com/nulavio/nulavio/commit/8c2468cb4c5584ba31e87178cbcacf70fd1f12a0))
- ai: look again at earlier answers and the tab between questions (#1403) ([e032299fcda1](https://github.com/nulavio/nulavio/commit/e032299fcda1eb7014b2c77dae95495a7e89fad8))
- ai: one Bridge session at a time in an agent's AI Workspace (#1405) ([deabceb98e9a](https://github.com/nulavio/nulavio/commit/deabceb98e9a9b55f2045dc899c78a576f4f66f2))
- ai: a killed bridge's marks no longer block a profile's next start (#1406) ([3b6be1aa7e9e](https://github.com/nulavio/nulavio/commit/3b6be1aa7e9e6e7337bc48dba1e739b622fd242c))
- shell: the chooser keeps the recovery note when locked again (#1408) ([2f50af6bf1c4](https://github.com/nulavio/nulavio/commit/2f50af6bf1c42535015cc7bc07d5f9ba840c8179))
- ai: let a wait see its event past the 500-event buffer (#1410) ([97bce849f472](https://github.com/nulavio/nulavio/commit/97bce849f4726b2073e4d145a91f959514940aae))
- shell: a light/dark change wakes the Shell's suspended page (#1415) ([739c38c8d9a6](https://github.com/nulavio/nulavio/commit/739c38c8d9a6137dbb0a2e92b3275fb78434e991))
- ai: a held form's drop that finds no tab keeps the refusal (#1416) ([c29293402102](https://github.com/nulavio/nulavio/commit/c29293402102e757726ce8b9f849fbd94d972f30))
- vault: an unusable profile id names no profile; bound record reads (#1417) ([db7d9cbe986c](https://github.com/nulavio/nulavio/commit/db7d9cbe986c3307af58560e3614223c2c672f46))
- ai: the BiDi reader refuses replies and events of the wrong shape (#1419) ([b10c5cfe7f48](https://github.com/nulavio/nulavio/commit/b10c5cfe7f486eedab67c3565ceefc4063affb10))
- shell: say why an unlocked profile or a held link was not opened (#1420) ([fb54bfcd4484](https://github.com/nulavio/nulavio/commit/fb54bfcd4484d540969215ff4c4dc41f989a49ab))
- assistant: keep the panel's items in step with the browser's copy (#1423) ([2c592efa00a3](https://github.com/nulavio/nulavio/commit/2c592efa00a30913889149a5fbf6e18535e8be36))
- shell: new tab startup waits for a pending add-on event reading (#1424) ([353ad8bb8bf2](https://github.com/nulavio/nulavio/commit/353ad8bb8bf241d5850da23e23cfeb77a9b739c0))
- ai: a held form's drop starts no engine for a tab that is gone (#1425) ([6f4bbd045ba2](https://github.com/nulavio/nulavio/commit/6f4bbd045ba2db1ca4c91b3df3d8504aa5555bab))
- vault: protecting a profile resolves its folder through resolved\_folder (#1426) ([5371902c32df](https://github.com/nulavio/nulavio/commit/5371902c32df7cb269253f4cce92d25ae7a6be98))
- vault: an unlock that found the profile open does not lock it when its watcher fails (#1427) ([8c2b23a503bf](https://github.com/nulavio/nulavio/commit/8c2b23a503bfbc7fda09aeecefdb32799a5c4391))
- shell: the tab closer heeds a navigation or a drag while closing (#1431) ([2ef5b22b3601](https://github.com/nulavio/nulavio/commit/2ef5b22b360144e1b82902586c0ce601335a3cac))
- shell: bound the new tab's wait for a dropped reading's first line (#1429) ([dd288054d899](https://github.com/nulavio/nulavio/commit/dd288054d89934b381c0564fb73b0b4964f29d95))
- routing: read the lock state again before starting an engine (#1432) ([e29f0242c8e7](https://github.com/nulavio/nulavio/commit/e29f0242c8e7d8abe3d3ef83002098e64c324bf7))
- launcher: a profile that closed during its audit is prepared (#1435) ([58e0c2a9344e](https://github.com/nulavio/nulavio/commit/58e0c2a9344e4a3019f85604999c6b28c121cc64))
- launcher: hold the engine's profile lock while prefs.js is replaced (#1436) ([569527071b32](https://github.com/nulavio/nulavio/commit/569527071b325554e0bce24a17bf6c16d2abcf0a))
- launcher: confined mode empties a hidden folder where it leads (#1437) ([bbe30a5d9914](https://github.com/nulavio/nulavio/commit/bbe30a5d9914b03061edcf3212ac2b5ac11f72a8))
- brand: dev\_sync adds jar.mn manifest lines; PNGs record sources (#1441) ([8e9ae0ee013d](https://github.com/nulavio/nulavio/commit/8e9ae0ee013d001bfc0ed6642a2f74931fbbd501))
- vault: an unlock opens only the profile's own gocryptfs volume (#1439) ([63a4fff3ff09](https://github.com/nulavio/nulavio/commit/63a4fff3ff0997d711b04692eee34cdb1853372d))
- vault: refuse an unlock read from the .bak once vault.json is back (#1440) ([2608eedd32a7](https://github.com/nulavio/nulavio/commit/2608eedd32a76c1dc8de544dc8913a0909753837))
- research: test the KeePassXC report sync, document its write limits (#1443) ([1384499fd535](https://github.com/nulavio/nulavio/commit/1384499fd5358f1a001054b0c2bb3933f8d051da))
- vault: take back a failed protection's keyring key in more cases (#1446) ([7ed49de805b6](https://github.com/nulavio/nulavio/commit/7ed49de805b6f61321797ac79d3c16460155e3af))
- vault: a look at another profile's folder no longer hangs (#1445) ([0aecae64580a](https://github.com/nulavio/nulavio/commit/0aecae64580a9ba203e6884ce5aad2be631ce90c))
- launcher: confined mode refuses a loop met after the lenient lookup (#1449) ([68dca8816b09](https://github.com/nulavio/nulavio/commit/68dca8816b0963bcce4b5780db08490e72eb8820))
- vault: a phone unlock cancelled while it waits is told at once (#1450) ([62a5e697b5c8](https://github.com/nulavio/nulavio/commit/62a5e697b5c868635a1e44635c103614691a8f44))
- vault: lock refuses while an engine runs on the bare folder (#1444) ([f62240a6f4af](https://github.com/nulavio/nulavio/commit/f62240a6f4af33f1cffa964331487fb52c3a7716))
- shell: new tab says uBO runs in private windows until it is seen (#1451) ([6882cf70a1b4](https://github.com/nulavio/nulavio/commit/6882cf70a1b4067a8c66e679e6cf48c784032c92))
- vault: a lock whose volume went away mid-unmount ends locked (#1447) ([5d6e4a16a559](https://github.com/nulavio/nulavio/commit/5d6e4a16a559d3bb9d0472c01ee48e357ffbb1fb))
- vault: status, run and the Bridge take only a profile's own volume (#1452) ([3055b335ba76](https://github.com/nulavio/nulavio/commit/3055b335ba76cad23c68d7bb2b126c8dc822083b))
- vault: the unlock page switches only to the profile it checked (#1453) ([4d962c0e5318](https://github.com/nulavio/nulavio/commit/4d962c0e531874e34706945353de0a4a3f90a21e))
- search: say where searches go and send only to the engine shown (#1442) ([e1e48846b9c7](https://github.com/nulavio/nulavio/commit/e1e48846b9c773e5085b7fba0b99bc6044572f3e))
- vault: the watcher checks the P.vault refusal before each unmount (#1454) ([005c9b3306c8](https://github.com/nulavio/nulavio/commit/005c9b3306c8787f35322c748a8f839f96f7e032))
- shell: chooser starts a profile only on its own gocryptfs volume (#1456) ([4414eda08760](https://github.com/nulavio/nulavio/commit/4414eda08760c6f6b131892b8e8d4f4ae16996d9))
- vault: bound key file and phone record reads, check the session id (#1457) ([a222253c308e](https://github.com/nulavio/nulavio/commit/a222253c308e4af0e63dba500930182aad811164))
- vault: an interrupted protection's undo refuses a link at P (#1458) ([fcad1549574d](https://github.com/nulavio/nulavio/commit/fcad1549574d0118cd8a5f5668cea0ca33b31591))
- vault: an engine on a hung mount no longer hangs the lock's looks (#1460) ([118090a07693](https://github.com/nulavio/nulavio/commit/118090a076932c4c894171674b428f978061c8ec))
- vault: hold an unlocked profile until the Shell's engine has it (#1461) ([c090a34806a3](https://github.com/nulavio/nulavio/commit/c090a34806a3d51775ff7193a04abbd82c15e4cb))
- vault: a strict engine look sees .parentlock held before the link (#1462) ([ce6d6994fa3b](https://github.com/nulavio/nulavio/commit/ce6d6994fa3b41114a094eb624bb04843c999254))
- shell: the tab closer refuses a tab it finds loading (#1466) ([c03a05a560af](https://github.com/nulavio/nulavio/commit/c03a05a560af424e3b518a07ca1adca1533ce6d1))
- vault: undo keeps files written into P; a launch waits for the lock (#1470) ([09d591e93716](https://github.com/nulavio/nulavio/commit/09d591e93716b5440a5f5200fdede1db606a90bc))
- vault: a lock unmounts the profile's volume, not whatever is at P (#1467) ([8e924d9cd7c7](https://github.com/nulavio/nulavio/commit/8e924d9cd7c70c4e3246517bf5b78c3880cf2908))
- vault: bound the launcher's read of an engine's command line (#1472) ([0ed0c9119724](https://github.com/nulavio/nulavio/commit/0ed0c91197249d4ad307cf75c1eda5c484aa9179))
- shell: the profile menus say why a launch was refused (#1474) ([72af993ddd59](https://github.com/nulavio/nulavio/commit/72af993ddd59eabb3887121477b14266a40a16e1))
- companion: bound pairing expiry and clamp deadline arithmetic (#1477) ([d341b4bbe59a](https://github.com/nulavio/nulavio/commit/d341b4bbe59a8fafabbb799fa4c4e5fe71f92c78))
- ai: refuse a profile whose protection has a staging entry beside it (#1478) ([1a2b0c74f034](https://github.com/nulavio/nulavio/commit/1a2b0c74f034f986463c513b1cfa48f2c7d8e49b))
- vault: filter /proc/&lt;pid&gt;/comm before reading cmdline in \_volume\_in\_use (#1479) ([a24de3cf096a](https://github.com/nulavio/nulavio/commit/a24de3cf096aa8f1cf107eb6ea3b008ebbfb918d))
- vault: refuse link at P in lock/autolock and keep P.vault refusal (#1480) ([dc4f5f17c019](https://github.com/nulavio/nulavio/commit/dc4f5f17c019138cf86aa6b630ac3861aa84d706))
- site: scope engineering DNS claim to resolver (#1483) ([de376aacd964](https://github.com/nulavio/nulavio/commit/de376aacd96458d399a97b1f6103ec17ca5f2e63))
- vault: bound the Shell's read of an engine's command line (#1481) ([37c2caba48e4](https://github.com/nulavio/nulavio/commit/37c2caba48e4ba820e26cd23e4678c427747297d))
- ai: explain keyring refusal in the CLI in Portuguese and English (#1485) ([3518d91c072f](https://github.com/nulavio/nulavio/commit/3518d91c072fe716d370ff2af451add4c4edb4e7))
- site: describe the measured recording interval and refresh both manifests (#1486) ([904b91fd373a](https://github.com/nulavio/nulavio/commit/904b91fd373a63631596b0121a2422352f991da2))
- guard: report a partial engine restore instead of Undone (#919) ([6f8f7e486fe5](https://github.com/nulavio/nulavio/commit/6f8f7e486fe590628d487b415c4117dcb5d55691))
- shell: keep vertical tabs on sidebar-button removal and paint opaque top tabs in Immersive (#1491) ([30219325195a](https://github.com/nulavio/nulavio/commit/30219325195a139ae301797b0a69c377832e9a33))
- shell: reveal tab titles directly and keep same-side panels operable in Immersive (#1492) ([8c04cfdf9dde](https://github.com/nulavio/nulavio/commit/8c04cfdf9ddeec4048f0ec152b1771e1815169f5))
- vault: the volume visible at P is the mount a lookup of P reaches (#1499) ([05dcf83bf852](https://github.com/nulavio/nulavio/commit/05dcf83bf852e8958d0ae5ddfed397e74a3ce0d6))
- vault: keep clean-up from deleting or changing a mode via a mount (#1500) ([1501c83a50f8](https://github.com/nulavio/nulavio/commit/1501c83a50f8dbdbb06902aefded4af867f1f3f1))
- vault: the phone trusts only a sealed last pairing or unlock line (#1501) ([1f1decebd158](https://github.com/nulavio/nulavio/commit/1f1decebd158be7fd569fa3dd638ccb7748de1e1))
- vault: tell the phone "unlocked" only after the watcher started (#1503) ([0d4e49d372c2](https://github.com/nulavio/nulavio/commit/0d4e49d372c2f5270632d94b80d9019197a94da1))
- vault: read a sealed nv1 body and a phone-link line only as UTF-8 (#1504) ([7510e52ce917](https://github.com/nulavio/nulavio/commit/7510e52ce9172f1394e4d753694b76ef416489ea))
- vault: read the phone session's control socket only as UTF-8 (#1509) ([9118a5325cdc](https://github.com/nulavio/nulavio/commit/9118a5325cdcf1302b3f04bdfa1c9ab4034c5e1c))
- companion: read nv1 JSON bytes only as strict UTF-8 (#1508) ([ec1f0c08de3b](https://github.com/nulavio/nulavio/commit/ec1f0c08de3b2a021e16139c72f6a27649252dfb))
- vault: the dead-daemon shortcut takes a peer of the volume as alone (#1510) ([2a5f7aba6796](https://github.com/nulavio/nulavio/commit/2a5f7aba6796603abf557c44b49591f5986792fa))
- shell: the chooser takes the volume at P by the launcher's rule (#1511) ([873ef2867ca7](https://github.com/nulavio/nulavio/commit/873ef2867ca7e1046741bce9cdfd557fc9929e84))
- vault: undoing an interrupted protection takes a peer of the volume (#1515) ([4a7c53792f8d](https://github.com/nulavio/nulavio/commit/4a7c53792f8df4abcce3fa72836952303ffbdc5a))
- vault: refuse to read the engine's lock through a cover above P (#1519) ([5c5aa5454e95](https://github.com/nulavio/nulavio/commit/5c5aa5454e95d59ac01c7d16b45381d91e636ade))
- vault: a refused undo keeps its own words beside a staged entry (#1520) ([efb2648e5d5f](https://github.com/nulavio/nulavio/commit/efb2648e5d5fd971935c4e2c8c61e9ebc6681178))
- vault: never delete through a mount in P.vault or the staged folder (#1525) ([641fbef48d84](https://github.com/nulavio/nulavio/commit/641fbef48d8479381bbc99c2554b326686c67c97))
- vault: name a file system mounted at P or P.vault in vault encrypt (#1529) ([0ff5692affd0](https://github.com/nulavio/nulavio/commit/0ff5692affd080b24eaa60f3b8b999def0b7ad5d))
- shell: name a staged folder with a file system mounted inside it (#1531) ([0704d0453135](https://github.com/nulavio/nulavio/commit/0704d045313569e4f016c7d4eaf0412813f8810a))
- vault: the engine-start hold names a mount inside the staged folder (#1534) ([51ecf20efa55](https://github.com/nulavio/nulavio/commit/51ecf20efa557bc5d9338094213bd9d010a4e8cd))
- site: close record\_site's capture, compose and mount-path gaps (#1538) ([0f905d2961d7](https://github.com/nulavio/nulavio/commit/0f905d2961d7cb6031d2401dcfe1934f4b2d8ae8))
- site: record\_site keeps the clean-up error over a later teardown's (#1541) ([ab810cd1bcb8](https://github.com/nulavio/nulavio/commit/ab810cd1bcb8955b7aac181bec6226f9a99b8f6f))
- site: close the capture and still tools' narrow gaps (#1542) ([d8f0f65837fe](https://github.com/nulavio/nulavio/commit/d8f0f65837feb4fb19d3b9d7ee75e65053075098))
- vault: forget, rekey clean-up and a protection's copy use handles (#1543) ([992e66b05f55](https://github.com/nulavio/nulavio/commit/992e66b05f55b1f0269daca20231b262655cf8ba))
- site: headers wrap at any text size, forced colours keep the route (#1549) ([653e77a283c6](https://github.com/nulavio/nulavio/commit/653e77a283c6e770e59944441dc21d42f2c801cf))
- vault: name a staged-folder mount on the remaining surfaces (#1548) ([398502d73eb6](https://github.com/nulavio/nulavio/commit/398502d73eb62f69b92c0caeb3de885ef93b5691))
- site: the waitlist pages' form button wraps its label (#1550) ([8eb953c80639](https://github.com/nulavio/nulavio/commit/8eb953c8063960527cc000d2ca91b2084932aa5c))
- policies: bind uBlock Origin's first install to the lock's hash (#1407) ([fe6901ceeb04](https://github.com/nulavio/nulavio/commit/fe6901ceeb04fefc191fce35a55434ee14d48405))
- shell: pass the lock's add-on ID to the password-provider install (#1558) ([54d52e58523b](https://github.com/nulavio/nulavio/commit/54d52e58523bab7f9c1cd472503a2150ce846ace))
- l10n: keep pt-BR hyphenated pairs on one line (#1560) ([7f148697b3cf](https://github.com/nulavio/nulavio/commit/7f148697b3cfcd48e3fec28835a15f2ff7d1d71f))
- engine: coordinate profile lock with Vault migration (patch 0018) (#1482) ([493dae786bc4](https://github.com/nulavio/nulavio/commit/493dae786bc4aaf9412b70e406341c0b778e585f))
- launcher: hold the migration lock across a confined start (#1567) ([9b9f6cd96312](https://github.com/nulavio/nulavio/commit/9b9f6cd96312ada578a5e93bf8d305320dcaddef))
- vault: read the engine's lock through the handle the look checked (#1568) ([ce1a855c2e07](https://github.com/nulavio/nulavio/commit/ce1a855c2e07e3414915ff7af23a1acdabf4edf9))
- vault: unmount only the unlock's own volume after a failed check (#1569) ([cbcc0190d0e1](https://github.com/nulavio/nulavio/commit/cbcc0190d0e18ab6d46e9e72fa8f98aae5b94749))
- vault: say an unlock left unlocked after a refused clean-up (#1571) ([31dd9ccf695e](https://github.com/nulavio/nulavio/commit/31dd9ccf695e47ad76ba35120f903cf7887b9990))

### Documentation

- security: 161.0.1-0.1 published 119.6 h after Firefox 161.0.1, second deadline missed in a row (#1286) ([102a2a0eeef8](https://github.com/nulavio/nulavio/commit/102a2a0eeef87e50250177bfff041d274c91131e))
- security: the 161.0.1-0.1 entry lists only what the release contains (#1288) ([f99552c409aa](https://github.com/nulavio/nulavio/commit/f99552c409aa506b611875b66d114b1c9ea40390))
- site: say protected profile files stay encrypted (R89) (#1475) ([8f4591c1a64c](https://github.com/nulavio/nulavio/commit/8f4591c1a64c4b78d1003ec9691e1c2946479387))
- adr: keep Firefox Release after the two update delays (#1484) ([31f53fe32fc0](https://github.com/nulavio/nulavio/commit/31f53fe32fc033d8409a423d3393b1bfde422108))
- review: I5 says what each extension install path checks (#1555) ([85b7754be3ff](https://github.com/nulavio/nulavio/commit/85b7754be3ffb71fa495d13c6fda872cb3a37793))
- site: record the scenes and pictures again on Firefox 162.0 (#1557) ([6bde8b3b9cb9](https://github.com/nulavio/nulavio/commit/6bde8b3b9cb9d04b581fbf7efa40534bd649c0d8))

### Tests

- harness: a session's clean-up sees its non-dumpable Vault helpers and decides on fresh reads (#1289) ([5b6a0199426b](https://github.com/nulavio/nulavio/commit/5b6a0199426b48cd69d8ca67dd75f7d8044d05a6))
- ai: test\_36 waits up to Gecko's shutdown bound for the profile's engine (#1345) ([ce5b9fceee30](https://github.com/nulavio/nulavio/commit/ce5b9fceee3089faa31bf2bee1c7ba1f433a16f8))
- passwords: the private window helper waits for its own window (#1366) ([a2429454d41a](https://github.com/nulavio/nulavio/commit/a2429454d41ab1414ae54919c3046f3dbc243e4b))
- integration: hermetic settings-assistant and clean-links modules (#1379) ([ed2d3a9288da](https://github.com/nulavio/nulavio/commit/ed2d3a9288daac68e982b4261d123fb414e9b0a7))
- assistant-ui: wait for a streamed piece before the receipt check (#1388) ([a04bd7fcee72](https://github.com/nulavio/nulavio/commit/a04bd7fcee72afd90cef6b061a0324b1a7d8beed))
- ai: let the approver see the answer and the cancel together (#1409) ([110d053d7632](https://github.com/nulavio/nulavio/commit/110d053d7632b0c12f22e039ef2afa65a40561e9))
- harness: the #1064 exec test finds its helper among those left (#1412) ([b7f872d808d8](https://github.com/nulavio/nulavio/commit/b7f872d808d80c151057e45646e712feb1a99313))
- ai: hold test\_ai\_bridge's ports from the engine's own listeners (#1413) ([4e86e8104aa4](https://github.com/nulavio/nulavio/commit/4e86e8104aa4ae2f5f3ac3e268fbd5a3b47c0d25))
- harness: one helper opens a private window and waits for it (#1421) ([cef809ae9b8e](https://github.com/nulavio/nulavio/commit/cef809ae9b8eee73c6f9682c5eef93fda51b0a6f))
- vault: a status or a lock request during an unlock's mount leaves the folder to it (#1428) ([fbaa6941b66f](https://github.com/nulavio/nulavio/commit/fbaa6941b66fa1433f8809a9719b73a105840841))
- open every private window a test waits on through the harness (#1430) ([149983282137](https://github.com/nulavio/nulavio/commit/149983282137199e07674acf62410bc76a8bac3b))
- content-filter: close the gaps in the first-start measurement (#1468) ([5ad82f0c759a](https://github.com/nulavio/nulavio/commit/5ad82f0c759ad48b48b6c4d8a47086bc4f09f74d))
- site: the server-claim check reads more joins and passive forms (#1469) ([721cc5c0a673](https://github.com/nulavio/nulavio/commit/721cc5c0a673b9e9d3bbbfe35c8284cf061ab58a))
- vault: one set of mount table layouts for launcher and chooser (#1516) ([6d24e9f02e65](https://github.com/nulavio/nulavio/commit/6d24e9f02e653e3cce68bd51c2e5cab2a6f6b56a))
- ai: two Restricted-agent tests no longer look example.org up (#1522) ([1d7dd92d15e6](https://github.com/nulavio/nulavio/commit/1d7dd92d15e6e3eee7995f7f5bbd70772dfa855d))
- shell: the chooser's folder handle, non-ASCII path and confined (#1527) ([b4674b8d45c5](https://github.com/nulavio/nulavio/commit/b4674b8d45c5cfa3929cbdefc2109cee50db1540))
- ai: the AI Bridge unit tests no longer look example.org up (#1528) ([28fd36bd2245](https://github.com/nulavio/nulavio/commit/28fd36bd224504d948815aaa614396b23844a7ae))
- ai: fail an AI unit test that looks up a name outside loopback (#1533) ([a0a92c61155d](https://github.com/nulavio/nulavio/commit/a0a92c61155d0a39a10f5ddd44e9cdd6df42967b))
- keepassxc: keep other threads off confirm()'s fake clock (#1535) ([4656f5114224](https://github.com/nulavio/nulavio/commit/4656f511422437c85d8da846eea1bf64a53d4834))
- keepassxc: fail a unit test that leaves a thread running (#1537) ([122783df02a2](https://github.com/nulavio/nulavio/commit/122783df02a2e1c22875c36536f6123783990e61))
- vault: the unlock page names a mount inside the staged folder (#1539) ([18c319b2ded4](https://github.com/nulavio/nulavio/commit/18c319b2ded4ef905e773181b5265ede833a42a3))
- vault: the Shell's surfaces for a staged-folder mount, on a build (#1545) ([c3bfd279c0a8](https://github.com/nulavio/nulavio/commit/c3bfd279c0a8a78d00fa57a586c8914467b1f719))
- vault: a phone pairing's start beside a staged mount, on a build (#1551) ([fa4f3d5f068d](https://github.com/nulavio/nulavio/commit/fa4f3d5f068dc234531db4e42ea26c45be367749))
- harness: place the pointer for right clicks, name leftovers (#1564) ([42156573268b](https://github.com/nulavio/nulavio/commit/42156573268b9b3275c30db7bfc6eb80ce85829e))
- vault: engine-first protection and undo on a real engine (#1562) ([8be95ff1b8d5](https://github.com/nulavio/nulavio/commit/8be95ff1b8d582bba353d8fbbefe598cd98c4cad))
- routing: trace test\_06b's moved-tab delivery (#1565) ([8d9858646ff9](https://github.com/nulavio/nulavio/commit/8d9858646ff90898080d491bac7d2dae3055276b))
- integration: test\_29 alone, tab right clicks, lock decision (#1566) ([0b0b80151d08](https://github.com/nulavio/nulavio/commit/0b0b80151d081303b808d1d740381fb8fc4a4782))

### Maintenance

- release: record v161.0.1-0.1 (#1285) ([2e982b695091](https://github.com/nulavio/nulavio/commit/2e982b69509198c48921827da3b04c5cdddd277e))
- site: bump wrangler to 4.171.0 (ws 8.23.1, GHSA-37g9-w4hg-h9qr) (#1473) ([eb449ba33e6b](https://github.com/nulavio/nulavio/commit/eb449ba33e6b76431e8ccd4d087cfcb186c258e4))
- vault: one reader of a handle's mount id (#1505) ([ca254fa16b2a](https://github.com/nulavio/nulavio/commit/ca254fa16b2a64daa15cbbd913b39245125289c8))

### Build and CI

- engine: prepare the alpha for Firefox 162.0 (#1487) ([3e2c711b3ed7](https://github.com/nulavio/nulavio/commit/3e2c711b3ed733dcf260117e7341eb8839f122d4))
- engine: prepare the alpha for Firefox 162.0.1 (#1572) ([207df1242cf8](https://github.com/nulavio/nulavio/commit/207df1242cf8c3d871cef77f1c2d44483c5a8e17))

[Full changelog](https://github.com/nulavio/nulavio/compare/v161.0.1-0.1...207df1242cf8c3d871cef77f1c2d44483c5a8e17)

### Install and verify

Install or upgrade on Fedora or Ubuntu: https://nulavio.net/en/download/

On Ubuntu, `nulavio.sources` from the download page has the SHA-256 `f77857a1515bcf9cb07a5e213f0525e36784e1d47bafb700f9d3e158fc537745`.

Nulavio Companion, the Android app for phone unlock: `nulavio-companion-0.2.3.apk`. Its signing certificate's SHA-256 is `d78d255ac7d83cc3e70d946921a5921c76dd92d9b865fcd12893b36d2ae9d3be` (`apksigner verify --print-certs nulavio-companion-0.2.3.apk` prints it).

`SHA256SUMS` lists every release asset except itself and its detached signature, `SHA256SUMS.asc`. First verify the signature with key `298A9093BAABB26F79BB29F4BF47E5FA9EDB8DB1` as shown on the download page. Every release asset also has a GitHub build-provenance attestation from the release workflow on `main`. Verify it with both options below.

```sh
gh attestation verify <file> --repo nulavio/nulavio \
  --signer-workflow nulavio/nulavio/.github/workflows/release.yml --source-ref refs/heads/main
```

[Build and test run](https://github.com/nulavio/nulavio/actions/runs/50191520413).

[Security changelog](https://github.com/nulavio/nulavio/blob/main/docs/security/changelog.md) and [published advisories](https://github.com/nulavio/nulavio/security/advisories). Commit categories are not a vulnerability assessment.


<!-- release:v161.0.1-0.1 -->
## [161.0.1-0.1](https://github.com/nulavio/nulavio/releases/tag/v161.0.1-0.1) — 2026-12-07

Nulavio 161.0.1-0.1, built from Firefox 161.0.1 (commit 8e95c055e83f).

### What's new

The alpha moves to Firefox 161.0.1, with fixes for HTTPS upgrades, printing and KDE Plasma menus. It also updates the assistant and search provider settings.

#### Fixes

- When a site asks the browser to upgrade HTTP requests to HTTPS, the engine now honors the request even when it arrives in a separate Content Security Policy.
- Images with CSS filters appear in print again. On some systems running KDE Plasma on Wayland, the engine fixes distorted menus and excessive memory use.
- You can type while the assistant loads the conversation. Send becomes available once the assistant has checked the conversation and the included items.
- Search settings offer Kagi sign-in after you choose the service for regular or private windows.

In Portuguese and English: https://nulavio.net/novidades/161.0.1-0.1/ and https://nulavio.net/en/whats-new/161.0.1-0.1/

### Features

- site: the landing in the «Adiante» direction: short, the real window, no technical data (#890) ([8184427a6e95](https://github.com/nulavio/nulavio/commit/8184427a6e951fe615c473f201e73faeabfa89dc))
- vault: name the entry refused at P.plaintext-migrating, with a code of its own (#1121) ([d07432826348](https://github.com/nulavio/nulavio/commit/d07432826348b06ea779baa73ffd3d64b3fcd0b3))
- brand: GitHub's social preview, and a link preview on every page of the site (#889) ([acd1184e2ac1](https://github.com/nulavio/nulavio/commit/acd1184e2ac1320b21928daec705f172e8bcf7d5))

### Fixes

- assistant: the browser refuses an item whose tab is not the selected one (#881) ([7056da27592d](https://github.com/nulavio/nulavio/commit/7056da27592d3b92ab3372849c52d81b2f110d50))
- site: check the APT sources file's SHA-256 before installing it (#914) ([3d41c6348f5a](https://github.com/nulavio/nulavio/commit/3d41c6348f5ac4e6e0136b8b666ea52fe01ca148))
- release: the dependency watch treats a cut-short, null or redirected reply as unavailable data (#916) ([15da61e00aae](https://github.com/nulavio/nulavio/commit/15da61e00aaee96fba55d8fcc347de0134d1e7a6))
- branding: no feature tips from Mozilla with the first tab group on Firefox 161 (#931) ([70e36323f422](https://github.com/nulavio/nulavio/commit/70e36323f42291d49bcbcaafacc43e1ad3062a12))
- branding: no drag-to-pin card with Mozilla artwork in the tab list (#930) ([5079952eb4d4](https://github.com/nulavio/nulavio/commit/5079952eb4d4d7f63709796944e2111dcfcb462c))
- vault: a launcher call on a locked profile leaves an unlock that is mounting it alone (#926) ([5e6e05c9a87d](https://github.com/nulavio/nulavio/commit/5e6e05c9a87d88d119e4e714209b0eadc1c3682b))
- search: name an engine that is not curated with its host in every sentence (#927) ([c46c153ebaa3](https://github.com/nulavio/nulavio/commit/c46c153ebaa30d23a11cd7013766c0c3c6cc05ce))
- release: dnf recovery block requires curl 8.4 and skips a write R2 already holds (#923) ([5f6a42503c55](https://github.com/nulavio/nulavio/commit/5f6a42503c559e115813c067277da1d1706c030b))
- site: the unlock caption and the engineering pages say what R89 leaves readable (#928) ([36f5982901b9](https://github.com/nulavio/nulavio/commit/36f5982901b9470419443515853f595678a9e88e))
- shell: Immersive keeps the toolbar while the engine draws a camera or microphone grace-period icon (#938) ([0a726c9a441d](https://github.com/nulavio/nulavio/commit/0a726c9a441dee3184fcbf7ab6421d97e9dbe60f))
- sbom: the committed preview SBOM names no branch commit and takes its serial from its content (#937) ([d99e2beb7612](https://github.com/nulavio/nulavio/commit/d99e2beb761291bd25ed01322f976a0aee8a7857))
- shell: the new tab says uBlock Origin is loading its lists until it filters (#939) ([fd2b5e93d088](https://github.com/nulavio/nulavio/commit/fd2b5e93d088c85cc0ca2075cbad0049a66e5d8d))
- launcher: a malformed URL, settings field or manifest gives a message, not a traceback (#936) ([3d9afd343091](https://github.com/nulavio/nulavio/commit/3d9afd3430919874dfd71ac59575b2349e7f4f98))
- release: companion\_version.py says in one line when the Gradle file is missing (#948) ([a6323aa1542d](https://github.com/nulavio/nulavio/commit/a6323aa1542d405ffcdd141905d9264af0f7717b))
- launcher: a temporary profile starts whatever other mounts are named (#951) ([654f75e1691e](https://github.com/nulavio/nulavio/commit/654f75e1691e0370dadcc6c3f17e257fa17d93ec))
- launcher: confined mode puts Downloads and the settings back at a linked $HOME (#950) ([8bbee0f37748](https://github.com/nulavio/nulavio/commit/8bbee0f377486dc11be7f5f5d959bf1a350a9dd8))
- vault: refuse a P.vault that is a link, not a folder or another user's (#952) ([0a21c60fba59](https://github.com/nulavio/nulavio/commit/0a21c60fba597bd93ca3ca045e701962cbc468ff))
- launcher: report the malformed inputs #936 left in doctor, extensions list and profile list (#963) ([76f6e27303e0](https://github.com/nulavio/nulavio/commit/76f6e27303e0a624c082af902d1041d0c0d4fb59))
- launcher: doctor rates a stopped profile's prefs as its next launch loads them (#962) ([7262f2fe4b97](https://github.com/nulavio/nulavio/commit/7262f2fe4b976ba3769e18a5dd797ea4b8c3d048))
- vault: refuse a P.vault that is a link or not a folder, never a plain profile (#964) ([bedc95b5abad](https://github.com/nulavio/nulavio/commit/bedc95b5abad7f6dc82c1a4162bf7fe8cfe1c582))
- launcher: a confined $HOME must lead to the resolved home itself (#961) ([2834c6241cf4](https://github.com/nulavio/nulavio/commit/2834c6241cf496e317a88e6d725b840ac781783c))
- settings: say a search choice only from the list read after it (#978) ([c88db87b97a5](https://github.com/nulavio/nulavio/commit/c88db87b97a5d17fd0d57b5aaabf0e1c214fb9e6))
- launcher: every doctor check's name and detail stays printable UTF-8 (#975) ([4fb9db7b3da5](https://github.com/nulavio/nulavio/commit/4fb9db7b3da5a4001b9c1db819ca63aafd5ee546))
- launcher: confined mode refuses links that loop or change while followed, without a traceback (#976) ([35167102c751](https://github.com/nulavio/nulavio/commit/35167102c7510fe8d3a18258c022cc777156849d))
- shell: the new tab's content-filter line and welcome row follow a uBlock Origin disable (#977) ([fc57b1ba85fa](https://github.com/nulavio/nulavio/commit/fc57b1ba85fa37ec7eabf625bc1e87065cb02e99))
- passwords: the look-alike reason says you can continue only when Continue is offered (#994) ([4d6432a990a6](https://github.com/nulavio/nulavio/commit/4d6432a990a6cf1626ded840a2388d27f88a54a5))
- passwords: a confirmed look-alike entry with a tab or other whitespace confirms nothing (#995) ([4450f4520594](https://github.com/nulavio/nulavio/commit/4450f4520594b5899f5ce5f262cf4fba5daded2c))
- release: refuse a redirect whose Location cannot be read and close its reply (#987) ([1129056d1368](https://github.com/nulavio/nulavio/commit/1129056d1368b8fab9365158b3fc4ec00794140e))
- release: companion\_version.py refuses in one line when git's message is not in Python's encoding (#988) ([6a0c1f784276](https://github.com/nulavio/nulavio/commit/6a0c1f784276b307935c0741fd30ecaaec19f6ee))
- launcher: a zram swap row with a backing device or a disk node counts as swap on disk (#999) ([daaaa227ddd3](https://github.com/nulavio/nulavio/commit/daaaa227ddd323ef5c87c58d532dc7320c0664ba))
- vault: a lock request on a plain profile unmounts nothing (#996) ([11fa7988f417](https://github.com/nulavio/nulavio/commit/11fa7988f41753e58e9ffe3e663ca6706e271c64))
- release: autobuild.py reports git's message in one line when Python cannot decode it (#998) ([4914c06dfc9b](https://github.com/nulavio/nulavio/commit/4914c06dfc9b5682a9d243dfa7eed935fecd60f5))
- vault: status, run and an already-open unlock go by the mount's type (#1011) ([ecc25815b305](https://github.com/nulavio/nulavio/commit/ecc25815b305db92ae566a6ab8a78093f665c5df))
- ci: the KeePassXC step waits for the stored key and recovers the popup's lost connection (#1012) ([37694239919c](https://github.com/nulavio/nulavio/commit/37694239919cde16fb05960b5176046d4486b829))
- vault: refuse a non-regular file at the record's temporary name at once (#1019) ([95404a823f80](https://github.com/nulavio/nulavio/commit/95404a823f804b4de6f5d3278b700cf8a68cd332))
- vault: refuse a key file whose envelope has an unknown method or a non-string id (#1020) ([c59cee19426d](https://github.com/nulavio/nulavio/commit/c59cee19426d43b72973b41849ff35d0e0c4381d))
- vault: undo an interrupted protection only through its own volume (#1017) ([11331a8e74a3](https://github.com/nulavio/nulavio/commit/11331a8e74a33684a6cac5d12fccb5a490de5cc4))
- ai: stop a profile that the end stopped as it started only once (#1025) ([de90cef55579](https://github.com/nulavio/nulavio/commit/de90cef55579c7c3773abe172ca3809a57287d16))
- vault: refuse a key file with duplicate envelope ids or a generation that is not a whole number (#1027) ([453aa07d4745](https://github.com/nulavio/nulavio/commit/453aa07d4745a97f1ee84f40fe1f4baa81aa818e))
- vault: settle an interrupted protection before the chooser starts a profile (#1028) ([e83a1cb0d8e6](https://github.com/nulavio/nulavio/commit/e83a1cb0d8e6ee4819feaed619ce86d96bc7fcb7))
- ci: the KeePassXC step acts on no popup once a dialog is taken, and every way out leaves a report (#1030) ([361a2d5a8d2a](https://github.com/nulavio/nulavio/commit/361a2d5a8d2a3aca1ac9cc38a18a74f19a64c575))
- ai: read the end of stdin even when the client stops reading stdout (#1026) ([7fe35934f899](https://github.com/nulavio/nulavio/commit/7fe35934f8994be480433b3e96e37bc66f968e2d))
- vault: Vault.load() reads a key file that overflows or nests too deep as damaged (#1039) ([a81896cb3053](https://github.com/nulavio/nulavio/commit/a81896cb30537ef6028ae7b66ac208d3c50ce070))
- vault: nulavio run looks at the mount table again right before the engine starts (#1042) ([e226aa2acd42](https://github.com/nulavio/nulavio/commit/e226aa2acd4261b3682db1e01275f848cd2a6895))
- ai: logs of nulavio ai serve never wait for a stderr nobody reads (#1047) ([fdef24fa11c5](https://github.com/nulavio/nulavio/commit/fdef24fa11c50d99d1f4e1d3a676c08e446e3afb))
- vault: the Shell's profile menus settle an interrupted protection first, and the undo waits for an engine it can see (#1043) ([63b3626895f0](https://github.com/nulavio/nulavio/commit/63b3626895f0c300cca11a15ad855e3d4ff2de3d))
- ci: the KeePassXC step keeps the Connect tab once a dialog is taken, and a Ctrl-C at teardown keeps the report (#1044) ([3dc0be366097](https://github.com/nulavio/nulavio/commit/3dc0be3660973f05c534f81bbeceec950eb3223b))
- tests: stop a session's engines before unmounting its volumes (#1046) ([bce539ed3375](https://github.com/nulavio/nulavio/commit/bce539ed33751e18de09a60c3bed8adc6f473233))
- vault: a lock and nulavio run's first look read the mount table strictly (#1060) ([dd522aa7f379](https://github.com/nulavio/nulavio/commit/dd522aa7f379b9815f89c27df384de7e364a0a20))
- ai: bound the tool calls queued behind the one in progress (#1063) ([1f12398ba7b5](https://github.com/nulavio/nulavio/commit/1f12398ba7b5ba10bee95f0c1e4c86be70f1b966))
- vault: status never shows an unchecked copy that stood in for a key file that names no profile (#1061) ([3491624a5aa1](https://github.com/nulavio/nulavio/commit/3491624a5aa1d5ed0ace05a08f6856592ed67cdf))
- launcher: refuse a profile, agent or pref name ending in a line feed (#1056) ([1c34163ab64b](https://github.com/nulavio/nulavio/commit/1c34163ab64b23bb604b3d1be28d352060d427d1))
- release: keep an at sign in release notes from mentioning anyone (#1082) ([c30ed31c245d](https://github.com/nulavio/nulavio/commit/c30ed31c245defbfbfafe9e0b528c1cf4baa96a0))
- install: refresh only Nulavio's APT source before installing (#1085) ([9fbeaf2404db](https://github.com/nulavio/nulavio/commit/9fbeaf2404db99f8fc00f7fc82f74ffb19e46cea))
- vault: settle only a real folder at P.plaintext-migrating (#1068) ([a1a0611cab59](https://github.com/nulavio/nulavio/commit/a1a0611cab5931a5cae107049502caed33dd1996))
- vault: wait one more grace period for an engine lock that cannot be read (#1076) ([dffa948d799d](https://github.com/nulavio/nulavio/commit/dffa948d799d664da0fd48819353b6d6012e79e7))
- release: show why apt failed and retry a passing network error (#1095) ([49aca31275c2](https://github.com/nulavio/nulavio/commit/49aca31275c2dd7d389bdbd49777f3c39457da4a))
- chooser: read the mount table with a bound, so an open protected profile reads as unlocked (#1096) ([055cfd4fa03a](https://github.com/nulavio/nulavio/commit/055cfd4fa03a6c8ca03782495f94fc52b88fd3e2))
- vault: routing and "Open link in profile" settle an interrupted protection first (#1066) ([7ffe9ce6fca1](https://github.com/nulavio/nulavio/commit/7ffe9ce6fca142f726f24ae3773e3667cf52061d))
- release: skip an advisory file name that ends in a line feed (#1116) ([5f4aecbc7bac](https://github.com/nulavio/nulavio/commit/5f4aecbc7bac9eb89f7302f5ac0bcc30c377a1c0))
- release: show why dnf or check\_deb's apt failed and retry a passing network error (#1103) ([9885c2d2e011](https://github.com/nulavio/nulavio/commit/9885c2d2e011ab0cf629c5d80cddd009cdb99cea))
- vault: a process that got a crashed engine's PID is no engine for the launcher or the Shell (#1074) ([54e313bdbb9d](https://github.com/nulavio/nulavio/commit/54e313bdbb9d3499e0555338c59de357ddca85ea))
- release: keep a bare URL's destination in the release notes (#1119) ([7f4c365f9cf1](https://github.com/nulavio/nulavio/commit/7f4c365f9cf190a01a9288ae4e2decc5a699cc39))
- routing: say why "Open link in profile" opened nothing (#1133) ([f983d2d74962](https://github.com/nulavio/nulavio/commit/f983d2d74962f1f59595134346254b74a53d6fc4))
- vault: a lock with P.vault refused unmounts only a gocryptfs volume visible at P (#1127) ([b4e97569e134](https://github.com/nulavio/nulavio/commit/b4e97569e1340b476c5d69d0fdb2bf99d472e66b))
- research: write the KeePassXC step's report.json atomically (#1118) ([b6bab5e09707](https://github.com/nulavio/nulavio/commit/b6bab5e097070d93c12d038dfc952ff26cff121a))
- routing: rules and held links name their profile by id and directory (#1130) ([7d28cceac86b](https://github.com/nulavio/nulavio/commit/7d28cceac86bde04b8aee083282bd0f4ec92d28f))
- vault: the launcher asks the engine's own fcntl lock before /proc (#1142) ([5408526d4393](https://github.com/nulavio/nulavio/commit/5408526d43933c12625657188119dce4d6279406))
- release: show why dnf failed in make\_rpm, check\_rpm, test\_update\_key and check\_published (#1139) ([b25f8d3ada00](https://github.com/nulavio/nulavio/commit/b25f8d3ada000c6eb911ecf3e69c6eb5811c61fe))
- shell: a web-services menu item names its service, across the event page's lives (#1153) ([f21afd4ea2e2](https://github.com/nulavio/nulavio/commit/f21afd4ea2e24fab66dbeaf0d7f55dc69b5e5d70))
- vault: the watcher on a refused P.vault unmounts only a gocryptfs volume visible at P (#1183) ([85dabc98a7ea](https://github.com/nulavio/nulavio/commit/85dabc98a7ea8c0f8d75100d1f09ebbf6d02eacc))
- site: honest claims on encrypted profiles, Mullvad and Tor, and the Companion APK (#1182) ([0125ea8cec13](https://github.com/nulavio/nulavio/commit/0125ea8cec133f95c1cf6844298f594d3a2dc065))
- vault: never undo an interrupted protection over a P that no protection leaves (#1184) ([1878090e23c1](https://github.com/nulavio/nulavio/commit/1878090e23c131d10a8c87f09cfe0ccbe88fbe2d))
- release: the signing tests print dnf's reason when it refuses a repository (#1196) ([f69988affbaa](https://github.com/nulavio/nulavio/commit/f69988affbaa49de3c7fdd91c1c773fa8e8dd7ca))
- site: qualify card 03's opening and scope the fingerprinting ranking to PrivacyTests.org (#1195) ([006fa464edc3](https://github.com/nulavio/nulavio/commit/006fa464edc3e9c2ce9fddf0cf81457a185ae8dc))
- site: reflow the landing at larger reader font sizes (#1202) ([bb064483f1be](https://github.com/nulavio/nulavio/commit/bb064483f1be0091fd646635fbf782617c2b8221))
- search: show account sign-in after choosing the provider (#1204) ([d7b87de2bc55](https://github.com/nulavio/nulavio/commit/d7b87de2bc55c103b7acb1ff877acbbcf95d4090))
- vault: show Fedora and Ubuntu dependency commands (#1207) ([dd61e1ab9d29](https://github.com/nulavio/nulavio/commit/dd61e1ab9d2929d1ff918343d2c55d941eab6fb2))
- companion: report failed computer removal saves (#1208) ([a71e137ec5f1](https://github.com/nulavio/nulavio/commit/a71e137ec5f17209dbdb6e18f7ea844c144fa94f))
- assistant: preserve newer drafts after a stop or error (#1210) ([8d9647a01d30](https://github.com/nulavio/nulavio/commit/8d9647a01d3065fcb47b7835c3c7da7d0ff16ea9))
- site: keep engineering scene controls reachable (#1220) ([6c5172e008c4](https://github.com/nulavio/nulavio/commit/6c5172e008c4b7d6b15fc9214b7596b65db5d248))
- companion: report Android key protection accurately (#1218) ([bc776089bc3e](https://github.com/nulavio/nulavio/commit/bc776089bc3e74cfeb5158fb231a9a5474fa6753))
- shell: keep immersive controls reachable on diagonal moves (#1222) ([ebbc926e3dfd](https://github.com/nulavio/nulavio/commit/ebbc926e3dfd9db4a2c1da27ad6e37b263334435))
- site: fit the full comparison on portrait printouts (#1228) ([cf10adecb609](https://github.com/nulavio/nulavio/commit/cf10adecb609369c3b45fd717512daa25f6f15ae))
- site: select the size-specific tab favicon (#1216) ([187413cd24db](https://github.com/nulavio/nulavio/commit/187413cd24db28e101cdcf4d0867e01c6d1b91f8))
- tests: reject invalid frame addresses in fixture pages (#1225) ([95f8b322e3f0](https://github.com/nulavio/nulavio/commit/95f8b322e3f0a7b541a4501016046a16fc4660f4))
- release: reject autolinks in what is new records (#1233) ([2f02c781fdcb](https://github.com/nulavio/nulavio/commit/2f02c781fdcbc5fa6bf440fdbd77d57f000c139a))
- shell: accept long LibreTranslate menu item IDs (#1230) ([2badf6dfd18c](https://github.com/nulavio/nulavio/commit/2badf6dfd18c1d49cc361d2235a9dfc8f6367153))
- site: cover fractional hero widths and strengthen link underlines (#1231) ([74ff4c2a9091](https://github.com/nulavio/nulavio/commit/74ff4c2a909195ee3515868b2cc536898ef97181))
- launcher: preserve saved values when introducing ordinary seeds (#1237) ([3777202fd42f](https://github.com/nulavio/nulavio/commit/3777202fd42f64455abdd042a722f6b8eee8c347))
- assistant: wait for the conversation before enabling Send (#1232) ([a7fc10496c4b](https://github.com/nulavio/nulavio/commit/a7fc10496c4bc153a46bbd0952034a6bc63553dd))
- shell: keep the page behind the immersive toolbar (#1244) ([eb241492ee40](https://github.com/nulavio/nulavio/commit/eb241492ee4030227c86deb41a7a3906eb458b2f))
- release: clarify checksum coverage and the 0.3 local HTTPS notes (#1246) ([10c9cec783de](https://github.com/nulavio/nulavio/commit/10c9cec783dee49e6fa1da1a89bfc56b4ac664cf))
- release: reject portable archives from another release (#1248) ([bca4f5470619](https://github.com/nulavio/nulavio/commit/bca4f5470619d18fe6ee894fb3ab79ef85c69adb))
- site: check captured words in media manifests (#1245) ([cbbcca120c27](https://github.com/nulavio/nulavio/commit/cbbcca120c278d86efa3f9c303b43a2b9c892957))
- shell: keep the profile selector readable on first open (#1243) ([284754902023](https://github.com/nulavio/nulavio/commit/284754902023487dc0514d42d40110cdf1da8b0c))
- launcher: keep profile paths with a line feed on one line (#1250) ([f1cfdd418c66](https://github.com/nulavio/nulavio/commit/f1cfdd418c66c78a3dfbe385b19a037998f36ea8))
- site: bind scene stills to their source recordings (#1251) ([cd4f61c60f10](https://github.com/nulavio/nulavio/commit/cd4f61c60f10b0e2295ca54f3e36386b89100dbe))
- deps: install development tools from pinned wheels only (#1249) ([01d529af97c8](https://github.com/nulavio/nulavio/commit/01d529af97c8a3b4ccd6f6ddbdfc4a7dae0935a9))
- shell: copy the recovery guide address from either refusal (#1247) ([25e0746e90fd](https://github.com/nulavio/nulavio/commit/25e0746e90fd24844d73cfd84270dcd890d2b7c8))
- settings: say when suggestions are sent from normal windows only (#1253) ([71ffb5f32081](https://github.com/nulavio/nulavio/commit/71ffb5f3208170aeb71607c3e59f96b6b36ea40f))
- site: read rel, the head's end and a title's text as HTML does (#1259) ([f66c836b7ef3](https://github.com/nulavio/nulavio/commit/f66c836b7ef33b2e4e6ebf63f4068c774bb5cf78))
- site: the manual download check stops when its key listing fails (#1260) ([f9b16e30d554](https://github.com/nulavio/nulavio/commit/f9b16e30d5546c13accb87020efd7c7724f5ef90))
- site: leave the agent instruction files out of the build (#1262) ([171325e21b35](https://github.com/nulavio/nulavio/commit/171325e21b353557789aa6fa16b00e018aa291c1))
- release: the extension watch reads a shrinking versions list as unavailable and advises the refresh only for a checked target (#1268) ([c6f6c10facc1](https://github.com/nulavio/nulavio/commit/c6f6c10facc164a2ff4f223c4a512ca94c2e994f))
- brand: a failed social rollback keeps the old files, and a failing run removes only a directory it holds (#1269) ([23eb7ec47b39](https://github.com/nulavio/nulavio/commit/23eb7ec47b3977557c8531a67d0c9c183963f602))
- install: the Ubuntu steps ignore the reader's curlrc and TMPDIR, and remove their folder (#1278) ([dfa4b76fe297](https://github.com/nulavio/nulavio/commit/dfa4b76fe29735d9d4aa9d418954d5b987a8be24))

### Documentation

- readme: status names the published release, Ubuntu and no test count (#878) ([44efd6095d49](https://github.com/nulavio/nulavio/commit/44efd6095d4916cae114b80abe5c5168d27d1d6e))
- guard: say which findings the review can undo and what the others offer (#876) ([b834947cf65e](https://github.com/nulavio/nulavio/commit/b834947cf65ed24cee688a2c4346eff01bc5af79))
- security: 161.0-0.1 published 83.4 h after Firefox 161.0, deadline missed (#911) ([86d197641d41](https://github.com/nulavio/nulavio/commit/86d197641d414aa0ea532913fd4440e6e666c374))
- say the browser on its own contacts no Nulavio server (launcher, RPM, overview) (#965) ([22a574511272](https://github.com/nulavio/nulavio/commit/22a574511272aba7d9675bf3b05e6a736b68c553))
- say the browser on its own contacts no Nulavio server (DEB, Flatpak, README, prefs, mock-ups) (#966) ([aeed4a28993b](https://github.com/nulavio/nulavio/commit/aeed4a28993b792ef1c6ca88be220b4b561dae7d))
- vault: the #1032 refusal is 'staging-refused' since #1069 (#1180) ([086a2f660358](https://github.com/nulavio/nulavio/commit/086a2f6603581b9b6c7d74ecc4236ec827e13a8d))
- launcher: record confined downloads on linked home folders (#1200) ([ea6b0987cc1f](https://github.com/nulavio/nulavio/commit/ea6b0987cc1fe98ff0584e71e71bd7afa0719eb5))
- compatibility: record password manager CI results (#1201) ([24d1b4226b75](https://github.com/nulavio/nulavio/commit/24d1b4226b75a6778a0afe4edaf748c249900951))
- clarify the default AI agent profile in both READMEs (#1205) ([5bf5dc13e51f](https://github.com/nulavio/nulavio/commit/5bf5dc13e51f3ba6d5f19b1b36159a465ba03229))
- site: clarify waitlist link privacy (#1209) ([8ae960cb2b6f](https://github.com/nulavio/nulavio/commit/8ae960cb2b6f54937121e6eecdda049e5ac93aa4))
- site: clarify protection from the first launch (#1217) ([01fb59eb4723](https://github.com/nulavio/nulavio/commit/01fb59eb47237d6660b4f69a8ef4c2e5d3611229))
- security: update the Companion tooling risk record (#1226) ([0043441fb5ab](https://github.com/nulavio/nulavio/commit/0043441fb5ab3987d6ba9c4112e3b41d113c84af))
- review: clarify launcher downgrade filtering (#1227) ([44b31ede9616](https://github.com/nulavio/nulavio/commit/44b31ede96160099cab937277eca0dfdb99ea4e5))
- guard: define the scope of launcher checks (#1224) ([1036df9f2fb1](https://github.com/nulavio/nulavio/commit/1036df9f2fb12e72f8d94e16b8cca31ec05b1cbf))
- security: correct Companion discovery risk in R49 (#1234) ([be74444937a1](https://github.com/nulavio/nulavio/commit/be74444937a1a6a36f6eaaafe3def1c2fb417ac4))
- passwords: explain private look-alike exception lifetimes (#1235) ([6d88448035b8](https://github.com/nulavio/nulavio/commit/6d88448035b8e151056b1f6b9056d7f7dd10ac21))
- security: scope startup controls by package format (#1236) ([08046b375ef9](https://github.com/nulavio/nulavio/commit/08046b375ef9c54d2d717d95a77940298efdeb70))
- release: summarize the full security review in the 0.3 notes (#1254) ([886692a3d766](https://github.com/nulavio/nulavio/commit/886692a3d766d84df2e3da7fd9b8ea43fcd32197))
- settings: explain what Google sees when you sign in to its services (#1255) ([72d641909066](https://github.com/nulavio/nulavio/commit/72d6419090661fe856259c5170c543037f2c8a87))
- security: private windows, speculative connections and R81 say what the build does (#1279) ([e68a0fca2ed7](https://github.com/nulavio/nulavio/commit/e68a0fca2ed7430df32f16dfb0ec0cc9e66ca175))

### Tests

- content-filter: measure the first-start window before uBlock Origin filters (R91) (#884) ([ca3f160acb0a](https://github.com/nulavio/nulavio/commit/ca3f160acb0a207bbf36fac861c0244bb29bee88))
- shell: test\_shortcuts 12 waits until no profile menu is left loading (#940) ([75e15df9e5a8](https://github.com/nulavio/nulavio/commit/75e15df9e5a83ebc430f719fc9f4fdd4aa7bfbc5))
- confine: the real-bubblewrap probes take their paths as arguments of a fixed script (#990) ([2ed1dddaa437](https://github.com/nulavio/nulavio/commit/2ed1dddaa43769226e0bdfa3d3d8894b7ecd84d4))
- confine: resolve the real-bubblewrap fixture roots, as WrapTest's (#997) ([aea7b29ccf04](https://github.com/nulavio/nulavio/commit/aea7b29ccf049c9ebe944e216e0f99a2957dbc2e))
- first-start-filter: tell a missing browserAction API apart and place the browser traces by span (#1000) ([d40d453ffb66](https://github.com/nulavio/nulavio/commit/d40d453ffb66c31f17c71300928afcc8c15d4483))
- harness: keep each engine argument whole under a TMPDIR with a space (#1002) ([c16d7f9b0091](https://github.com/nulavio/nulavio/commit/c16d7f9b00918eae11d8f1ec6fdd0bbff586122e))
- launcher: unit tests hold under any file system encoding and TMPDIR (#1010) ([2c469c09ef04](https://github.com/nulavio/nulavio/commit/2c469c09ef04e1ba9b0af72d55af39f2d69c068d))
- harness: keep a CR or LF in a dry-run path whole (#1009) ([e19972f2436d](https://github.com/nulavio/nulavio/commit/e19972f2436d073e59128513b98cac238f2b9c76))
- filter: set the line's 'active' against the start running then (#1008) ([a143f8518e94](https://github.com/nulavio/nulavio/commit/a143f8518e9487db35abab7698e015305e27aeba))
- vault: escape every mount-table fixture row as the kernel does (#1018) ([d01d6e5c3090](https://github.com/nulavio/nulavio/commit/d01d6e5c30906bca8d86a4a1ce17f6598fe9daa6))
- unit: stand-ins and fixtures take TMPDIR quoted, so a space or a quote breaks none (#1021) ([af1b4fcdf529](https://github.com/nulavio/nulavio/commit/af1b4fcdf529b4cc4e38c30cd2f7b3812f695712))
- layout: wait for the applied preset after the settings picker settles (#1110) ([bdfa42b23ce8](https://github.com/nulavio/nulavio/commit/bdfa42b23ce80be0d55deef53b623b439fe36612))
- unit: GnuPG tests fail, not skip, in CI without gpg (requires\_gpg) (#1138) ([55c6cd087f9f](https://github.com/nulavio/nulavio/commit/55c6cd087f9f468913db3ff94093cfe00146bd14))
- deps: read requirements as bytes, refuse a BOM or coding line, end-anchor pins (#1194) ([f15b2312b5fe](https://github.com/nulavio/nulavio/commit/f15b2312b5fefd4b6f5fb79f1002b4b9d1170c67))
- routing: wait for held-link pages before reading them (#1199) ([8cd95d3f69dd](https://github.com/nulavio/nulavio/commit/8cd95d3f69dd9aade778cfa44083ac42434a2bfe))
- unit: report each GnuPG lookup with its location (#1203) ([7d43f0d7851c](https://github.com/nulavio/nulavio/commit/7d43f0d7851c8797e3bd4a391cafd1f291f88fc8))
- harness: preserve UTF-8 download paths under ASCII (#1221) ([c06cb0ef125a](https://github.com/nulavio/nulavio/commit/c06cb0ef125a4e0ecafa6ab99caa6f097989eb0b))
- confine: keep TMPDIR characters out of absolute settings (#1211) ([2ee1f5483106](https://github.com/nulavio/nulavio/commit/2ee1f5483106183680f9ae41cf110d0766c0441d))
- integration: clean up fixtures after session errors (#1213) ([b09fa39c49f5](https://github.com/nulavio/nulavio/commit/b09fa39c49f5332ee426ae433f04e7c2ef27f69f))
- vault: stabilize engine lock fixtures (#1214) ([b26508414019](https://github.com/nulavio/nulavio/commit/b26508414019b13163ad850004f10cb3904356e7))
- release: handle spaces in fixture Python paths (#1215) ([7f8349d0ba37](https://github.com/nulavio/nulavio/commit/7f8349d0ba37cac9723a787b7461b16d73304925))
- assistant: check temporary navigation grants and cleanup (#1223) ([2d6e354fcf3d](https://github.com/nulavio/nulavio/commit/2d6e354fcf3db6e2acfb6b2323c12f407c2fd6b4))
- routing: check the bound profile path for a held link (#1242) ([8fe2d0eb44e0](https://github.com/nulavio/nulavio/commit/8fe2d0eb44e099dbc5c1d9dad7df0c370b5bf10e))
- ai-review: share the site's paths filter matcher, which refuses ?, + and \[\] (#1263) ([8d60ddf6a167](https://github.com/nulavio/nulavio/commit/8d60ddf6a167fbbf0ee9f90db98cd1408b5bf6e3))
- child-env: the #833 guard reads unpacking, class-body names, same-name scopes and nested classes (#1266) ([3521b77ea8d8](https://github.com/nulavio/nulavio/commit/3521b77ea8d8f06851aac83d920bfc51e59f1a31))
- site: record\_site's wrapper tests run only on their podman stand-in (#1267) ([9979d24ace20](https://github.com/nulavio/nulavio/commit/9979d24ace20ff087c8020e9d79037cdca75dffd))
- site: the paths check follows symlink/.. reads and YAML quoting (#1265) ([f78df3b2c3c3](https://github.com/nulavio/nulavio/commit/f78df3b2c3c33bf957213288e4ae50378d4a1647))
- the release-script stand-ins refuse a PATH that passes them over, and every GnuPG fixture leaves room for the agent socket (#1272) ([0bb816a23980](https://github.com/nulavio/nulavio/commit/0bb816a2398085724b30918fbfe5af1cd68d1114))
- site: the server-claim check reads each clause, passive data claims, captions and accessible text (#1277) ([66768a8929b0](https://github.com/nulavio/nulavio/commit/66768a8929b081a68f99a025a75dc6922cae3b0f))
- release: the package-manager log stand-ins refuse a PATH that passes them over, and read a mount from the right (#1280) ([8e95c055e83f](https://github.com/nulavio/nulavio/commit/8e95c055e83f2a7998d00208224f8c525d8ca840))

### Maintenance

- release: record v161.0-0.1 (#910) ([25fd51bb9a8a](https://github.com/nulavio/nulavio/commit/25fd51bb9a8ab16e70f1cf5b69b77fa31dd01582))
- extensions: pin Proton Pass 1.44.0 before the watch fails on 1.41.1 (#917) ([fc4a85b5d96a](https://github.com/nulavio/nulavio/commit/fc4a85b5d96a5544ebd84d9459376c61b52d6386))
- extensions: pin uBlock Origin 1.77.4, Bitwarden 2026.11.0 and 1Password 8.12.46.29 (#924) ([584809ce3232](https://github.com/nulavio/nulavio/commit/584809ce32321c65d8e419eb3d2ea844cec44670))
- deps: Gradle 9.9.2, AGP 9.5.3 and bcprov 1.87 for the Companion, with verification metadata (#1175) ([e24bebaa8589](https://github.com/nulavio/nulavio/commit/e24bebaa858949af6636418d9dc1f0b2d617b416))
- deps: ruff 0.17.6 and hypothesis 6.170.17, with ruff's new SIM102 fixed (#1166) ([3d0a7cdb1b05](https://github.com/nulavio/nulavio/commit/3d0a7cdb1b05e929c11eeae95a18bb1434346b4e))
- deps: scorecard-action 2.6.0 and upload-sarif 4.39.5, with the GHSA-vqf5 exception moved (#1179) ([ced01d170937](https://github.com/nulavio/nulavio/commit/ced01d170937acee0b7f4dfa8e4707353a1791a2))

### Build and CI

- companion: check the Companion's version on pull requests that change the app (#915) ([f59ca65fe8c3](https://github.com/nulavio/nulavio/commit/f59ca65fe8c3182c660bd4853a336f5a63dbece0))
- deps: Bump library/ubuntu from \`262df65\` to \`29ac5e6\` in /ci/containers in the base-images group (#1157) ([129c05dcac14](https://github.com/nulavio/nulavio/commit/129c05dcac14b9c2202c46988abbdc0cd54d070b))
- deps: Bump wrangler from 4.158.0 to 4.167.0 in /ci/site in the site-deploy group (#1158) ([6bb9d3fbaf2b](https://github.com/nulavio/nulavio/commit/6bb9d3fbaf2bbb357088666cf29d4bb8a1293eb2))
- engine: prepare the alpha for Firefox 161.0.1 (#1241) ([db472500375c](https://github.com/nulavio/nulavio/commit/db472500375cbadf645a1401b7bdc23f17e2cb8d))

[Full changelog](https://github.com/nulavio/nulavio/compare/v161.0-0.1...8e95c055e83f2a7998d00208224f8c525d8ca840)

### Install and verify

Install or upgrade on Fedora or Ubuntu: https://nulavio.net/en/download/

On Ubuntu, `nulavio.sources` from the download page has the SHA-256 `f77857a1515bcf9cb07a5e213f0525e36784e1d47bafb700f9d3e158fc537745`.

Nulavio Companion, the Android app for phone unlock: `nulavio-companion-0.2.2.apk`. Its signing certificate's SHA-256 is `d78d255ac7d83cc3e70d946921a5921c76dd92d9b865fcd12893b36d2ae9d3be` (`apksigner verify --print-certs nulavio-companion-0.2.2.apk` prints it).

`SHA256SUMS` lists every release asset except itself and its detached signature, `SHA256SUMS.asc`. First verify the signature with key `298A9093BAABB26F79BB29F4BF47E5FA9EDB8DB1` as shown on the download page. Every release asset also has a GitHub build-provenance attestation from the release workflow on `main`. Verify it with both options below.

```sh
gh attestation verify <file> --repo nulavio/nulavio \
  --signer-workflow nulavio/nulavio/.github/workflows/release.yml --source-ref refs/heads/main
```

[Build and test run](https://github.com/nulavio/nulavio/actions/runs/47806756262).

[Security changelog](https://github.com/nulavio/nulavio/blob/main/docs/security/changelog.md) and [published advisories](https://github.com/nulavio/nulavio/security/advisories). Commit categories are not a vulnerability assessment.


<!-- release:v161.0-0.1 -->
## [161.0-0.1](https://github.com/nulavio/nulavio/releases/tag/v161.0-0.1) — 2026-11-28

Nulavio 161.0-0.1, built from Firefox 161.0 (commit 1c64e2b455cc).

### What's new

An urgent security update of the alpha, with the engine on Firefox 161.0 and Mozilla's security fixes. Also, the look-alike login warning now covers frames, with fixes in AI agents, the assistant, phone unlock and confined mode.

#### Changes that need your attention

- The assistant's keyword in the address bar can no longer be a search engine's alias. An engine given that alias in Settings loses it.
- Confined mode (--confined): a Downloads or data folder that is a link now works (not yet when the home folder itself is a link: downloads are then lost, so download without --confined). Some layouts are refused with a message that says what to do, such as an engine unpacked in Downloads.

#### What is new

- The look-alike login warning also checks password fields inside a page's frames, with the site of the frame and of each page around it.

#### Fixes

- The engine moves to Firefox 161.0, with the security fixes of Mozilla's advisory mfsa2026-131, of high severity.
- The assistant sends the provider only the origin and path of an included page's address, without its query or fragment, and shows that address.
- A page or selection included in the assistant no longer goes with a message after you switch tabs, and does not come back after a Task or a retry.
- The look-alike login warning no longer asks for the Primary Password when you use a password field on any site.
- In a private window, Continue on the look-alike login warning no longer saves the pair in the profile: it is kept in memory until the last private window closes.
- A new phone unlock request cancels the earlier request for the same profile.
- A profile an AI agent used starts normally again: the agent's temporary preferences are removed when its session ends. A profile the Guard already stops is cleared by its next agent session; or, with it closed, remove the remote.prefs.recommended and nulavio.ai.\* lines from its prefs.js.
- Settings no longer offer five agent permissions that no tool checked, and the level hints say only what a tool checks.
- An AI agent no longer asks questions that could only end in a refusal: the call is refused before the question.
- In Immersive, the toolbar stays in view while a site uses the location or a serial port, as it already did for the camera, the microphone and the screen.
- The Encrypted DNS only option says which names the computer's resolver still answers.
- On Ubuntu and Debian, the automatic update fails and says so in the log when Nulavio's index cannot be fetched, instead of reporting success.

In Portuguese and English: https://nulavio.net/novidades/161.0-0.1/ and https://nulavio.net/en/whats-new/161.0-0.1/

### Features

- passwords: the look-alike check covers password fields in frames (#757) ([593697f2fb36](https://github.com/nulavio/nulavio/commit/593697f2fb3671b322888ca46b348b963289944b))
- brand: the route is the name's initial, a larger icon mark, neutral secure shield and social art (#858) ([0842c2954edb](https://github.com/nulavio/nulavio/commit/0842c2954edbbd174f4e414b42e8ecf104707c15))
- site: scripted recording pipeline and the site redesign specification (#859) ([a5f401fc1cf7](https://github.com/nulavio/nulavio/commit/a5f401fc1cf71bf730021a768fed4ebf4bea97e2))
- engine: Firefox 161.0 (#893) ([a991d02557b2](https://github.com/nulavio/nulavio/commit/a991d02557b276a63ea52805d57d05e615f57a66))

### Fixes

- shell: Close and Cancel in a window's only tab open a new tab there (#721) ([a19fcf3e404e](https://github.com/nulavio/nulavio/commit/a19fcf3e404ec2c123a1b24e7f2e078fb97405c4))
- passwords: the look-alike check never asks for the Primary Password (#718) ([72071e0b9cdf](https://github.com/nulavio/nulavio/commit/72071e0b9cdf034eb8c74c3a859b7188704aea27))
- ai: stop offering agent permissions that no tool checks (#726) ([53ce7ce09885](https://github.com/nulavio/nulavio/commit/53ce7ce0988510c9386bf6d7cd094e887b5e91c7))
- release: never reuse an uploaded revision with other bytes (#724) ([d7c7baa09453](https://github.com/nulavio/nulavio/commit/d7c7baa094532a482a42be0039b008525186249c))
- assistant: send an included page's address as origin and path, and show it (#727) ([9ec274ad3f82](https://github.com/nulavio/nulavio/commit/9ec274ad3f8264e3abe9c5e09cd6390d6493ccb3))
- launcher: confined mode puts a linked Downloads or data folder back where the browser looks (#719) ([f3fb4a465ca2](https://github.com/nulavio/nulavio/commit/f3fb4a465ca2af04153e84b59267d5c8f5a7ca8f))
- ai: refuse a script before asking while cookies and storage are blocked (#728) ([4dbba3fcbb56](https://github.com/nulavio/nulavio/commit/4dbba3fcbb5670e735113b9c21901c328c5fe892))
- assistant: a Task or a retry leaves no included page in the browser (#731) ([1202a861fed7](https://github.com/nulavio/nulavio/commit/1202a861fed75e85f12f72509e7090d91fbe6d7a))
- shell: the held-link pages leave a window's only tab on a new tab (#735) ([96de41c10192](https://github.com/nulavio/nulavio/commit/96de41c101924483a129de2de2f73e2c07c6299c))
- release: count the revision the dnf index serves too (#729) ([ed06790e48b3](https://github.com/nulavio/nulavio/commit/ed06790e48b3cc546c332e774f4d796ec4d9566a))
- site: the manual download check stops on a failed or foreign signature (#733) ([605b4617f816](https://github.com/nulavio/nulavio/commit/605b4617f81648adaab0de81656c2df864d076cf))
- ai: refuse a call before asking while a permission it needs is blocked (#737) ([19a04c29a3fc](https://github.com/nulavio/nulavio/commit/19a04c29a3fcdd2b4c841f5a5e5038736993c9b5))
- assistant: a chip-list reply that spans a Send is read again (#747) ([da8d783da47f](https://github.com/nulavio/nulavio/commit/da8d783da47f9e12dc9d63858ae23fee299be22b))
- ai: refuse what a click or typing's element needs before interact is asked (#748) ([9cd9af5c6740](https://github.com/nulavio/nulavio/commit/9cd9af5c6740ebd61fd15bc788e9772358721ae6))
- vault: hold every phone-link line to its cap and skip what the parser raises on (#755) ([0b792a689bfd](https://github.com/nulavio/nulavio/commit/0b792a689bfd24c0291db093a77129e5b40dc019))
- packaging: a failed APT index refresh fails the automatic update (#751) ([e457cb7431f8](https://github.com/nulavio/nulavio/commit/e457cb7431f8ef2a3967686c5488a9f4278c2cb1))
- shell: the background closes Shell pages' tabs, one at a time per window (#753) ([cf8b27d5d687](https://github.com/nulavio/nulavio/commit/cf8b27d5d6878931b96552eb8de98ad33b783313))
- site: the manual download check matches the key file before importing it (#752) ([cb6eb08805a8](https://github.com/nulavio/nulavio/commit/cb6eb08805a829eefd0fc95afdfb9b10f11b26fa))
- release: keep package SBOMs valid CycloneDX 1.6 (#767) ([e3ac6558168d](https://github.com/nulavio/nulavio/commit/e3ac6558168d3317b1360cdf0a8313b8e532c28b))
- assistant: check the items the panel opens with against the selected tab before drawing them (#773) ([c38755b43c52](https://github.com/nulavio/nulavio/commit/c38755b43c5289b910d70dbdd1e2d9c09f0c8e2f))
- search: keep the assistant's `@ia` keyword from every search engine (#772) ([5edc45eb991d](https://github.com/nulavio/nulavio/commit/5edc45eb991d4adf2d9d8f56e8f171ebab50a3ec))
- companion: show 'not a Nulavio code' for a malformed QR code instead of crashing (#769) ([19fdc36f510b](https://github.com/nulavio/nulavio/commit/19fdc36f510b041824c9712d7bc3807c45a05c85))
- ai: a page\_read or page\_snapshot result of another shape is a tool error (#771) ([37449b9aaae9](https://github.com/nulavio/nulavio/commit/37449b9aaae9c49ee11dd8d182f8cdb2d1f16340))
- profiles: a tab moved with the engine's own profile menus keeps the profile chosen (#785) ([b64a4c293695](https://github.com/nulavio/nulavio/commit/b64a4c293695058bab9ccb60732d169d018bd6df))
- launcher: confined mode refuses an engine folder that is the home folder or above it (#779) ([3a4571e16359](https://github.com/nulavio/nulavio/commit/3a4571e1635952cee98a73616842546e9b5d52a4))
- launcher: the Guard audits the prefs the engine loads, after user.js is written (#781) ([cdf1a76e9acd](https://github.com/nulavio/nulavio/commit/cdf1a76e9acd5b86d90ef67bd8081932084a5ddd))
- site: deploy the site when browser/config/prefs/ changes (#780) ([299e6a9cea82](https://github.com/nulavio/nulavio/commit/299e6a9cea82330ab67301274e5e4ffe0707d9a8))
- vault: a second unlock of a profile at once finds it open and leaves its folder writable (#783) ([067a0074c4ac](https://github.com/nulavio/nulavio/commit/067a0074c4ac70b978010c115dc1f401218bfec4))
- routing: Open link in profile marks the choice explicit, so no rule is credited (#808) ([114aed17b46c](https://github.com/nulavio/nulavio/commit/114aed17b46cc988c04f7bda1a7d8f046f74b3d9))
- shell: Immersive keeps the toolbar while the location or a serial port is in use (#824) ([0a4cc86123a6](https://github.com/nulavio/nulavio/commit/0a4cc86123a648399da588f4b192c330b8c5b241))
- shell: isolate a search engine's name in the sentences that carry it (#809) ([ccf3afd37b84](https://github.com/nulavio/nulavio/commit/ccf3afd37b84de821696c003094d6c9726e384dd))
- assistant: an item-list reply never puts back an item that left while it was on its way (#813) ([0270a252cb35](https://github.com/nulavio/nulavio/commit/0270a252cb35be1e460285c4aaf7d252f23d1b41))
- passwords: the look-alike warning's Continue saves exactly the pair it showed (#814) ([1d4efab43c00](https://github.com/nulavio/nulavio/commit/1d4efab43c00aa89cdc84fb42c51342a34f2f3e9))
- release: name the package SBOM's root component by the Nulavio release (#818) ([ec2cabe61974](https://github.com/nulavio/nulavio/commit/ec2cabe61974d54b146386fe1ee0f661fadae3b7))
- release: count an extension pin's lag from the first newer version and check its file on every run (#820) ([2427c076000c](https://github.com/nulavio/nulavio/commit/2427c076000c1869ae4ff871af70c4d28c78d539))
- ai: check again what changed while a call read the page or looked a host up (#812) ([edce526a2738](https://github.com/nulavio/nulavio/commit/edce526a2738378f7474bcf592fbaf03dee7c6c7))
- guard: the Shell's start-up rewrite of the fingerprinting set is not reported as made outside (#825) ([8ae2083a2bf9](https://github.com/nulavio/nulavio/commit/8ae2083a2bf946390c12173849391b8d772365c3))
- vault: a new phone unlock request ends the earlier helper's request for that profile (#823) ([f57f78a6417f](https://github.com/nulavio/nulavio/commit/f57f78a6417fed8536f8032a830d877b48404ecb))
- ai: a session in a user's profile removes the prefs the engine saved from its temporary lines (#826) ([532ef2d0dc0b](https://github.com/nulavio/nulavio/commit/532ef2d0dc0b7098f469f07d5ad7205b44e3abc3))
- routing: open held and asked links from other apps in a normal window (#855) ([db9394f4fcb0](https://github.com/nulavio/nulavio/commit/db9394f4fcb0d477d430f89907305e52dfced157))
- ai: name the fields with page text in every tool result as untrusted (#854) ([b6ad3dbae1ae](https://github.com/nulavio/nulavio/commit/b6ad3dbae1ae2a4cdeb248c19bf12e615df66b4e))
- passwords: Continue on the look-alike warning in a private window is not saved to the profile (#851) ([681839b768ed](https://github.com/nulavio/nulavio/commit/681839b768ed6c6d9c910d35c9e95f3efedaa2aa))
- assistant: Send waits for the panel's check of a tab selected meanwhile (#852) ([aa1ceca46a38](https://github.com/nulavio/nulavio/commit/aa1ceca46a38266234f62e51d3510012b4dc22e3))
- ai: cancel every call when the agent's client closes stdin (#853) ([ab06f0450e84](https://github.com/nulavio/nulavio/commit/ab06f0450e84babd8a2897534882ae6eb3ae34e0))
- dns: say which names the computer's resolver still answers under encrypted DNS only (#849) ([0c575a104552](https://github.com/nulavio/nulavio/commit/0c575a1045521b7d1aa1f71e2d5256e1a2f11b5d))
- assistant: a redraw of the panel's items keeps focus on an item's Remove button (#883) ([0c02fbc18c7d](https://github.com/nulavio/nulavio/commit/0c02fbc18c7da735b0ef6511ebbb444b6241edec))
- passwords: keep every look-alike pair confirmed in the profile (#880) ([1e9018d0643a](https://github.com/nulavio/nulavio/commit/1e9018d0643a709afc2258dcc8c0cfb8493adffe))
- companion: version 0.2.1, so the 161.0 release can ship the app (#905) ([1c64e2b455cc](https://github.com/nulavio/nulavio/commit/1c64e2b455ccf41284db6cd75a3c2a4c675dd115))

### Documentation

- security: 160.0.1-0.3 published, with the fixes of the full review (#698) ([ceea4fd7c957](https://github.com/nulavio/nulavio/commit/ceea4fd7c9573f35b4d79a057a0b8de43c0ad81c))
- security: a public summary of the full review (#454) (#716) ([8b7099ad27c5](https://github.com/nulavio/nulavio/commit/8b7099ad27c5854cbd982fe412ad513b92dd7cf3))
- security: look-alike warning, Immersive, window actors and what a locked profile still shows (#745) ([ef33667103bf](https://github.com/nulavio/nulavio/commit/ef33667103bf383f532b3f100530fa0b3f936e92))
- security: S19 says administrators cannot bypass the release approval (#750) ([3464b2c4f25a](https://github.com/nulavio/nulavio/commit/3464b2c4f25a18408630e0654ab64bbbae798c29))
- release: harden the dnf recovery block of the failed-publish runbook (#756) ([196003a436ec](https://github.com/nulavio/nulavio/commit/196003a436eca7af0e1f7963c4440841f5c54d97))
- assistant: an item not drawn yet is checked when the panel draws it (#807) ([93f0436679d5](https://github.com/nulavio/nulavio/commit/93f0436679d591cf7253bcca3bab17ae97129554))
- ai: say where the agent's key is kept and what log rotation drops (#845) ([b4f061e13c2b](https://github.com/nulavio/nulavio/commit/b4f061e13c2b902639761f3aad4efca021cf2bf6))
- security: say what AI-T35 and AI-T36 hold across instances and keyword case (#847) ([026b94eb45e3](https://github.com/nulavio/nulavio/commit/026b94eb45e3e92059c223242ce611128763c5b4))
- review: I7 says where an agent's token is kept in clear (#846) ([b6eecec0213f](https://github.com/nulavio/nulavio/commit/b6eecec0213f661a328928d003e27405e626d1ec))
- marketing: message house, trailer and shorts scripts, tools and budget (drafts) (#856) ([3b6585e5ef3a](https://github.com/nulavio/nulavio/commit/3b6585e5ef3a3dedf1df54f7acc06e0850df7db8))
- site: say the browser contacts no Nulavio server, not that there is none (#879) ([00eb96827a99](https://github.com/nulavio/nulavio/commit/00eb96827a9954883cbb4c947af2dff793e1453a))
- design: moodboard, three directions and the chosen one for nulavio.net (#865) ([e91fab3c3e10](https://github.com/nulavio/nulavio/commit/e91fab3c3e101cb1d42b2b37a972583729118040))

### Tests

- assistant: test\_16 opens its tab with no address, so navigate is asked first (#778) ([a4bddb373295](https://github.com/nulavio/nulavio/commit/a4bddb373295d5fa3b332b8864d93892434c167f))
- passwords: Back from the look-alike warning warns again on the next use of the field (#787) ([f0afb7f5f0fb](https://github.com/nulavio/nulavio/commit/f0afb7f5f0fb286fe939f040c39d0b52be2d19a8))
- ci: the Node-driven unit tests fail, not skip, under NULAVIO\_REQUIRE\_NODE=1 (#811) ([96a3463a88fd](https://github.com/nulavio/nulavio/commit/96a3463a88fd73bece5e58a282a14fbb22b05d4c))
- keep the loader path when a unit test starts Python with an environment of its own (#882) ([0eac08710eaa](https://github.com/nulavio/nulavio/commit/0eac08710eaaa2723b74156bd55b08944808fcce))

### Maintenance

- release: record v160.0.1-0.3 (#697) ([b94a4db95f95](https://github.com/nulavio/nulavio/commit/b94a4db95f95c0d2d85d66c6eaeb3d391f57fc77))

[Full changelog](https://github.com/nulavio/nulavio/compare/v160.0.1-0.3...1c64e2b455ccf41284db6cd75a3c2a4c675dd115)

### Install and verify

Install or upgrade on Fedora or Ubuntu: https://nulavio.net/en/download/

On Ubuntu, `nulavio.sources` from the download page has the SHA-256 `f77857a1515bcf9cb07a5e213f0525e36784e1d47bafb700f9d3e158fc537745`.

Nulavio Companion, the Android app for phone unlock: `nulavio-companion-0.2.1.apk`. Its signing certificate's SHA-256 is `d78d255ac7d83cc3e70d946921a5921c76dd92d9b865fcd12893b36d2ae9d3be` (`apksigner verify --print-certs nulavio-companion-0.2.1.apk` prints it).

`SHA256SUMS` lists every release asset except itself and its detached signature, `SHA256SUMS.asc`. First verify the signature with key `298A9093BAABB26F79BB29F4BF47E5FA9EDB8DB1` as shown on the download page. Every release asset also has a GitHub build-provenance attestation from the release workflow on `main`. Verify it with both options below.

```sh
gh attestation verify <file> --repo nulavio/nulavio \
  --signer-workflow nulavio/nulavio/.github/workflows/release.yml --source-ref refs/heads/main
```

[Build and test run](https://github.com/nulavio/nulavio/actions/runs/46084021139).

[Security changelog](https://github.com/nulavio/nulavio/blob/main/docs/security/changelog.md) and [published advisories](https://github.com/nulavio/nulavio/security/advisories). Commit categories are not a vulnerability assessment.


<!-- release:v160.0.1-0.3 -->
## [160.0.1-0.3](https://github.com/nulavio/nulavio/releases/tag/v160.0.1-0.3) — 2026-11-25

Nulavio 160.0.1-0.3, built from Firefox 160.0.1 (commit 20bfe39319ec).

### What's new

The side panel can open on the other side of the tabs, the engine an AI agent uses refuses more local pages, the audio noise reaches more reads, and a new window's band names its profile and kind in its first frame, with security fixes.

#### Changes that need your attention

- Pairing a phone now needs Nulavio Companion 0.2.0, which ships with this version. Version 0.1.0 does not read the new pairing code; phones already paired keep working.
- AI agents: "Allow once" covers one call, and "until the agent disconnects" covers the site and place the request showed. An engine an agent drives does not open or contact another profile.
- Confined mode (--confined): the confined browser has its own /dev, with the GPU and the cameras present at start, and no session bus; USB security keys and gamepads do not reach it. X11-only sessions are refused.

#### What is new

- Side panel opposite the tabs, in Settings, under Appearance: the assistant, the bookmarks and the history open on the side of the page opposite the sidebar, in every layout. In Immersive it leaves by its own edge and comes back from it, as the tab list does. It starts off.
- The agent’s browser checks the destination of direct connections when the agent opens a page or you type an address in its window. If it identifies a destination on your computer or local network that the agent lacks permission to access, it normally refuses the request before sending it.
- For HTTPS on the local network, that check comes after the TLS handshake. If the engine resumes a TLS session for that host and port, it may already have sent the request as early data. This possibility has not been reproduced.
- In your own profile opened for an AI agent, a site you allowed to reach the local network loses that permission during the run. It stays saved, and the windows you browse do not change.
- The per-site noise on generated audio also reaches what a node reads inside an offline rendering (analyser, script processor, worklet and compressor). Sound that plays does not change.
- The nulavio-doctor command warns when the engine is not the Nulavio build and says the Bridge will refuse it.

#### Fixes

- A new window's band says its profile and kind of window in its first frame and, in an ordinary wide window with tabs down the side, is already in the navigation row in that frame.
- With the side panel open beside the page in a window without the tab bar and sidebar, the panel has the frame margin at the window's edge and a single gap to the page.
- This release fixes nine groups of vulnerabilities (six medium, three low) in AI Bridge permissions, Shell pages, phone pairing, assistant keys, the waitlist, confined mode, the Vault, look-alike login warnings and Fedora update keys. [Published advisory GHSA-7qcr-35cg-393g](https://github.com/nulavio/nulavio/security/advisories/GHSA-7qcr-35cg-393g)
- At commit `74edfea4`, GPT and Claude AI models reviewed 12 areas, including engine changes, the browser interface, the launcher, Companion, the website, dependencies and releases. Each area went to a model other than its main author. A second model checked each finding.
- The review led to 90 public issues tracking bugs, documentation errors and hardening. The [review report](https://github.com/nulavio/nulavio/blob/main/docs/security/full-review-2026-11.md) also identifies five residual risks related to the fixes.

In Portuguese and English: https://nulavio.net/novidades/160.0.1-0.3/ and https://nulavio.net/en/whats-new/160.0.1-0.3/

### Features

- window: the side panel can open on the other side of the tabs (Aparência, patch 0013) (#562) ([4e0959e27479](https://github.com/nulavio/nulavio/commit/4e0959e27479ba43f2946d12b474e14c8a35af89))
- window: in Imersivo the side panel opposite the tabs has an edge of its own (#564) ([fd2adccead65](https://github.com/nulavio/nulavio/commit/fd2adccead65bd7d98334ea384c54a977a7903dc))
- doctor: warn when the engine is not the Nulavio build (#577) ([9d1b757750c6](https://github.com/nulavio/nulavio/commit/9d1b757750c62ead6b7b9056460af0d1d1e89a13))
- site: PrivacyTests.org's fingerprinting probes side by side, generated from published data (#590) ([4229ee3477d1](https://github.com/nulavio/nulavio/commit/4229ee3477d104e0f165bb8d2bfffdf751d4f7f2))
- fingerprinting: the audio noise reaches what a node reads inside an offline rendering (engine patch 0016) (#593) ([65c3c8c1280c](https://github.com/nulavio/nulavio/commit/65c3c8c1280c92515392510ab9c103dd6ef192f8))

### Fixes

- release: the advisory watch has one time budget, skips other monorepo products and keeps exceptions on a failed fetch (#572) ([89e0d4756f00](https://github.com/nulavio/nulavio/commit/89e0d4756f0019f6531853a0aba092fa0ea4c721))
- theme: a side panel without a launcher has the frame margin and one gap (#586) ([58679992e59d](https://github.com/nulavio/nulavio/commit/58679992e59d3e807b1d1aace142b61397d4e7f5))
- docs: LICENSES.md and the committed SBOM follow the extension lock (#582) ([8e936ebef9b5](https://github.com/nulavio/nulavio/commit/8e936ebef9b5fe0664624ac3cffe912701076c46))
- build: rebuild the build image when it is old and report its rustc (#583) ([1f0e21d36182](https://github.com/nulavio/nulavio/commit/1f0e21d3618239f5c91122ee06883601262a6424))
- ci: the KeePassXC step presses Connect again when no dialog opens (#581) ([e6dfac42f2cc](https://github.com/nulavio/nulavio/commit/e6dfac42f2cc600193a4de8f37476d7fbacae485))
- research: pin PrivacyTests.org at ec9ad19f, Time zone is now Time zone region (#598) ([a236989520de](https://github.com/nulavio/nulavio/commit/a236989520de02b69e7e336d25d11a5d374cc899))
- shell: a new window's band says its profile and kind in its first frame (#604) ([7c97495ff824](https://github.com/nulavio/nulavio/commit/7c97495ff824a101fbfeb482690c26bb430b6c1c))
- shell: a new window's band joins the navigation row in its first frame (#606) ([a2af4c8a8ae5](https://github.com/nulavio/nulavio/commit/a2af4c8a8ae55fd9a8a4bf82374eb8999571140d))
- shell: a window that starts on a trust page does not build the band neutral (#608) ([74edfea48107](https://github.com/nulavio/nulavio/commit/74edfea4810751d4f54aeedd80e634aefb7a9552))
- security: harden agent permissions, Shell page inputs, pairing, the assistant key and the Vault entry points (#694) ([d3e16d45fe22](https://github.com/nulavio/nulavio/commit/d3e16d45fe22612ccfd16a5ebae719c724c3b287))

### Security-related changes

- ai: the Shell checks what the agent opens on the address the engine connects to (#560) ([69964b0b2cb0](https://github.com/nulavio/nulavio/commit/69964b0b2cb02900edbfd59763a8ee11d82fe653))
- engine: an agent's engine ignores a site's saved local-network permission (patch 0014) (#584) ([a2a74733255d](https://github.com/nulavio/nulavio/commit/a2a74733255d55e11e87990423d0c68be7f04bff))
- engine: an agent's engine refuses a local page its driver opens before sending it (patch 0015) (#589) ([e72fdacb519f](https://github.com/nulavio/nulavio/commit/e72fdacb519f5f1fdc799df8935a5524d12276e0))

### Documentation

- security: 160.0.1-0.2 published, and a new Unreleased section (#569) ([ce8f2d3a9835](https://github.com/nulavio/nulavio/commit/ce8f2d3a98351a33889e8e1180da09807ba35ac4))
- security: link GHSA-95h5-h3m4-3jhv in the 160.0.1-0.2 changelog (#573) ([7050c25d866d](https://github.com/nulavio/nulavio/commit/7050c25d866d2cc1c11c8c48d74f9ec6ad177fb3))
- adr: ADR 0003's start-up profile row says what #289 changed (#594) ([abed10794184](https://github.com/nulavio/nulavio/commit/abed10794184b0ab4662fcf26175656f73346eb1))
- research: the 50-site run repeated on engine 160 (#592) ([770b51f55057](https://github.com/nulavio/nulavio/commit/770b51f55057e3a2d67556e19c74062f6ee1270a))
- brand: the brand review's audit, references and proposals (#588) ([5fe97f08ddd5](https://github.com/nulavio/nulavio/commit/5fe97f08ddd5ddc35f4e69d5644cec2d4898233f))
- security: R29 records what is left of #243 as accepted residual risk (#614) ([a28b4d060e3b](https://github.com/nulavio/nulavio/commit/a28b4d060e3b0a28c05d4be626020b7ce24a2ac1))
- performance: the measured gap to Firefox, and PGO after 1.0 (#613) ([4d99073e6f5e](https://github.com/nulavio/nulavio/commit/4d99073e6f5e5e1460757dfffe4e666f18bb9260))
- release: the public notes for 160.0.1-0.3 (#693) ([7413aba7be29](https://github.com/nulavio/nulavio/commit/7413aba7be296ee955ebd7a7824c14acd0d82373))

### Tests

- integration: steady the tab\_groups 05 and ai\_bridge 26 flakes (#578) ([4468c95e8327](https://github.com/nulavio/nulavio/commit/4468c95e832782b0b31f8cb83b3d4fdf7ef08528))
- asan: wait for the state each test reads under the sanitiser (#576) ([87b6644bb77c](https://github.com/nulavio/nulavio/commit/87b6644bb77c079839db04ddcb211e47d15edb88))
- release: package checks assert the installed tools use the Nulavio engine beside a distribution Firefox (#585) ([f6bbc321d118](https://github.com/nulavio/nulavio/commit/f6bbc321d118a1bd331b6daa8a248bb5291f7bcd))
- asan: the sanitised build keeps the content sandbox (#596) ([3a426fac5b61](https://github.com/nulavio/nulavio/commit/3a426fac5b6148f6323b035870798c7df0cebc3d))
- asan: five more tests wait for the state they read (#600) ([0c5968b6a147](https://github.com/nulavio/nulavio/commit/0c5968b6a1477d16209475d5187f6b87958541de))
- downloads: the screenshot after a theme switch waits for a paint and retries (#603) ([71d127d924c0](https://github.com/nulavio/nulavio/commit/71d127d924c07f11a65b39f320dc82215e893011))
- integration: the private-window tests wait for the new window before they navigate (#696) ([20bfe39319ec](https://github.com/nulavio/nulavio/commit/20bfe39319ec59097a78423f5179bf347450a7a5))

### Maintenance

- release: record v160.0.1-0.2 (#568) ([90473545be84](https://github.com/nulavio/nulavio/commit/90473545be847e7b845910390631c8d4ad96240c))

### Build and CI

- asan: a sandbox input to try the content sandbox in the AddressSanitizer build (#580) ([39e1070eaf9e](https://github.com/nulavio/nulavio/commit/39e1070eaf9e1a1cd94f0831badc0221795b752a))

[Full changelog](https://github.com/nulavio/nulavio/compare/v160.0.1-0.2...20bfe39319ec59097a78423f5179bf347450a7a5)

### Install and verify

Install or upgrade on Fedora or Ubuntu: https://nulavio.net/en/download/

On Ubuntu, `nulavio.sources` from the download page has the SHA-256 `f77857a1515bcf9cb07a5e213f0525e36784e1d47bafb700f9d3e158fc537745`.

Nulavio Companion, the Android app for phone unlock: `nulavio-companion-0.2.0.apk`. Its signing certificate's SHA-256 is `d78d255ac7d83cc3e70d946921a5921c76dd92d9b865fcd12893b36d2ae9d3be` (`apksigner verify --print-certs nulavio-companion-0.2.0.apk` prints it).

`SHA256SUMS` lists every release asset except itself and its detached signature, `SHA256SUMS.asc`. First verify the signature with key `298A9093BAABB26F79BB29F4BF47E5FA9EDB8DB1` as shown on the download page. Every release asset also has a GitHub build-provenance attestation from the release workflow on `main`. Verify it with both options below.

```sh
gh attestation verify <file> --repo nulavio/nulavio \
  --signer-workflow nulavio/nulavio/.github/workflows/release.yml --source-ref refs/heads/main
```

[Build and test run](https://github.com/nulavio/nulavio/actions/runs/45608565176).

[Security changelog](https://github.com/nulavio/nulavio/blob/main/docs/security/changelog.md) and [published advisories](https://github.com/nulavio/nulavio/security/advisories). Commit categories are not a vulnerability assessment.


<!-- release:v160.0.1-0.2 -->
## [160.0.1-0.2](https://github.com/nulavio/nulavio/releases/tag/v160.0.1-0.2) — 2026-11-19

Nulavio 160.0.1-0.2, built from Firefox 160.0.1 (commit be6d3ea3671b).

### What's new

Automatic updates of Nulavio, turned on by you: twice a day the system installs the new version of the package, without waiting for the browser.

#### Changes that need your attention

- Send Link to Device, in a link's menu, is gone: Plasma Browser Integration has its own KDE Connect sharing. The KDE Connect row in Integrations still shows the devices in reach.
- If you wrote your own list of protections in about:config (privacy.fingerprintingProtection.overrides), add +ScreenSizeConstant: without that entry, sites no longer read the 1920 by 1080 screen, and read the size of yours. If you never changed it, there is nothing to do.

#### What is new

- Automatic updates, in Settings and on the first run: when on, the system installs Nulavio's new version at midnight and noon (on Fedora only from Nulavio's repository; on Ubuntu the highest among the system's sources). Turning them on or off asks for the administrator's password.
- More Nulavio actions in the address bar: Ctrl+Alt+P lists them, and they now include Immersive, a temporary window, switching profile and copying a link to the selected text.
- The security panels open at once, with no animation: the site's panel (identity and protections), the site's permissions and permission prompts. The sidebar's panels move at the same pace as the sidebar.

In Portuguese and English: https://nulavio.net/novidades/160.0.1-0.2/ and https://nulavio.net/en/whats-new/160.0.1-0.2/

### Features

- packaging: automatic updates shipped off, turned on through polkit (#523) ([e1a376fa1ee6](https://github.com/nulavio/nulavio/commit/e1a376fa1ee61a2971786e99ccfbde4862c33142))
- shell: automatic updates in the first run and in Settings, About (#538) ([5de838b7084c](https://github.com/nulavio/nulavio/commit/5de838b7084c012b0c17e96a81437415234bfa51))
- connect: sending a link to a KDE Connect device is left to Plasma Browser Integration (#532) ([d511856f7416](https://github.com/nulavio/nulavio/commit/d511856f74167d2c8685809e382e48946eef83b8))
- shell: Imersivo's tab list on the right leaves and comes back by the right edge (#539) ([801d3a9c36c2](https://github.com/nulavio/nulavio/commit/801d3a9c36c2dbc84ff494f0a4f6e4fdb48c6300))
- shell: Nulavio's actions in the address bar, and Ctrl+Alt+P to list them (#533) ([4549d3b77bf5](https://github.com/nulavio/nulavio/commit/4549d3b77bf58dd2c77ee13043a6a1ac4eec06fb))
- perf: perf.yml fails a release's run past the runner's noise (#525) ([794c6f2c4fc5](https://github.com/nulavio/nulavio/commit/794c6f2c4fc510042ffb28e4eb260d7a2899a42b))
- window: the motion map, with security panels that open at once and sidebar panels on the motion tokens (#554) ([5c626c72f697](https://github.com/nulavio/nulavio/commit/5c626c72f6977c36166216fc3c89113f59ba3bb7))

### Fixes

- shell: the page menu's submenu is named "Nulavio", not "Nulavio Shell" (#530) ([a5a2704e36c4](https://github.com/nulavio/nulavio/commit/a5a2704e36c458415a225945bd25c40fd4eea8c9))
- ai: the AI Workspace refuses public pages' requests to local addresses after its own DNS lookup (#542) ([cfd0b07b4608](https://github.com/nulavio/nulavio/commit/cfd0b07b46085b6b62bdea6786d47fe05042890b))
- vault: the methods page says what a missing method or profile is (#548) ([2313f64d30d4](https://github.com/nulavio/nulavio/commit/2313f64d30d4c64539f6d121d844339692fd4489))
- ci: the Companion's Gradle steps read Maven Central through a mirror first (#552) ([733fae997fc3](https://github.com/nulavio/nulavio/commit/733fae997fc31247677ef83adf487de7f3537cdc))
- vault: the phone, unlock and create pages say what a missing profile or method is (#557) ([fca86d0fe2a5](https://github.com/nulavio/nulavio/commit/fca86d0fe2a546757e38c15fb9659c10b7f58330))
- shell: a temporary window that fails to launch and a link that fails to copy say so (#559) ([0c3bd7e9f622](https://github.com/nulavio/nulavio/commit/0c3bd7e9f62247d33c1c2c25cf3e07753af535d0))
- ai: harden the AI Bridge's engine lookup (#563) ([8d265dc8320d](https://github.com/nulavio/nulavio/commit/8d265dc8320d50cba301c74a6a341248af712bb6))

### Security-related changes

- release: the daily watch reads each pinned extension's security advisories (#556) ([44c30cc41674](https://github.com/nulavio/nulavio/commit/44c30cc416746312aaf7423680a9a2687079cba3))

### Documentation

- security: 160.0.1-0.1 published within the 24-hour target (#541) ([64658caafee4](https://github.com/nulavio/nulavio/commit/64658caafee41a062ec7e060c6520c67e3473505))
- research: the side panel opposite the tabs, the #249 spike's result (#528) ([0fd1d3941aae](https://github.com/nulavio/nulavio/commit/0fd1d3941aae04cb8431bb36d42de23a2b27fc4a))
- security: R83 accepted by the maintainer (#551) ([214a3635c636](https://github.com/nulavio/nulavio/commit/214a3635c6365cf31572932103fbf76cfc4b7eee))

### Tests

- search: a sign-in survives the lock and unlock of a protected profile (#529) ([e63efa18a301](https://github.com/nulavio/nulavio/commit/e63efa18a301507b8a57c3d592208642fad1daea))
- immersive: the pointer journeys end their tab drag, and the toolbar takes the pointer again (#531) ([25a3d89cbfd1](https://github.com/nulavio/nulavio/commit/25a3d89cbfd11f2a7a4c0c8ae1d49e4968badd48))
- ai: the dark captures end the buttons' colour transition before they are taken (#537) ([da0b3c6206dc](https://github.com/nulavio/nulavio/commit/da0b3c6206dcdff25534dedda3d839c3fdba650c))
- services: menus read once the last drawing is in, and a failure says what the engine holds (#545) ([2b170596f40d](https://github.com/nulavio/nulavio/commit/2b170596f40d276f5bde77cdb69b2ab81c449a85))
- perf: the page-loading line measured in the UX7 frame budget (#534) ([434411a4760d](https://github.com/nulavio/nulavio/commit/434411a4760d18a41bd6f7d0f755f1e3b2ed5ebb))
- passwords: the popup check waits for the page and retries a discarded tab once (#522) ([a67e4ced8f65](https://github.com/nulavio/nulavio/commit/a67e4ced8f6563be99a4fba1b1f2bf02d579866e))
- downloads: keep the state that has the button's accessible name (#567) ([be6d3ea3671b](https://github.com/nulavio/nulavio/commit/be6d3ea3671bfd19eb65597b591529da6c3cb9ac))

### Maintenance

- release: record v160.0.1-0.1 (#540) ([94450e598f5e](https://github.com/nulavio/nulavio/commit/94450e598f5e06f9d264d8c52a6426822ba28137))
- fingerprinting: the engine alone gives pages the constant screen size (#549) ([32fc58b37634](https://github.com/nulavio/nulavio/commit/32fc58b376345d8320b08694009582013c076791))

[Full changelog](https://github.com/nulavio/nulavio/compare/v160.0.1-0.1...be6d3ea3671bfd19eb65597b591529da6c3cb9ac)

### Install and verify

Install or upgrade on Fedora or Ubuntu: https://nulavio.net/en/download/

On Ubuntu, `nulavio.sources` from the download page has the SHA-256 `f77857a1515bcf9cb07a5e213f0525e36784e1d47bafb700f9d3e158fc537745`.

Nulavio Companion, the Android app for phone unlock: `nulavio-companion-0.1.0.apk`. Its signing certificate's SHA-256 is `d78d255ac7d83cc3e70d946921a5921c76dd92d9b865fcd12893b36d2ae9d3be` (`apksigner verify --print-certs nulavio-companion-0.1.0.apk` prints it).

`SHA256SUMS` lists every release asset except itself and its detached signature, `SHA256SUMS.asc`. First verify the signature with key `298A9093BAABB26F79BB29F4BF47E5FA9EDB8DB1` as shown on the download page. Every release asset also has a GitHub build-provenance attestation from the release workflow on `main`. Verify it with both options below.

```sh
gh attestation verify <file> --repo nulavio/nulavio \
  --signer-workflow nulavio/nulavio/.github/workflows/release.yml --source-ref refs/heads/main
```

[Build and test run](https://github.com/nulavio/nulavio/actions/runs/44442004774).

[Security changelog](https://github.com/nulavio/nulavio/blob/main/docs/security/changelog.md) and [published advisories](https://github.com/nulavio/nulavio/security/advisories). Commit categories are not a vulnerability assessment.


<!-- release:v160.0.1-0.1 -->
## [160.0.1-0.1](https://github.com/nulavio/nulavio/releases/tag/v160.0.1-0.1) — 2026-11-18

Nulavio 160.0.1-0.1, built from Firefox 160.0.1 (commit 419967a45604).

### What's new

A security update of the alpha, with the engine on Firefox 160.0.1 and Mozilla's security fixes. Also, sites get even less to recognise your computer by, a site can be stopped from blocking copy and paste, and the window gains a loading line.

#### Changes that need your attention

- Sites are no longer told that your system asks for less motion or more contrast, because that helps recognise you from one site to the next. Sites then show their animations, and pages scroll smoothly.
- If you rely on those settings, turn on Let sites see my motion and contrast preferences in Settings, Privacy and security. When your system has one of them on, a bar offers it once.
- Copying a link to the selected text is now Ctrl+Alt+C instead of Ctrl+Shift+L, which is a key of Bitwarden, 1Password and Proton Pass.
- Nulavio's KRunner plugin is gone: KDE's KRunner already opens an address or a search in the default browser. If you used Add to KRunner, delete krunner/dbusplugins/net.nulavio.krunner.desktop and dbus-1/services/net.nulavio.krunner.service under ~/.local/share (or XDG\_DATA\_HOME, if set).

#### What to do

- If you used the preview, which ran Nulavio's profile on the distribution's Firefox: it is no longer offered. Install the package. The preview's profiles stay in ~/.local/share/nulavio/profiles, and the project's README says how to bring their bookmarks and passwords along.
- If you installed the Flatpak bundle of an earlier version: it never updates, and releases no longer carry it. On Fedora or Ubuntu, install the RPM or APT package, export bookmarks and passwords in the Flatpak and import them, then remove it. Elsewhere, remove it and wait for Flathub.
- If you gave an AI agent raw automation: it was removed from Nulavio. The agent keeps working through Nulavio's tools, with your permissions and the activity log; an automation library of its own needs a Firefox profile outside Nulavio. Reconnect the agent after updating.
- If you ran nulavio desktop install for the preview: the command is gone. Delete ~/.local/share/applications/nulavio-preview.desktop and the nulavio-preview icons under ~/.local/share/icons/hicolor (or XDG\_DATA\_HOME, if set); the package installs its own menu entry.

#### What is new

- The sound a page renders to recognise your computer is now different on every site, and the 1920 by 1080 screen holds for every part of a page: frames, pop-ups and images too. What you hear does not change.
- Allow copy and paste on this site, in the shield's panel: for a site that blocks copying, pasting or the page menu. Off by default, kept per site, and listed in Settings with the other site exceptions.
- Hide the page title in the window title, in Settings, Appearance: the title bar, the taskbar and screen-sharing pickers show Nulavio, not the page's title.
- Immersive is in the View menu, next to Full Screen, and the first run offers it when the tabs are in the side list.
- A thin line along the top of the page while it loads, off by default: turn it on in Settings, Appearance, Show a loading line at the top of the page.
- Diagnostics from a terminal on a package install: nulavio-doctor checks the package's engine, the codecs, the system keyring and the password managers' connection. The nulavio command still opens the browser.

#### Fixes

- The engine moves to Firefox 160.0.1, with the security fixes of Mozilla's advisory mfsa2026-130, of high severity.
- On a system without the codec library, sound in MP4, as most video sites send it, did not play. The packages now recommend the library, and the nulavio-doctor command says when it is missing and what to install.
- The first run's choice of tab arrangement fits the screen at 150 % on a small display, where the options' names were set one letter per line.

In Portuguese and English: https://nulavio.net/novidades/160.0.1-0.1/ and https://nulavio.net/en/whats-new/160.0.1-0.1/

### Features

- privacy: a per-site switch lets a site's pages no longer block copy, paste and the page menu (#386) ([3b2f36a8e271](https://github.com/nulavio/nulavio/commit/3b2f36a8e2712f6ed11f620d35b68ca3a8d5ae20))
- shell: edit the text of a page in place, from the page menu or Ctrl+Alt+E (#385) ([0355da12b276](https://github.com/nulavio/nulavio/commit/0355da12b276d208d7d93a3e86f6b0a579cf0523))
- settings: a switch keeps the page's title out of the window's title (D-UX17) (#390) ([fe334c49c81b](https://github.com/nulavio/nulavio/commit/fe334c49c81bed9a01c10969e7e5dc88d0d2ee41))
- newtab: the first run's layout step offers Imersivo with the side tab list (#391) ([8c13ef83ede4](https://github.com/nulavio/nulavio/commit/8c13ef83ede4e417fda9c56d2f519dc8d628dfcb))
- layout: Imersivo in the View menu, next to Full Screen (#393) ([f8870a30de70](https://github.com/nulavio/nulavio/commit/f8870a30de70929457f949da523a84d878ffb9ae))
- window: keep a window above the others on KDE Plasma, from the View menu or Ctrl+Alt+K (#392) ([827413fd02b0](https://github.com/nulavio/nulavio/commit/827413fd02b064147970a6ffb333b3cf43b910b1))
- window: a calm page-loading line along the top of the page (#394) ([814396269086](https://github.com/nulavio/nulavio/commit/8143962690867baf1a904b1ce2b71d004fdc4b7c))
- fingerprinting: sites are not told the system's motion and contrast preferences, unless the person says so (#380) ([42750b1647d8](https://github.com/nulavio/nulavio/commit/42750b1647d866bde3536cdb0ccb7b96886a8eb6))
- fingerprinting: rendered audio differs per site, and the engine gives every document one screen size (#402) ([7f9e6f5210b5](https://github.com/nulavio/nulavio/commit/7f9e6f5210b572b800fb53cbcfeb0298be6931ed))
- ci: a nightly rehearsal of main runs the tests that pull requests skip, and an issue says when it fails (#431) ([3d399f0a67ca](https://github.com/nulavio/nulavio/commit/3d399f0a67cab7b6ff609b2f0c6a23230d31cb68))
- release: the engine's Rust networking check is read from a build made for it, and gates the pin and publishing (#438) ([68ec0575faad](https://github.com/nulavio/nulavio/commit/68ec0575faad9116a3aa0ce2f9abef314a3473e1))
- release: a workflow makes the Rust networking reading and attests it, and signing requires that attestation (#457) ([ddd0c8bae220](https://github.com/nulavio/nulavio/commit/ddd0c8bae220a6a6108b9b82270f4bbe23ead647))
- build: C++ and Rust link-time optimisation across each other (cross-language ThinLTO) (#371) ([d4d7aef595f8](https://github.com/nulavio/nulavio/commit/d4d7aef595f861f5fd1dd8f3ff80e1ec5be40f84))
- release: the attested networking reading names the Rust compiler, and a release built with another is refused (#481) ([aaeb03fe63c8](https://github.com/nulavio/nulavio/commit/aaeb03fe63c8dab5b33c86799d65422ac1dcb323))
- search: choose a profile's search provider in one step, signed in where it has accounts (#442) ([6178b3a86c5d](https://github.com/nulavio/nulavio/commit/6178b3a86c5db0bb191e905e0d1b0f5aa942175c))
- search: an account-based provider is said before it is chosen, and no search address carries a session (#484) ([114090a8fe12](https://github.com/nulavio/nulavio/commit/114090a8fe12004fd1ea21d7485a17947452276c))
- passwords: 1Password as a credential provider (#478) ([26a8177dee3f](https://github.com/nulavio/nulavio/commit/26a8177dee3f5f8826c242a685a3587666938a6f))
- services: translation with a web service the person adds, used only on a click (#443) ([99156580bb08](https://github.com/nulavio/nulavio/commit/99156580bb088977125ec66f90714464e198375b))
- launcher: the Track A preview is no longer a way to use Nulavio (#500) ([eeb66ce8b353](https://github.com/nulavio/nulavio/commit/eeb66ce8b3535e53c28c2af633998eb021647341))
- release: releases stop offering the Flatpak bundle, which never updates, until Flathub (#501) ([82bc55dde68c](https://github.com/nulavio/nulavio/commit/82bc55dde68c1d9fa5acff3340e0825c4f5cc3b1))
- window: the page-loading line is off in a new profile, with a switch in Settings (#505) ([e3f665dd9b74](https://github.com/nulavio/nulavio/commit/e3f665dd9b74c0283b5383cd13779792c23d0e59))
- shell: Copy Link to Highlight moves to Ctrl+Alt+C, off the password managers' Ctrl+Shift+L (#506) ([dabad4517be6](https://github.com/nulavio/nulavio/commit/dabad4517be6d7698bbfb508e6e296736431361f))
- ai: raw automation is removed from the AI Bridge: agents act only through the policy (#504) ([e94674979f5a](https://github.com/nulavio/nulavio/commit/e94674979f5a173a14a1431ce9f69009712b8b2f))
- packaging: nulavio-doctor runs the diagnostics from a package install (#507) ([763cc23329ed](https://github.com/nulavio/nulavio/commit/763cc23329ed5839033333b50609e0cdada427c5))
- launcher: nulavio desktop install is removed with the preview (#511) ([08f6cee33bc6](https://github.com/nulavio/nulavio/commit/08f6cee33bc690c9d303f2aee461cf42ea83ae9f))
- shell: editing a page's text leaves the browser for an extension the documentation names (#512) ([0ed225117eb1](https://github.com/nulavio/nulavio/commit/0ed225117eb15d00c8906e68045e8d1ae1901cb4))
- shell: keeping a window above others is left to KDE's own window menu (#513) ([a4b26522fde0](https://github.com/nulavio/nulavio/commit/a4b26522fde0148b16f8a78c0526c00203418184))
- connect: the KRunner plugin is removed (#514) ([270b142a43a9](https://github.com/nulavio/nulavio/commit/270b142a43a95e4fb42b0f6ad0706619a79ca835))

### Fixes

- packaging: the packages ask for the system's codec library, and doctor names it when it is missing (#401) ([e6ccc59caf84](https://github.com/nulavio/nulavio/commit/e6ccc59caf84829c42a62d8a8d112fe01682a387))
- launcher: a seeded preference nobody changed follows the baseline (#400) ([f887797e523c](https://github.com/nulavio/nulavio/commit/f887797e523ccfc89898613be215a51cba670539))
- newtab: the first run's layout card after Imersivo: its tests, its error state and 150 % on a small screen (#404) ([d1aa8cac84ca](https://github.com/nulavio/nulavio/commit/d1aa8cac84ca47fe4c30f46d451c78c079b804d9))
- fingerprinting: a site with its own set follows a change of the general set at once (#410) ([aede8f29a37d](https://github.com/nulavio/nulavio/commit/aede8f29a37d4ab30f5fca97dd5263340d1bfc99))
- release: an older run's publish job cannot roll the repositories back (#418) ([2c1b9b38880e](https://github.com/nulavio/nulavio/commit/2c1b9b38880e33488ff504073ab4d8be2a57486e))
- vault: a refused unlock writes nothing into the volume (#432) ([55f4c5e84be3](https://github.com/nulavio/nulavio/commit/55f4c5e84be36e1f908ef9a43d984e1afcdcd486))
- vault: the key file of a profile being protected is saved once a stop can be undone (#433) ([ec3f93cf421f](https://github.com/nulavio/nulavio/commit/ec3f93cf421f833b8fe012f4db2f5d3102713014))
- vault: the lock between two protections of a profile counts only on the file its name points to (#480) ([8cf180d2d9e8](https://github.com/nulavio/nulavio/commit/8cf180d2d9e8af5f5cc960a0958ec26e2510671b))
- settings: the add-provider button keeps the provider's name for assistive tech only (#487) ([05ccf5319a8b](https://github.com/nulavio/nulavio/commit/05ccf5319a8ba7b46acb43a994a9e091e909f3dc))
- filter: pin uBlock Origin 1.76.4, past the element-picker XSS (GHSA-cmqw-9r2w-6wv2) (#416) ([40706ba272f3](https://github.com/nulavio/nulavio/commit/40706ba272f36ccec68621055a83068142efe131))
- profiles: a refused search choice in a new profile has its own message (#517) ([5b71ab627605](https://github.com/nulavio/nulavio/commit/5b71ab62760546a167cb18df2e870cc8aa00d247))
- ci: the Companion's Gradle steps run again when Maven Central rate-limits the runner (#518) ([bdf68ec9c313](https://github.com/nulavio/nulavio/commit/bdf68ec9c313b90e28bff94c10f18ea3642fd10e))
- ai: an address agents never act on is refused before the tool's own question (#520) ([b4885d7b9a45](https://github.com/nulavio/nulavio/commit/b4885d7b9a450ce38d413af271434adf9861aef3))
- ci: the Gradle retry waits 2 and then 5 minutes (#536) ([425d80cf7dfa](https://github.com/nulavio/nulavio/commit/425d80cf7dfa48af9de0de3f9f0fd758312718e8))

### Documentation

- release: what is new in 160.0-0.7, as main stands (#422) ([a1e534f14a18](https://github.com/nulavio/nulavio/commit/a1e534f14a1819334b88c2b0078c9b68d67a2059))
- review: every reviewer reads the security invariants from REVIEW.md (#424) ([55c0ccbc7ddd](https://github.com/nulavio/nulavio/commit/55c0ccbc7ddd9252165e23d806970ec0e483d664))
- security: the changelog entries for 160.0-0.5 and 160.0-0.6 (#426) ([9f471442f25c](https://github.com/nulavio/nulavio/commit/9f471442f25cbd4af463577e89cf45e0c65e06dc))
- vault: a lost record is restored from a backup, and the page says how to make one (#429) ([52d910b0f1f0](https://github.com/nulavio/nulavio/commit/52d910b0f1f0475b72c14703469fcb79070d0193))
- release: the independent review's summary is in the release criteria (#441) ([549e30c1fbbb](https://github.com/nulavio/nulavio/commit/549e30c1fbbb54582a87b8e0a78efab52aecd06e))
- product: review every feature before the 1.0 freeze, with a recommendation each (#456) ([4bbf2133a5b1](https://github.com/nulavio/nulavio/commit/4bbf2133a5b12254d171f34a8f88e2bc2d48dfe1))
- product: the feature review says its milestones and closures are applied (#471) ([a5b3081206e2](https://github.com/nulavio/nulavio/commit/a5b3081206e21274e9f9e829dcdcac0f00cdddac))
- research: the first video call record, Jitsi Meet as a guest with no account (#477) ([901a1f39eed0](https://github.com/nulavio/nulavio/commit/901a1f39eed00aa4b656712152bb969c3a6d5625))
- performance: the first build with cross-language LTO, measured (#479) ([29f2dee61efb](https://github.com/nulavio/nulavio/commit/29f2dee61efbde91846b1656c7df7242f1427ebb))
- what the LTO build is against Mozilla's, where the reading's compiler comes from, and why Jitsi offered no end-to-end encryption (#485) ([819d5259ff9f](https://github.com/nulavio/nulavio/commit/819d5259ff9f03be42269d4c9f3370f067f6140f))
- process: the Actions event policy that keeps the AI review running (#499) ([a032ac09fd28](https://github.com/nulavio/nulavio/commit/a032ac09fd28d9273c5462faf2e45e80d678260d))
- confined mode is out of 1.0's promise until a package can start it (#515) ([1fd3941d150a](https://github.com/nulavio/nulavio/commit/1fd3941d150a9cfd2a47b4d3e2809376820983eb))
- perf: a new profile's first minute is uBlock Origin compiling its lists (#510) ([a6c1e587a2aa](https://github.com/nulavio/nulavio/commit/a6c1e587a2aac86056742d46dcd9b804bd1271dc))

### Tests

- tabs: the engine's tab groups checked in the Nulavio build, per arrangement (#395) ([59ef65f32890](https://github.com/nulavio/nulavio/commit/59ef65f32890a2e56c70f3ee51eb8f2949a67fb1))
- split-view: the engine's split view checked with the band, Imersivo and both arrangements (#396) ([e7b7e2388936](https://github.com/nulavio/nulavio/commit/e7b7e2388936e78a289678b8617cfb325e84d52e))
- fingerprinting: a weekly check that PrivacyTests' probes are the ones copied here (#399) ([b82245423752](https://github.com/nulavio/nulavio/commit/b8224542375202e826829b877fbb4fc03b231b02))
- Settings' navigation never shows a pane with nothing to use (#407) ([dde32d4a20e6](https://github.com/nulavio/nulavio/commit/dde32d4a20e6fc1b09f6a51837a6d166a0c4b319))
- routing inside a split view, its menu in both languages, and where to read about it (#408) ([57dabe72090b](https://github.com/nulavio/nulavio/commit/57dabe72090bd8569fffdc845acb5193d8396878))
- two tests that failed once in a whole-suite run wait or allow for rounding (#409) ([84be37ed63f0](https://github.com/nulavio/nulavio/commit/84be37ed63f034e9986ccbb0b6e7157d18daf199))
- tab groups come back from the closed groups and after a restart, and keep through Imersivo (#414) ([9f1bd1dc602d](https://github.com/nulavio/nulavio/commit/9f1bd1dc602d94118fcaab7dccd05e625fd07cd9))
- a wait for a page to be ready survives the moment the document has no root (#435) ([ce649092bac0](https://github.com/nulavio/nulavio/commit/ce649092bac07f7a1c6c2f88dd31fff877058ae4))
- split view and load line wait for what they read, and one slow test leaves nothing to the next (#439) ([0afb537cece4](https://github.com/nulavio/nulavio/commit/0afb537cece4b5e80a04f18cfe89c2b41ec00bc3))
- allow-copy: after the switch, wait for the reloaded page and not for the one that is leaving (#445) ([517afb6f88de](https://github.com/nulavio/nulavio/commit/517afb6f88def17fcf7834b8564673145ff66787))
- content-filter: wait for uBlock Origin to say it loaded its lists again (#474) ([51d5d2ad29be](https://github.com/nulavio/nulavio/commit/51d5d2ad29be242849829fb53083a72138150b0e))
- drm: the Widevine stream must play past its clear start, and stop there without a licence (#475) ([f5c3ca0f6d0b](https://github.com/nulavio/nulavio/commit/f5c3ca0f6d0b9d797dfef4461fd409f9b96f538d))
- drm: each step of the ClearKey playback has a name and a limit (#476) ([43a41674cd05](https://github.com/nulavio/nulavio/commit/43a41674cd05e88b34f048fa92f90b2f8d35277d))
- engine: the sandbox check says why it cannot run in an AddressSanitizer build, and only there (#489) ([db53a39659f2](https://github.com/nulavio/nulavio/commit/db53a39659f2840b587bcf9b9ffe2dd6fdb7ba27))
- temporary: close the temporary instance once its window is up (#496) ([5cae029ef7d6](https://github.com/nulavio/nulavio/commit/5cae029ef7d6d9ecb58543fd86647cc14bbda3e8))

### Maintenance

- release: record v160.0-0.6 (#425) ([3f63d3440a71](https://github.com/nulavio/nulavio/commit/3f63d3440a71ede7c43a561f3c0ed5bdfae22daa))
- brand: remove the raw-automation tokens left after #463 (#521) ([419967a45604](https://github.com/nulavio/nulavio/commit/419967a4560488c3cd44c17d2e604cd6d494fcf8))

### Build and CI

- engine: Firefox 160.0.1, urgent security update (mfsa2026-130) (#524) ([c0d31d6447e6](https://github.com/nulavio/nulavio/commit/c0d31d6447e6a161533d27d1f840a745d00ce721))

[Full changelog](https://github.com/nulavio/nulavio/compare/v160.0-0.6...419967a4560488c3cd44c17d2e604cd6d494fcf8)

### Install and verify

Install or upgrade on Fedora or Ubuntu: https://nulavio.net/en/download/

On Ubuntu, `nulavio.sources` from the download page has the SHA-256 `f77857a1515bcf9cb07a5e213f0525e36784e1d47bafb700f9d3e158fc537745`.

Nulavio Companion, the Android app for phone unlock: `nulavio-companion-0.1.0.apk`. Its signing certificate's SHA-256 is `d78d255ac7d83cc3e70d946921a5921c76dd92d9b865fcd12893b36d2ae9d3be` (`apksigner verify --print-certs nulavio-companion-0.1.0.apk` prints it).

`SHA256SUMS` lists every release asset except itself and its detached signature, `SHA256SUMS.asc`. First verify the signature with key `298A9093BAABB26F79BB29F4BF47E5FA9EDB8DB1` as shown on the download page. Every release asset also has a GitHub build-provenance attestation from the release workflow on `main`. Verify it with both options below.

```sh
gh attestation verify <file> --repo nulavio/nulavio \
  --signer-workflow nulavio/nulavio/.github/workflows/release.yml --source-ref refs/heads/main
```

[Build and test run](https://github.com/nulavio/nulavio/actions/runs/44252459660).

[Security changelog](https://github.com/nulavio/nulavio/blob/main/docs/security/changelog.md) and [published advisories](https://github.com/nulavio/nulavio/security/advisories). Commit categories are not a vulnerability assessment.


<!-- release:v160.0-0.6 -->
## [160.0-0.6](https://github.com/nulavio/nulavio/releases/tag/v160.0-0.6) — 2026-11-16

Nulavio 160.0-0.6, built from Firefox 160.0 (commit 7b94d699d48b).

### What's new

An update of the alpha with the same engine (Firefox 160.0): the whole browser can sit behind a password, sites get less to recognise your computer by, the Immersive mode works better in real use, and protected profiles and each version's checks are stricter.

#### Changes that need your attention

- Sites now see universal time (UTC) in place of your time zone, which helps recognise you from one site to the next. Hours a page works out by itself, as in calendars, chats and statements, show in UTC.
- For a site that needs the right hour, open the shield in the address bar and turn on Use my time zone on this site. The choice is kept in Settings, with the other site exceptions.

#### What is new

- Every profile can be protected by a password: the last unprotected profile can be removed, and the profile chooser is then the only way in.
- Sites read the same screen, 1920 by 1080, and 4 processors on every computer. The window's size does not change, and a site exempted with the shield reads the real values.
- After an update, a bar offers what is new in the version, and the Help menu has an entry for it.
- Ctrl+Shift+L copies a link to the selected text.
- Meeting links, per profile: with Join in the browser, Zoom and Microsoft Teams links stay on the service's page and no app is opened. It is in Settings, Integrations.
- When you sign in to Google in a profile of a group, a bar offers, once, to always open Google's sites in that profile.
- The Immersive mode has a pin that keeps the toolbar and the tabs in view, shows the tab list for a moment when a tab opens in the background, and gives a very long site name a line of its own.
- Clean links drop eleven more tracking parameters, from Google's ads, Instagram, Reddit, Facebook, X and others.

#### Fixes

- A protected profile refuses to open when its record of unlock-method changes is missing, and says what to restore from a backup.
- Each version's notes give a stricter command to check where a download was built: it names the release workflow and the main branch.
- The Flatpak bundle is checked file by file against the attested archive before it is signed.
- In the Immersive mode, the toolbar no longer covers the tab list or the Assistant's panel, the page does not shift in Focus, and a dragged tab keeps the tab list open.
- On KDE, the profile button keeps its contrast after the system changes between light and dark with the browser open.
- The Guard's review page updates by itself when a finding changes, and a replaced extension shows the version the browser took in.
- A profile unlocked from the phone is locked again when its lock watcher cannot start, and the watcher no longer misses a browser that closed within half a second.
- After a change to the unlock methods, the protected profile's pages show the result even when the state cannot be read again.
- Started with the confined option on a system where the browser could not sandbox page content inside it, such as Ubuntu by default, Nulavio refuses to start and says why, instead of running with less protection.
- Nulavio removes one more environment variable that weakens the engine's sandbox before the browser starts, and the doctor command says when it is set.
- A window density fixed by an administrator shows as fixed in Settings.

In Portuguese and English: https://nulavio.net/novidades/160.0-0.6/ and https://nulavio.net/en/whats-new/160.0-0.6/

### Features

- profiles: every profile behind a password, with the chooser as the only way in (#289) ([64e2348f7816](https://github.com/nulavio/nulavio/commit/64e2348f78163b980ea828eea03b3c20e11d6800))
- prefs: clean links drop the tracking parameters the engine's lists miss (#309) ([eb452e389412](https://github.com/nulavio/nulavio/commit/eb452e38941262db8c84eeb5cff7983c66997c2f))
- shell: Ctrl+Shift+L copies a link to the selected text (#329) ([ab0ed735694b](https://github.com/nulavio/nulavio/commit/ab0ed735694ba9647e4f9bfb5025584676715207))
- shell: Immersive gets a pin for touch, and shows a tab opened in the background (#335) ([b05c1fa0200b](https://github.com/nulavio/nulavio/commit/b05c1fa0200be6c22c569217c4ea822dd1d08b17))
- shell: in Immersive a site too long for the band's row gets a line of its own (#342) ([60da0b269e2d](https://github.com/nulavio/nulavio/commit/60da0b269e2dc4afd1eb0b9d9cb676ade188bb37))
- shell: routing rules for Google's sites offered when the person signs in to Google in a profile (#350) ([ec029ba886fd](https://github.com/nulavio/nulavio/commit/ec029ba886fd433c4a5ec79f629521a4725f157f))
- perf: one command measures startup and memory against a baseline build (#353) ([1b00ed654376](https://github.com/nulavio/nulavio/commit/1b00ed654376a3f330f1f356604461b87fcae14d))
- perf: Speedometer 3.1, pinned and served from this machine (#354) ([2f497f9c4f1d](https://github.com/nulavio/nulavio/commit/2f497f9c4f1dc4401d6c66b2442c318a22d5d704))
- perf: JetStream 3.0 and MotionMark 1.3.2, pinned and served from this machine (#357) ([09a1843e5c34](https://github.com/nulavio/nulavio/commit/09a1843e5c342a7830a7ec7920f772503bcef58d))
- perf: frame time from the same command, on a private Xvfb (#358) ([72c34d0e8138](https://github.com/nulavio/nulavio/commit/72c34d0e8138c7dac6673b280ebb969f765c370b))
- perf: stock Firefox 160.0 as a second baseline, pinned to Mozilla's archive (#359) ([4ed5f12a3fc8](https://github.com/nulavio/nulavio/commit/4ed5f12a3fc85c09609b6c10d6ab5335dbc797d2))
- perf: a 95 % bootstrap interval for each change (#360) ([f90fc7caacfb](https://github.com/nulavio/nulavio/commit/f90fc7caacfbba17b83e428ab0f6d96a1ca35778))
- perf: measure each published release against the one before it and Firefox (#363) ([df5e937f5cc4](https://github.com/nulavio/nulavio/commit/df5e937f5cc48a52fa3fd1adf3869ddcaa8d51e4))
- perf: the tools CLI and the fingerprinting protections' cost from the same command (#366) ([5e289a2e9050](https://github.com/nulavio/nulavio/commit/5e289a2e90503006c7210a2db42428d5292207b7))
- shell: meeting links open in the app or join in the browser, per profile (#343) ([1016f9000d57](https://github.com/nulavio/nulavio/commit/1016f9000d5743d77c73961512be5809dca4be4b))
- fingerprinting: pages read one screen size and one processor count on every computer (#375) ([aa3590b6d1eb](https://github.com/nulavio/nulavio/commit/aa3590b6d1eb4fb5117eca72e14b63040bc57064))
- fingerprinting: pages read UTC as the time zone, with a switch per site in the shield's panel (#379) ([9bde32867450](https://github.com/nulavio/nulavio/commit/9bde32867450657a6c6fa821ba822202437d6a73))

### Fixes

- the rest of the experience follow-ups (cookie notices, the band, tests that switched HTTPS-Only off) (#287) ([81e94bdf4dad](https://github.com/nulavio/nulavio/commit/81e94bdf4dad6b02a857e6c9ac7bb5873b40d79d))
- shell: what's new starts with the browser: SessionStore from the address the engine has (#306) ([445192aea483](https://github.com/nulavio/nulavio/commit/445192aea483082d7c4836617d4190ff1e458eb2))
- release: the Companion job validates the Gradle wrapper and refuses an app changed without a new version (#299) ([3dcb1af0ba2e](https://github.com/nulavio/nulavio/commit/3dcb1af0ba2ee6ede32f78255e6212c358535057))
- vault: the lock watcher sees an engine that lived under half a second (#303) ([f9e483ac6a6d](https://github.com/nulavio/nulavio/commit/f9e483ac6a6d72deba02167b528f4c211d94ae75))
- launcher: --confined refuses to start where the engine could not sandbox its content inside bubblewrap (#295) ([a8e09b9a7a40](https://github.com/nulavio/nulavio/commit/a8e09b9a7a40388919d02612c60f27c3fd32a7e1))
- release: sign\_repo.sh and sign\_apt\_repo.sh verify the rehearsal before they sign (#298) ([a812a118db66](https://github.com/nulavio/nulavio/commit/a812a118db6699566917b716212e5cdbee60ebc8))
- shell: a density an administrator fixed reads as fixed in Settings (#302) ([f626623e2b41](https://github.com/nulavio/nulavio/commit/f626623e2b41e5fe0af7ff489b4f0c7ee87946e0))
- vault: the lock watcher's fallback allows the kernel's coarse file clock (#314) ([e68d02e963fe](https://github.com/nulavio/nulavio/commit/e68d02e963fe2f9794eb9dcb68b2a3e0538b2c41))
- shell: the vault pages keep a change's result when the state cannot be read again (#308) ([d6978110c7fe](https://github.com/nulavio/nulavio/commit/d6978110c7fea8e7c21fa06a5d2e7e7ab3b3892c))
- vault: a phone unlock locks the profile again when its watcher cannot start (#330) ([7d6b49e00d8c](https://github.com/nulavio/nulavio/commit/7d6b49e00d8cf7c1c5388ea3cdb187b04b0c39ec))
- release: the check after upload compares the served dnf repository file whole (#331) ([a7df2e5e5014](https://github.com/nulavio/nulavio/commit/a7df2e5e5014493bec8432f2073621dbfdc128bc))
- release: the signing role's session leaves the publish job once it has signed (#332) ([02107a1b364f](https://github.com/nulavio/nulavio/commit/02107a1b364f6be6f817941e8c4a1dc53f064388))
- launcher: the engine starts without MOZ\_ASSUME\_USER\_NS, and doctor says when it is set (#333) ([a142f9ca2e14](https://github.com/nulavio/nulavio/commit/a142f9ca2e14cdf676ec4bd4ac346d27a96a8ec4))
- release: the Flatpak bundle is checked against the attested archive before it is signed (#338) ([f16063f44d66](https://github.com/nulavio/nulavio/commit/f16063f44d661b49824039420021bdeff350a444))
- guard: a waiting finding says the version the engine took in after the start-up check (#341) ([a3dfaa1b6625](https://github.com/nulavio/nulavio/commit/a3dfaa1b66256cf901a25e06714b8ba30b330458))
- guard: the review page redraws when a finding changes while it is open (#352) ([5786cbaad6ed](https://github.com/nulavio/nulavio/commit/5786cbaad6ed962ba995d56ffbbfe6b1ac211f7a))
- shell: in Immersive the toolbar covers neither the tab list nor the assistant, and a dragged tab keeps the list (#355) ([f07a873e48bc](https://github.com/nulavio/nulavio/commit/f07a873e48bcf991af241c40edca1809d3fffc12))
- perf: memory is read in a third start and only once two readings agree (#361) ([371269024479](https://github.com/nulavio/nulavio/commit/371269024479e028babbe5f70957a22efc948c53))
- shell: the profile button follows a desktop's live scheme change (#369) ([6bb714023d32](https://github.com/nulavio/nulavio/commit/6bb714023d329397e370f8991fbb15cf4ed2ad6d))
- release: the upload runs in a job that cannot take the signing role (#356) ([cc1bb14342fe](https://github.com/nulavio/nulavio/commit/cc1bb14342fe727a33ee19a3fcc2f12ef92cb054))
- harden the release notes' attestation check and the Vault's generation record (#370) ([3a5dece8c545](https://github.com/nulavio/nulavio/commit/3a5dece8c5457b58fe8a3b5a0c5632f6867ec366))
- release: the signing role trusts the two signing workflows on main, not any job of the environment (#372) ([c4567628b4f8](https://github.com/nulavio/nulavio/commit/c4567628b4f89531d5a618740714a02568be45ed))
- release: the release run's integration tests pass on a build of a new version (#376) ([05956707afee](https://github.com/nulavio/nulavio/commit/05956707afee77e7ade439b20c34b14741a5cfad))
- fingerprinting: only pages of the web, in tabs, read the constant screen, and an open page follows the switch (#382) ([7b94d699d48b](https://github.com/nulavio/nulavio/commit/7b94d699d48b91cd8b3422c4a63a1039ca6b278d))

### Documentation

- security: the scope packet for the independent review of the Vault and the release chain (#294) ([e39a4ac3c029](https://github.com/nulavio/nulavio/commit/e39a4ac3c0292e04b2064e7bb4a726ab8482a9ce))
- security: what Google still sees when you sign in to its services, and what is allowed on other sites (#307) ([cf0bdf733005](https://github.com/nulavio/nulavio/commit/cf0bdf733005539475e62e355df01652014d4f50))
- design: the maintainer's mockup of Imersivo "Faixa" as the spike's reference (#349) ([8884a072b947](https://github.com/nulavio/nulavio/commit/8884a072b947a51d65368f6c46c623d39ca674c9))
- perf: the suite, its method and the first published baseline against Firefox 160.0 (#365) ([c4fefbb81d84](https://github.com/nulavio/nulavio/commit/c4fefbb81d84ada88be5b73b3ab3b4386eaa3da1))
- release: what is new in 160.0-0.6 (#373) ([38ddc81845e1](https://github.com/nulavio/nulavio/commit/38ddc81845e1a01e03b2eb930984b659ece2111e))
- release: 160.0-0.6's notes name the fingerprinting changes it ships (#383) ([39afecfa19be](https://github.com/nulavio/nulavio/commit/39afecfa19be482978748ee56f38c20605004ca5))

### Tests

- the clock-step test waits for its stand-in engine to finish starting (#297) ([f26201b07483](https://github.com/nulavio/nulavio/commit/f26201b07483880e2a9df32a16d0d8c9924ae4c8))
- Copy Link to Highlight in the Nulavio build, and where to read about it (#300) ([43c313f41882](https://github.com/nulavio/nulavio/commit/43c313f41882aeaa2e3f19e16957f4db945ccedd))
- calls work with Nulavio's prefs: a WebRTC call on this computer carries audio and video (#311) ([03ef3af41223](https://github.com/nulavio/nulavio/commit/03ef3af4122348504c64722e6d9d9b571742d293))
- the text-fragment test reads the highlight from the page, and waits for the menu to close (#313) ([bcb02e4744b5](https://github.com/nulavio/nulavio/commit/bcb02e4744b531ff4b18a3ad728256d3f7e94fba))
- protected media plays in the Nulavio build once DRM is on, and a site's DRM storage clears with its data (#310) ([3832b802d3d6](https://github.com/nulavio/nulavio/commit/3832b802d3d60d6df626641b7e61df42c6c76865))
- fuzz the nv1 messages and the AI Bridge's address classifier with Hypothesis (#305) ([dfc5de2b417b](https://github.com/nulavio/nulavio/commit/dfc5de2b417bc4331b3da1a2f2c95156b09c4abf))
- guard: another signed version put in place while closed is reported (#336) ([637bd545d4bd](https://github.com/nulavio/nulavio/commit/637bd545d4bd4bc33fbb89b68c473304c78471a4))
- drm: Widevine installs and a public test stream plays; the bar and the setting are there (#340) ([6bd2506bc0e9](https://github.com/nulavio/nulavio/commit/6bd2506bc0e9889b33b0543f62c7a4e60f34fb16))
- content-filter: Google's analytics, tag manager and ad tags on another site load nothing (#339) ([1ae7b0583755](https://github.com/nulavio/nulavio/commit/1ae7b0583755f18a44b9061ac2aadb714754fcf0))
- fingerprinting: PrivacyTests' 25 probes run on the Nulavio build with their pass rule (#374) ([554208990df6](https://github.com/nulavio/nulavio/commit/554208990df6ab24e489f4078f8a9d98ad82cb50))
- clean-links: the menu opens once the engine has read its clean-link lists (#381) ([6ae7deae247e](https://github.com/nulavio/nulavio/commit/6ae7deae247e57c27ee9cb0d330f775db68f218c))

### Maintenance

- release: record v160.0-0.5 (#304) ([30e3ba941373](https://github.com/nulavio/nulavio/commit/30e3ba9413732c7b2062dbc349284109a40e5ed8))

### Build and CI

- ai-review: send a pull request to the model only when it touches a CODEOWNERS path or carries the ai-review label (#296) ([3267fa5af450](https://github.com/nulavio/nulavio/commit/3267fa5af450c358f475bf5d8676d590ee0c0763))
- ai-review: call the Messages API from a standard-library script instead of Claude Code (#301) ([4ff8867c8189](https://github.com/nulavio/nulavio/commit/4ff8867c8189af9c9953db1354da45df2286c707))

[Full changelog](https://github.com/nulavio/nulavio/compare/v160.0-0.5...7b94d699d48b91cd8b3422c4a63a1039ca6b278d)

### Install and verify

Install or upgrade on Fedora or Ubuntu: https://nulavio.net/en/download/

On Ubuntu, `nulavio.sources` from the download page has the SHA-256 `f77857a1515bcf9cb07a5e213f0525e36784e1d47bafb700f9d3e158fc537745`.

Other distributions, with Flatpak:

```sh
flatpak install --user nulavio-160.0-0.6.x86_64.flatpak
```

Nulavio Companion, the Android app for phone unlock: `nulavio-companion-0.1.0.apk`. Its signing certificate's SHA-256 is `d78d255ac7d83cc3e70d946921a5921c76dd92d9b865fcd12893b36d2ae9d3be` (`apksigner verify --print-certs nulavio-companion-0.1.0.apk` prints it).

`SHA256SUMS` lists every release asset except itself and its detached signature, `SHA256SUMS.asc`. First verify the signature with key `298A9093BAABB26F79BB29F4BF47E5FA9EDB8DB1` as shown on the download page. Every release asset also has a GitHub build-provenance attestation from the release workflow on `main`. Verify it with both options below.

```sh
gh attestation verify <file> --repo nulavio/nulavio \
  --signer-workflow nulavio/nulavio/.github/workflows/release.yml --source-ref refs/heads/main
```

[Build and test run](https://github.com/nulavio/nulavio/actions/runs/43811410472).

[Security changelog](https://github.com/nulavio/nulavio/blob/main/docs/security/changelog.md) and [published advisories](https://github.com/nulavio/nulavio/security/advisories). Commit categories are not a vulnerability assessment.


<!-- release:v160.0-0.5 -->
## [160.0-0.5](https://github.com/nulavio/nulavio/releases/tag/v160.0-0.5) — 2026-11-14

Nulavio 160.0-0.5, built from Firefox 160.0 (commit f5f1f1b79456).

### What's new

An update of the alpha with the same engine (Firefox 160.0): protected profiles that are easier to open and to keep, and fixes in the Guard, the Assistant and the Immersive mode.

#### What is new

- Each version's notes come with the browser: they are in Settings, About, and reading them sends nothing anywhere. The Help menu entry and the bar after an update come in the next version (corrected after release: #306).
- The engine's profile chooser unlocks a protected profile before it opens it, with the password, this computer's login or the recovery code.
- Replacing the recovery code takes two steps: the old code keeps working until you type the new one back.
- The Nulavio Companion app for Android comes with each release, signed with the project's key: download it from nulavio.net's download page, which shows the certificate's fingerprint to check.

#### Fixes

- When a change to the unlock methods is saved but not recorded inside the profile, the browser says so.
- The Guard notices when an extension's package is replaced by another file, even under the same version.
- An agent without permission for local resources sends no request to this computer or the local network.
- In the Immersive mode, the side tab list stays below the toolbar.
- The Assistant's item for selected text does not show in private windows.
- After making Nulavio the default browser on a package install, the menu shows one Nulavio.
- The phone pairing page no longer sends people to F-Droid, where the app is not yet, and says where to get it.

In Portuguese and English: https://nulavio.net/novidades/160.0-0.5/ and https://nulavio.net/en/whats-new/160.0-0.5/

### Features

- profiles: the profile chooser unlocks a protected profile before it starts it (#267) ([96a98cc62685](https://github.com/nulavio/nulavio/commit/96a98cc626855c49ae0819c0b316dbef8265f6df))
- release: a KMS signer for the Companion's APK, and ADR 0014 for its key (#260) ([724ccb5b8eab](https://github.com/nulavio/nulavio/commit/724ccb5b8eab194a5b5f4742c5530a85a9b1265f))
- release: each release measures the media in the history against ADR 0013's budget (#271) ([1790160fbd79](https://github.com/nulavio/nulavio/commit/1790160fbd79c7a85179ebe8233e416753475b9d))
- release: what is new in each version, written once and shown on the site (#272) ([59e574bc033d](https://github.com/nulavio/nulavio/commit/59e574bc033dc32e22558c640c47d105dd0d9e3b))
- vault: a new key for a protected profile, so a removed method stops opening old copies of the key file (#275) ([92f995f8d51c](https://github.com/nulavio/nulavio/commit/92f995f8d51c10163836e391d87a1535f43661e9))
- release: the Companion's own signing key in KMS, and releases that build, sign and attach its APK (#281) ([ecf4bf476287](https://github.com/nulavio/nulavio/commit/ecf4bf47628711b7181a0f75fc7e348ab6a56f4f))
- site: the download pages offer the Flatpak bundle, with its checks, permissions and limits (#288) ([102dcd104a6e](https://github.com/nulavio/nulavio/commit/102dcd104a6e8fc240663651711272b57852eaac))
- shell: what's new in this version, in the browser: the packed notes, a reader, and one bar after an update (#290) ([fe7dd4a7a5d8](https://github.com/nulavio/nulavio/commit/fe7dd4a7a5d8befa04cc5c38c3047aa8596aa326))

### Fixes

- settings: states and words the settings review found untrue in narrow cases (#255) ([d0165f6a5746](https://github.com/nulavio/nulavio/commit/d0165f6a57464f0ba9ae3e96d7add7aec5b5c718))
- ai: an agent without local\_resources sends no request to this computer or the local network (#248) ([3f562ba2eb3c](https://github.com/nulavio/nulavio/commit/3f562ba2eb3cb60e2864c0ea55697d85ab5781d7))
- vault: a recovery code replacement keeps the old code until the new one is typed back (#252) ([80c580e36a36](https://github.com/nulavio/nulavio/commit/80c580e36a3686819266a598ed302973890a003e))
- assistant: the selection item is hidden in a private window before its menu is drawn (#254) ([846286f8dd36](https://github.com/nulavio/nulavio/commit/846286f8dd36a0029ea75b8b44e8be10ff82b1bc))
- immersive: the side tab list stays under the toolbar, and a click outside the toolbar takes the keyboard out of it (#256) ([058fa409e048](https://github.com/nulavio/nulavio/commit/058fa409e048bec66e966284826b84b361141519))
- vault: the browser says when a change to the unlock methods was saved but not recorded (#253) ([522031d8e1fa](https://github.com/nulavio/nulavio/commit/522031d8e1fa8e102f5de63d03a62605d53626a5))
- shell: the phone page no longer sends people to F-Droid for the Companion (#261) ([70e3b5f7eb78](https://github.com/nulavio/nulavio/commit/70e3b5f7eb78c8de6cc5a3b3ae10fee575b63f3d))
- site: the engineering pages say which alpha is out, from release.json (#266) ([dca4ff10b4f9](https://github.com/nulavio/nulavio/commit/dca4ff10b4f9375fb57bd7540d021364bb5122f5))
- guard: report a replaced extension package by its digest, whatever version the engine says (#264) ([818c26d682e6](https://github.com/nulavio/nulavio/commit/818c26d682e6cab29f672771b17a76bafd41299e))
- ci: a refused AI review says whether it was credit, a spending limit or a parameter (#265) ([2363a5dcd214](https://github.com/nulavio/nulavio/commit/2363a5dcd214926c6c574b0350f3a1075e47178a))
- connect: one Nulavio in the menu after making it the default on a package install (#278) ([365fe1a997c0](https://github.com/nulavio/nulavio/commit/365fe1a997c02225ba02384edf1ae15a59894596))
- release: the APK signer refuses a data descriptor that only the local header announces (#291) ([e29976343463](https://github.com/nulavio/nulavio/commit/e29976343463196f791d74b757d938dba0b92c48))

### Security-related changes

- site: the deploy job reads the Cloudflare token from the site environment (#233) ([183121407a6f](https://github.com/nulavio/nulavio/commit/183121407a6fa9caf848e4f4b9b1ba1e2d5bcb2b))
- process: agents' instructions and skills get the second, independent review (#262) ([9076ea88a8ba](https://github.com/nulavio/nulavio/commit/9076ea88a8baac4fb13ac0513b5e84b283da80b2))

### Documentation

- product: #201 waits on Cloudflare and leaves wave 0 for After 1.0 (#235) ([b507b61fa464](https://github.com/nulavio/nulavio/commit/b507b61fa46422c03098311dad870e1f36139147))
- adr: follow Firefox Release past ten engine patches (#247) ([d9c6a97ff531](https://github.com/nulavio/nulavio/commit/d9c6a97ff531da4c8eed81f44b838737d6d1f083))
- security: accept plain-http search engines added by hand (R72) (#259) ([3c98251fd3bf](https://github.com/nulavio/nulavio/commit/3c98251fd3bff454634eea2651cd1a180a7ace6d))
- design: the install journey, walked on a clean Fedora KDE session (#276) ([c7b3355fabf8](https://github.com/nulavio/nulavio/commit/c7b3355fabf85c40c3b486574e93de03e06c26b9))
- process: agents' worktrees leave out the design screenshots (#270) ([cffbeb60125f](https://github.com/nulavio/nulavio/commit/cffbeb60125fa8926c7ad7dc32198da8259512cf))
- an AGENTS.md in each area of the repository (#263) ([6ed3cc2bb563](https://github.com/nulavio/nulavio/commit/6ed3cc2bb5630de14a69391e30757bd325113fb0))
- release: what is new in 160.0-0.5 (#279) ([fec77f6761e3](https://github.com/nulavio/nulavio/commit/fec77f6761e30ab31f31a02323fb6b2429dd1916))
- security: R46 records what the confined mode costs on Ubuntu (#285) ([040e44bb18a4](https://github.com/nulavio/nulavio/commit/040e44bb18a422fbacebbcda7522202744f903cb))
- release: 160.0-0.5's what's new names the browser's own notes and the bar after an update (#293) ([f5f1f1b79456](https://github.com/nulavio/nulavio/commit/f5f1f1b79456ac636a23466cfec84bcc7733cf98))

### Tests

- guard: the release run downloads the pinned extension instead of skipping the Guard's checks on it (#250) ([3896500e36d5](https://github.com/nulavio/nulavio/commit/3896500e36d5a2732c4fdd4229cb6ce3d9c33c79))
- search: the engine's own dialog takes a plain-http search address with no word said (#251) ([9cecc8acdfc1](https://github.com/nulavio/nulavio/commit/9cecc8acdfc18751f28f46e04e2963aad5d83e71))
- harness: a failing nulavio call says its exit status and the end of its stderr (#269) ([3d0e302b65ee](https://github.com/nulavio/nulavio/commit/3d0e302b65ee4dd5053b9b610368519ae4cbacfa))
- release: run the release scripts to check their signing and publishing protections (#268) ([10cfc7a0006f](https://github.com/nulavio/nulavio/commit/10cfc7a0006ff9d132c0cc40858ddd830c262836))

### Maintenance

- release: record v160.0-0.3 (#234) ([89fc823c5bd6](https://github.com/nulavio/nulavio/commit/89fc823c5bd64796e2f1513e8814dc8d5cb9fc2f))
- release: record v160.0-0.4 (#237) ([c300b3ad5b2f](https://github.com/nulavio/nulavio/commit/c300b3ad5b2fee0c326022d96a97ce4cb386902b))

[Full changelog](https://github.com/nulavio/nulavio/compare/v160.0-0.4...f5f1f1b79456ac636a23466cfec84bcc7733cf98)

### Install and verify

Install or upgrade on Fedora or Ubuntu: https://nulavio.net/en/download/

On Ubuntu, `nulavio.sources` from the download page has the SHA-256 `f77857a1515bcf9cb07a5e213f0525e36784e1d47bafb700f9d3e158fc537745`.

Other distributions, with Flatpak:

```sh
flatpak install --user nulavio-160.0-0.5.x86_64.flatpak
```

Nulavio Companion, the Android app for phone unlock: `nulavio-companion-0.1.0.apk`. Its signing certificate's SHA-256 is `d78d255ac7d83cc3e70d946921a5921c76dd92d9b865fcd12893b36d2ae9d3be` (`apksigner verify --print-certs nulavio-companion-0.1.0.apk` prints it).

`SHA256SUMS` lists every release asset except itself and its detached signature, `SHA256SUMS.asc`. First verify the signature with key `298A9093BAABB26F79BB29F4BF47E5FA9EDB8DB1` as shown on the download page. Every release asset also has a GitHub build-provenance attestation from the release workflow on `main`. Verify it with both options below.

```sh
gh attestation verify <file> --repo nulavio/nulavio \
  --signer-workflow nulavio/nulavio/.github/workflows/release.yml --source-ref refs/heads/main
```

[Build and test run](https://github.com/nulavio/nulavio/actions/runs/43633960941).

[Security changelog](https://github.com/nulavio/nulavio/blob/main/docs/security/changelog.md) and [published advisories](https://github.com/nulavio/nulavio/security/advisories). Commit categories are not a vulnerability assessment.


<!-- release:v160.0-0.4 -->
## [160.0-0.4](https://github.com/nulavio/nulavio/releases/tag/v160.0-0.4) — 2026-11-14

Nulavio 160.0-0.4, built from Firefox 160.0 (commit a9ff2ff7c200).

### Features

- release: publish the Flatpak as a release asset until it is on Flathub (#87) ([b0a695bd8274](https://github.com/nulavio/nulavio/commit/b0a695bd8274af85b14aab3f0a7267cb52f21267))
- filter: a new profile starts with the lists Helium switches on (a default, never a lock) (#83) ([3584240963f1](https://github.com/nulavio/nulavio/commit/3584240963f1c2c5fea2bd7806473f625dccfdc7))
- experience: one settings page inside the engine's own, Immersive, the first run as a stage and the frame (#132) ([053a42ab3b7f](https://github.com/nulavio/nulavio/commit/053a42ab3b7fce8f365f55d972b62fd0408c9cb8))
- site: a waitlist sign-up is answered with a private link, which is what removes it (#178) ([1f706a72b193](https://github.com/nulavio/nulavio/commit/1f706a72b193b71cd50b26b22c96d8fb7df93102))
- site: add sitemap and bilingual search metadata (#191) ([e1db1d128b36](https://github.com/nulavio/nulavio/commit/e1db1d128b363b86b31ba6b117c77a45e28e22af))
- release: automate release notes and published metadata (#196) ([c779dfd770fd](https://github.com/nulavio/nulavio/commit/c779dfd770fddab9deab3e41b2a9c00d1d0b731e))
- release: a signed APT repository, so Ubuntu gets the .deb and its updates through apt (#214) ([9c2b64d3f208](https://github.com/nulavio/nulavio/commit/9c2b64d3f208dc17c34e5eecfe397db9a6324658))

### Fixes

- prefs: no question to Google's update service about a DRM module that is off (#110) ([7f44a7bd1e6e](https://github.com/nulavio/nulavio/commit/7f44a7bd1e6e36a49d9b2b1698d7ba0f161b4b80))
- profiles: the engine's start-up chooser off, and a protected profile is never the profile a plain start opens (#68) ([30e89aef22b7](https://github.com/nulavio/nulavio/commit/30e89aef22b7f3d171fac37e3db0e971a2c008f8))
- guard: the engine's held update is not reported, the bar says what waits, and what another program does to an extension is (#76) ([d45ede2c8283](https://github.com/nulavio/nulavio/commit/d45ede2c82834c7e779afdabfad4adbb934771aa))
- prefs: the plugin and built-in add-on checks no longer tell Mozilla the kernel, GTK and libpulse versions or Nulavio's name (#127) ([696802497844](https://github.com/nulavio/nulavio/commit/6968024978441d89a8c2e4107308879641e54bd4))
- packaging: the packages name both licences (#140) ([4dd36fc1f41d](https://github.com/nulavio/nulavio/commit/4dd36fc1f41d061e517063af12b3dee29866a205))
- frontend: the audit after the alpha and its seven corrections (#143) ([f7fb3cc28242](https://github.com/nulavio/nulavio/commit/f7fb3cc28242568a3ab3a0fc172eea50efc83511))
- ci: the upstream marker pattern has one reading, and the code scanning alerts are settled (#147) ([3fa431995b1f](https://github.com/nulavio/nulavio/commit/3fa431995b1f5daf58c34a80709b1d700d3baa15))
- ci: the AI review installs bubblewrap, which Claude Code needs to start (#188) ([69d36b92161a](https://github.com/nulavio/nulavio/commit/69d36b92161a89ee6453e0dd3451d1be3b0a4f8a))
- site: the landing marks what the alpha does not have yet; band initial at 11 px (#203) ([41b35b3c7fea](https://github.com/nulavio/nulavio/commit/41b35b3c7feac1197d97ec1c16383a01888c50d6))
- ci: the AI review says why it ended when the model API refuses it (#200) ([ac3dbaa754b4](https://github.com/nulavio/nulavio/commit/ac3dbaa754b4630dc6f85e5239f3a7516ea639ec))
- ci: the AI reviewer is told about the empty files its own tool leaves in the tree (#206) ([745a3a38657f](https://github.com/nulavio/nulavio/commit/745a3a38657f7d92099dda70b988c83aded57f96))

### Security-related changes

- stricter session, address and form checks in the AI Bridge; unlock-method changes recorded in the Vault (#150) ([c1ae83235fde](https://github.com/nulavio/nulavio/commit/c1ae83235fdeed18bfad48ae0318b98d9a854002))

### Documentation

- process: coding agents review and merge their own pull requests (#133) ([36ccaf86f85e](https://github.com/nulavio/nulavio/commit/36ccaf86f85e8b6eb83178019a3ec85824b5cc32))
- security: what a new profile contacts by itself, and a test that fails on an address that is not listed (#125) ([cdc79afec2a8](https://github.com/nulavio/nulavio/commit/cdc79afec2a8d4723a1f0218e863263ebe994d92))
- native content filter spike (ADR 0012, proposed) and issues as the shared backlog (#96) ([0476abb9f848](https://github.com/nulavio/nulavio/commit/0476abb9f848ecd492e312e2ec580116159d3178))
- repository layout measured, ADR 0013 proposed (one repository, organized by area), and where private work goes (#146) ([2751023a74a7](https://github.com/nulavio/nulavio/commit/2751023a74a7157a600ef7d4e89fbe7332d4184c))
- adr: ADR 0013 accepted, private work adopted with what its first run showed (#184) ([546deee14182](https://github.com/nulavio/nulavio/commit/546deee14182e7b16efaa8f45fa397ee5a489401))
- refine supporters and remove unregistered-trademark disclosures (#183) ([543079c58071](https://github.com/nulavio/nulavio/commit/543079c580718f10cd1886fbe5830a4784c1c86c))
- security: R70, what a removed unlock method still opens and what an interrupted change leaves (#186) ([2e8c3e846b03](https://github.com/nulavio/nulavio/commit/2e8c3e846b0312c6b44da324feca28e96c4af4d1))
- agents: project skills for pull requests, engine checks, the Shell and private fixes (#213) ([e2b68d283ce6](https://github.com/nulavio/nulavio/commit/e2b68d283ce60f745ebf1a0a382fed4caef35c4a))
- process: how the AI review's federation rule has to match this repository (#208) ([1e6ddc842c91](https://github.com/nulavio/nulavio/commit/1e6ddc842c912a9e320fcb8b15fa2b8fa40d16bf))
- product: the road to 1.0 in waves, with its milestones and release plan (#229) ([f3d453ed6bfe](https://github.com/nulavio/nulavio/commit/f3d453ed6bfe8d435289e32640d6a4a4b587b21a))
- process: the board's Model field follows Anthropic's model and effort guidance (#230) ([6c2168f75194](https://github.com/nulavio/nulavio/commit/6c2168f75194667901cc61cb4f359d146eadee27))

### Tests

- filter: the content-filter test removes its temporary home (#139) ([ea581e04d742](https://github.com/nulavio/nulavio/commit/ea581e04d74211b648d1a053dbb47263733a42fe))
- keepassxc: the end-to-end step waits for what it reads instead of sleeping (#144) ([bbe80464e7e0](https://github.com/nulavio/nulavio/commit/bbe80464e7e03755e0e0d711e2eae5c620031299))
- engine: the permissions walk skips a file the running engine removed (#210) ([3009d501413c](https://github.com/nulavio/nulavio/commit/3009d501413cade21b682ca1b09f16df6cd24d63))
- engine: the settings helper finds the driver's tab by its handle (#232) ([a9ff2ff7c200](https://github.com/nulavio/nulavio/commit/a9ff2ff7c2008448eb55087b09b19166deeb00df))

### Maintenance

- review: CodeRabbit configured as an advisory reviewer, with instructions per area (#145) ([11f4547d503e](https://github.com/nulavio/nulavio/commit/11f4547d503edde3c62f612762899f49c62bdc0c))
- dev: add shared Modern Web Guidance tooling (#197) ([45c66026c71e](https://github.com/nulavio/nulavio/commit/45c66026c71e8559f7983e09f86ffa1e5285b10c))

### Build and CI

- release: compose the Flatpak's appstream with absolute media URLs, as Flathub does (#82) ([52f393221e12](https://github.com/nulavio/nulavio/commit/52f393221e12ffa00a14230638990e8c670f6b1f))
- deps: claude-code-action v1.0.268 with Claude Code 2.1.318, and codeql-action v4.39.3 (#63) ([fae9c9d2b04b](https://github.com/nulavio/nulavio/commit/fae9c9d2b04b07c2dc773a613aff860d7e0598ef))
- deps: Bump wrangler from 4.157.0 to 4.158.0 in /ci/site in the site-deploy group (#134) ([c5629cafbfcd](https://github.com/nulavio/nulavio/commit/c5629cafbfcd60164377e759c09936d684cc1689))

### Other changes

- release: 160.0-0.3 is the published release (#85) ([e1768d03630d](https://github.com/nulavio/nulavio/commit/e1768d03630d4aa26e2838cab04d2f5ab96a05ab))

[Full changelog](https://github.com/nulavio/nulavio/compare/v160.0-0.3...a9ff2ff7c2008448eb55087b09b19166deeb00df)

### Install and verify

Install or upgrade on Fedora or Ubuntu: https://nulavio.net/en/download/

On Ubuntu, `nulavio.sources` from the download page has the SHA-256 `f77857a1515bcf9cb07a5e213f0525e36784e1d47bafb700f9d3e158fc537745`.

Other distributions, with Flatpak:

```sh
flatpak install --user nulavio-160.0-0.4.x86_64.flatpak
```

`SHA256SUMS` lists every release asset except itself and its detached signature, `SHA256SUMS.asc`. First verify the signature with key `298A9093BAABB26F79BB29F4BF47E5FA9EDB8DB1` as shown on the download page. Every release asset also has a GitHub build-provenance attestation from the release workflow on `main`. Verify it with both options below.

```sh
gh attestation verify <file> --repo nulavio/nulavio \
  --signer-workflow nulavio/nulavio/.github/workflows/release.yml --source-ref refs/heads/main
```

[Build and test run](https://github.com/nulavio/nulavio/actions/runs/43534834214).

[Security changelog](https://github.com/nulavio/nulavio/blob/main/docs/security/changelog.md) and [published advisories](https://github.com/nulavio/nulavio/security/advisories). Commit categories are not a vulnerability assessment.


<!-- release:v160.0-0.3 -->
## [160.0-0.3](https://github.com/nulavio/nulavio/releases/tag/v160.0-0.3) — 2026-11-11

Nulavio 160.0-0.3, built from Firefox 160.0 (commit 123b12def4eb).

Install or upgrade on Fedora: https://nulavio.net/en/download/

`SHA256SUMS` lists every release asset except itself and its detached signature, `SHA256SUMS.asc`. First verify the signature with key `298A9093BAABB26F79BB29F4BF47E5FA9EDB8DB1` as shown on the download page. Every release asset also has a GitHub build-provenance attestation from the release workflow on `main`. Verify it with both options below.

    gh attestation verify <file> --repo nulavio/nulavio \
      --signer-workflow nulavio/nulavio/.github/workflows/release.yml --source-ref refs/heads/main

Built and tested by run https://github.com/nulavio/nulavio/actions/runs/43102367281.

