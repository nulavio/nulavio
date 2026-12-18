# Update and security-patch policy

## Principles

- Security updates are never disabled to simplify development or testing.
- No silent downgrades. The engine checks for a profile created by a newer version. The source launcher removes `MOZ_ALLOW_DOWNGRADE` from its child environment. The RPM and DEB entry points pass the session environment to the engine.
- Every artefact Nulavio pins has a verifiable identity: a GPG key fingerprint, or a SHA-256 plus a Mozilla signature.
- Pins other than the engine (actions, ruff, Gradle and the Companion's libraries, base images, extensions) are kept current by Dependabot and checked daily for known vulnerabilities: [dependency updates](../security/dependency-updates.md).

## Pinned dependencies

- Dependabot (`.github/dependabot.yml`) opens grouped pull requests: actions weekly on Wednesdays with a 7-day cooldown; ruff, Gradle and the base-image digests monthly. Distribution upgrades (Fedora 45, Ubuntu 27.04) are product decisions and are not proposed.
- Nothing merges automatically. A pull request is merged only with green CI, after a recorded review of the diff ([review and merging](../process/pull-requests.md#review-and-merging)). Branch protection on `main` enforces the quick checks and refuses direct pushes, administrators included; the engine integration result is read by hand.
- Gradle pull requests fail CI until a maintainer regenerates `android/gradle/verification-metadata.xml` and the lockfiles locally and reviews them with `scripts/upstream/review_gradle_verification.py`. CI or a bot never writes that file.
- A security fix does not wait for these schedules: `scripts/release/watch_dependencies.py` fails the daily `upstream` run on a known vulnerability without a dated exception (`docs/security/vulnerability-exceptions.json`), and the dependency is updated that day.

## Track A (preview)

| Component | Channel | Who acts | Nulavio's job |
|---|---|---|---|
| Engine (Firefox) | Distribution package (`dnf upgrade` on Fedora) | Distribution maintainers | `doctor` shows the package; the launcher refuses engines below `MIN_ENGINE_MAJOR` (140) |
| Language pack | Same package | Distribution | Launcher refreshes the profile copy on change |
| Extensions | AMO auto-update (signed) | Extension authors / AMO | Lock pins only the first install; refresh with review |
| Launcher | `git pull` | User | Signed releases in Phase 6 |

## Track B (Nulavio build) — targets

| Event | Deadline (the commitment) | Target |
|---|---|---|
| Mozilla security release (critical/high MFSA) | Nulavio build published **≤ 72 h** after Mozilla's release | 24 h (urgent, rules below) |
| Chemspill (out-of-band fix) | Same as critical | 24 h (urgent) |
| Regular release (a major every 2 weeks since Firefox 155, dot releases about weekly) | ≤ 7 days | 24 h when urgent by the rules below, else 72 h |
| Missed SLA twice in a row | Reversal criterion 2 in [ADR 0001](../adr/0001-engine-selection.md) | |

The tools hold every Release-channel release (major or dot) to the 72-hour deadline, because any release can carry security fixes: "overdue" and the failing `upstream` job mean 72 hours have passed since Mozilla published it. The clock starts at Mozilla's publication: the time of the product-details commit that lists the release, or the start of that day (UTC) when the time is unknown, which is stricter.

### Urgency

A release is **urgent** (24-hour target) when Mozilla's advisory for it ([MFSA](https://www.mozilla.org/security/advisories/), read by `scripts/release/mfsa.py`) shows any of:

- highest impact critical or high;
- a sandbox escape;
- exploitation in the wild reported, or mentioned in words the reader cannot settle ("unclear");
- public exploit code;
- no usable advisory: it cannot be fetched or read, or none has appeared yet (until 6 hours after Mozilla's release; an advisory that appears later raises the urgency again). Mozilla's list of advisories for a year that is missing, empty or not a list counts as "cannot be fetched" (urgent, and an error in the report). The one exception is the current year, whose directory appears with the year's first advisory: while no newer release came out in it, or while Mozilla's index of years lists the previous year and not this one (a dot release early in January, before the year's first advisory).

Otherwise it is **standard** (72 hours): only moderate or low issues, or still no advisory 6 hours after the release. A platform note ("only affects Firefox on Windows") is shown and never lowers the urgency. In 2025 and 2026 nearly every Firefox security release was urgent (high or critical; every major had sandbox escapes): about 2 or 3 a month.

**Proposed, for the maintainer to decide:** make 24 hours the public commitment for urgent releases (in [SECURITY.md](../../SECURITY.md)). Until then 24 hours is the internal target (formerly "stretch") and 72 hours the commitment.

### Process

1. Watch Mozilla's releases and security advisories (MFSA); see the fast path below.
2. In the pull request that bumps the engine (or before the build of a Nulavio-only release), add what is new for people: `packaging/whats-new/<version>.json`, both languages ([CONTRIBUTING](../../CONTRIBUTING.md#release-automation)). For a security update a short summary is enough; the release refuses a version without one.
3. Verify the source release: `scripts/upstream/verify_firefox_release.py <version>` checks `SHA256SUMS` against the **pinned** Mozilla Software Releases key (`14F2 6682 D091 6CDD 81E3 7B6D 61B7 B526 D98F 0353`) and prints the tarball hash. `scripts/release/bump_engine.py <version>` runs that check and pins the version and the hash in `browser/build/engine.json`.
4. Apply the patch stack (`browser/patches/series`, applied idempotently by `scripts/build/apply_patches.py`). Each patch has an owner, a reason and an upstreaming plan. A change to the stack needs a new reading of the Rust library for the engine's networking check, in the same pull request ([build](build.md#the-networking-check-on-rust-code)). The unit tests check that the `Owner:` and `Upstream:` headers are there and that no patch touches the sandbox or signature prefs; the review checks the reason, the plan and, for a new patch, the test of what it changes. There is no cap on the number of patches ([below](#base-branch-choice-decided-2026-11-14)).
5. Build in a clean container. Run unit and integration tests plus the provider certification smoke tests. Read what the Shell repeats of the engine's own code: for a profile's window, `NulavioProfiles` sends `--profiles-activate` itself (`sendOrStart`, #1334) where it used to call `SelectableProfileService.launchInstance(profile, [])`. Compare that method in the new release (`browser/components/profiles/SelectableProfileService.sys.mjs`) with what the Shell does, checked on 162.0: without addresses, `sendCommandLine(path, ["--profiles-activate"], true)` to a running instance, otherwise the engine started with `--profile <path> --profiles-activate` (and `-foreground` on macOS only); a change there changes `#launchChecked` in the same pull request. Before the pin moves, the new release goes through the pre-check (`scripts/release/rehearse_release.sh --precheck <version>`, which `autobuild.py` runs by itself): it is what reads the release's Rust code for the engine's networking check, and its record goes into the same pull request as the pin. Once that pull request is on `main`, the `networking-check` workflow makes the reading itself and attests it (15 to 20 minutes in its runs so far); the release's signing job requires that attestation, so for an urgent update it runs while the release builds. The attestation names the Rust compiler its build used; a release built later with another one (the distribution updated `rustc` in between) is refused at signing until the workflow is run again by hand, which takes as long as the first time.
6. Before starting the release run, check the signing account: `AWS_PROFILE=<profile> AWS_REGION=us-east-1 scripts/release/kms_setup.sh --check` only reads, and exits 1 if the release's `sign` job would fail at the OIDC provider, the role or the keys, or would sign with something that was not reviewed ([build](build.md#signing-in-ci-through-aws-kms), #1575). `release-signing-check.yml` tests the same path end to end, but waits for the `release` environment's approval. Sign packages (RPM GPG; provenance attestation planned): only the files the rehearsal's `manifest.json` lists, with those SHA-256 digests (`publish_release.sh` refuses anything else, [build](build.md#publishing-a-release)). Publish. Record in the security changelog.

### Key rotation

If Mozilla rotates the primary release key, update the pinned fingerprint only after confirming it through two independent channels (Mozilla's KEY file plus a Mozilla blog/announcement or keyserver history). Then record it in this file. Until then every tool here refuses the release: a signature that does not verify stops the build and raises an alert.

### Release cadence

Mozilla has shipped a major release every 2 weeks since Firefox 155 (2026-09-01), plus dot releases about weekly: about 4 or 5 full builds a month. It stages each release (the signed `SHA256SUMS` in `archive.mozilla.org/pub/firefox/releases/<version>/`) 8 to 25 hours before publishing it, so a build can be ready before the clock starts. Android uses some dot numbers that desktop skips (158.0.2 was Android only), so the next desktop dot release may skip a number.

### Fast path: from Mozilla's fix to a release built from main

| Step | Tool | What it does |
|---|---|---|
| Detect | [`watch_upstream.py`](../../scripts/release/watch_upstream.py) | Reads product-details (published releases, Release channel only, ESR excluded), probes the archive for the next likely versions (staged), reads the advisories, finds the publication time; with `--verify` checks Mozilla's signature for each newer release and that `engine.json`'s digest is still the signed one |
| Alert (GitHub) | [`upstream_issue.py`](../../scripts/release/upstream_issue.py) in the [`upstream` workflow](../../.github/workflows/upstream.yml) | One issue per newer release, with urgency, target, deadline, signature and advisories; @mentions the maintainer when it opens and on escalations (published, urgency raised, exploited in the wild, target missed, deadline passed, signature failure); closes when `engine.json` reaches the release; if an alert cannot be written, the job fails |
| Alert and pre-check (laptop) | [`autobuild.py`](../../scripts/release/autobuild.py) from the [local timer](../../contrib/systemd/nulavio-upstream.timer) | Desktop notifications; as soon as a release is staged or published, pins it in a separate git worktree and runs `rehearse_release.sh --precheck` there: the `mozconfig.no-lto` variant is built, its Rust library is read for the engine's networking check and the result is written to `browser/build/networking-check.json` ([build](build.md#the-networking-check-on-rust-code)), then the unit and the integration tests run. It makes no package and no manifest: nothing it leaves can be signed. It says READY TO RELEASE once Mozilla has published the release and the signed digest equals the one checked; the worktree's diff (the pin and the record) is the pull request |
| Pin | [`bump_engine.py`](../../scripts/release/bump_engine.py) | Moves `engine.json` to the release with the verified digest; refuses downgrades, ESR, an `engine.json` that pins no Release version, unpublished releases (unless `--allow-staged`) and anything whose signature does not verify; `--check` verifies the pinned digest again |
| Build and test | [`rehearse_release.sh`](../../scripts/release/rehearse_release.sh) | The whole path, timed; ends with `manifest.json` (Firefox version, the digest of the source tree it built, which must be the one Mozilla signed, the signing subkey, base commit, hash of the worktree diff, packages and SBOMs with their SHA-256) |

`scripts/upstream/fetch_firefox_source.py` refuses to download when `engine.json` pins the version with a digest that differs from Mozilla's signed one. It downloads again a cached tarball that is not the signed one. The source tree records the digest it was extracted from (`.nulavio-source-sha256`) and is reused only when that is the digest Mozilla signs now; otherwise it is moved aside to `firefox-<version>.stale-*/`, with anything built in it, and extracted again (a full build). Trees extracted before this check have no marker and are moved aside once. Delete the moved trees yourself.

Detection runs in two places. The local timer is the primary detector: every 30 minutes, no Actions minutes, and the build can start hours before Mozilla publishes. The `upstream` workflow is the backstop for when the laptop is off: it runs at 04:47 UTC (releases staged overnight) and 14:47 UTC (about an hour after Mozilla's usual 12:15–13:55 UTC publication), about 60 Actions minutes a month. GitHub's scheduled runs can be late or skipped, which is why it is not the primary.

The watcher's report (`--json`, schema 2) has, for each newer release: `version`, `phase` (`staged`, `shipped`, or `unconfirmed` when on the archive without a verified signature), `released_at` and `clock_source`, `urgency` and `reasons`, `itw`, `public_exploit`, `platform_notes`, `advisories`, `target` and `target_hours` (24 or 72), `deadline` and `deadline_hours` (72), `target_missed`, `overdue`, and after `--verify` `verified`, `source_sha256` and the signing subkey. Exit status: 0 up to date, staged or within the deadline; 1 overdue; 2 Mozilla's data unavailable (no verdict, never "up to date"); 3 a signature did not verify.

`upstream_issue.py` exits 4 when an alert could not be written: the issues could not be listed while there are newer releases, or an issue could not be opened, reopened or commented on. The job then fails, so GitHub's failure e-mail reaches the maintainer even without the issue. Labels, body rewrites and closing an issue only warn. The verdict step still runs.

What stays manual: reviewing the worktree's diff and landing the bump on `main` by pull request (CI refuses a pin the networking check's record does not name, so the two go together); rebasing a patch that no longer applies; signing with the real key and publishing (they need the key and the host); the security changelog entry; deciding about platform notes; any change to the pinned Mozilla key.

### Responding to an upstream alert

At the start of a session, check [open Firefox alerts](https://github.com/nulavio/nulavio/issues?q=is%3Aissue+is%3Aopen+label%3Aupstream-firefox). An alert marked `target-24h` takes [P0 priority](../process/issues.md#priority). Check for an existing owner and the [local timer](#local-timer-opt-in)'s pre-check before starting a build.

When you take the update, comment on the issue with the start time and the status of the pre-check. If work stalls, record the blocker and who can take the next step. Include these times in the security changelog so the next [review of the engine choice](../adr/0001-engine-selection.md#firefox-release-review-on-2026-12-11) can distinguish time waiting for a response from time spent on the patch stack.

### Local timer (opt-in)

Nothing installs or enables it. Before enabling: a local `main` branch to build from (the timer never fetches or pulls, so only code already in your clone runs), the Google Safe Browsing key at `~/.config/nulavio-build/google-safebrowsing.key` (mode 600, as for `build_nulavio.sh`), about 30 GiB free under `~/.cache/nulavio-build`, and a file `~/.config/nulavio-build/autobuild.env` with one line, `NULAVIO_REPO=/path/to/your/clone`. Then, from the clone:

```sh
install -Dm644 contrib/systemd/nulavio-upstream.service contrib/systemd/nulavio-upstream.timer -t ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now nulavio-upstream.timer
```

Check it with `systemctl --user list-timers nulavio-upstream.timer` and `journalctl --user -u nulavio-upstream`; stop it with `systemctl --user disable --now nulavio-upstream.timer`. For alerts without builds, add `--no-build` to `ExecStart` (`systemctl --user edit --full nulavio-upstream.service`).

Each run takes a lock, so runs never overlap. It builds only a release whose signature verified, and checks it again in the worktree. It refuses to start a build on battery, with less than 30 GiB free, without the Safe Browsing key (a development override is ignored), or while another build or rehearsal runs (they share the source tree), and it inhibits sleep while it builds (about 70 minutes and 22 GB per release). It never commits, pushes, signs or publishes. A failed build is not retried until you run `autobuild.py --retry` or Mozilla's digest changes. `autobuild.py --prune` removes its own worktrees and outputs for releases older than the pinned one; the source trees in `~/.cache/nulavio-build/firefox-<version>` (about 19 GB each) are left to you, as are the stale trees moved aside when a tree was not extracted from the tarball Mozilla signs now.

### Automatic updates on a package install (#241)

The browser cannot update itself (`--disable-updater`): the RPM and the .deb packages carry the system's own way, off until the person turns it on.

- `nulavio-update.timer` runs at midnight and noon, within an hour of random delay; a time missed while the computer was off or asleep runs when it is back (`Persistent=true`). It starts `nulavio-update.service`, which runs `/usr/libexec/nulavio/update-nulavio` as root:
  - with dnf, `dnf -y --refresh --setopt=nulavio.gpgkey=file:///usr/share/nulavio/nulavio-packages.asc upgrade --from-repo=nulavio nulavio`: the package comes only from Nulavio's repository, and what it needs from the system's. The repository must have the id `nulavio`, as the download page's `nulavio.repo` gives it; under another id each run fails (exit 2) and says so in the journal;
  - dnf imports signing keys only from the key the RPM installed (`/usr/share/nulavio/nulavio-packages.asc`, a copy of `site/keys/nulavio-packages.asc`), never from the `gpgkey` address of the repository file: with `-y` and nobody to read a prompt, it would import whatever key is served there. A new release key reaches the automatic updates through a release signed with the current key that carries both, or when the administrator accepts it in a manual `dnf upgrade` (the package then brings it). Until then each run fails and says so in the journal; without the key file it fails too (`scripts/release/test_update_key.sh`);
  - with APT, a refresh of Nulavio's own source list (`/etc/apt/sources.list.d/nulavio.sources`), then `apt-get install --no-remove --only-upgrade nulavio`. The refresh runs with `APT::Update::Error-Mode=any`: when Nulavio's index cannot be fetched, the run fails and says so in the journal instead of installing from the lists APT had before and reporting success (#713; `scripts/release/updates_probe.sh` checks it in the .deb check). APT has no way to take a package from one source only, so the highest `nulavio` among the system's sources wins, as in a manual `apt upgrade` (R83). It never removes another package to make room.
  - Only `nulavio` is updated, with the package manager's own signature checks. A package on hold is left alone.
- Both units require `/etc/nulavio/automatic-updates`. The package enables the timer with its own `timers.target.wants` link, so no script runs at install and removal takes the units away; without the file the timer and the service do nothing.
- `/usr/libexec/nulavio/automatic-updates on|off` creates or removes that file, then starts or stops the timer. Turned on, the first update runs at the next midnight or noon (or at once, when one was missed while it was off). The polkit action `net.nulavio.automatic-updates` runs it after the administrator's password, every time. The browser offers it in its first run and in Settings, and reads the state from the file (a separate change).
- By hand: `sudo /usr/libexec/nulavio/automatic-updates on` (or `off`); `systemctl list-timers nulavio-update.timer` and `journalctl -u nulavio-update` show what ran. `systemctl disable` cannot remove a link the package ships; the helper's `off`, or `systemctl mask nulavio-update.timer`, is the way to stop it.
- Removing the package leaves the empty file `/etc/nulavio/automatic-updates`: installed again, Nulavio would update itself again without asking. The download pages' removal steps delete it. systemd also keeps the timer's last run in `/var/lib/systemd/timers/stamp-nulavio-update.timer`; `systemctl clean --what=state nulavio-update.timer` before removing the package deletes it, and it is harmless otherwise.

### Measured

`rehearse_release.sh <version>` was first run in full on 2026-10-27 (Firefox 158.0.1, incremental build): **14 minutes**, every step passed ([report](../research/evidence/release-rehearsal-2026-10-27.md)). The first urgent release, Firefox 159.0 (2026-10-27), had its packages ready to sign 12.8 hours after Mozilla's release, inside the 24-hour target, with one interruption and one test fix on the way ([report](../research/evidence/release-rehearsal-2026-10-28.md)). For a new Firefox release the build is a full one (about 52 minutes measured), so about 70 minutes from the start to checked packages. Those figures are of the time this tool made the packages itself. Since #430 it pre-checks instead: with a pre-check from the staged release, the pin and the networking check's record are ready for a pull request before Mozilla publishes, and the packages are then built from `main` by `release.yml` (about an hour on the build machine, 59 minutes for 160.0-0.6), signed after the maintainer's approval. The first end-to-end pre-check on the build laptop (2026-11-17, Firefox 160.0, incremental build) ran for 1 hour 2 minutes, 55 of them the integration suite, and did not finish: one integration test of another change failed, so the pre-check stopped there, as it should, and its last step (the result file) has not yet run outside its unit test. The figure is of a run that got that far, not of a green one.

[Security changelog](../security/changelog.md): one entry per published build, with the hours from Mozilla's release to "ready to sign" and to "published".

### Next steps (not adopted yet)

- Patch stack pre-check against the `FIREFOX_<version>_BUILD<n>` tag of Mozilla's GitHub mirror, days before a major: an early warning that a rebase is needed. Indicative only; builds keep using the signed tarball.
- `sccache` for dot releases (estimated 52 to 15–25 minutes, not measured yet).
- The `upstream` job on the 1-vCPU `ubuntu-slim` runner, once the billing shows it costs less.
- CISA's Known Exploited Vulnerabilities catalogue as a second "exploited in the wild" signal.

Not adopted: building Firefox on GitHub-hosted runners (2 vCPU and 14 GB of disk against a 22 GB build, near the 6-hour limit, half the monthly minutes), a self-hosted runner on the laptop (it would run jobs defined by any commit), bump pull requests from Actions (the repository does not let Actions create pull requests, and the work goes straight to `main`), and hourly polling in Actions (about a third of the monthly minutes for what the local timer does for free).

## Base branch choice (decided 2026-11-14)

Follow **Release**, even when the non-branding patch stack passes about 10 patches: decided by the maintainer on 2026-11-14 ([ADR 0001](../adr/0001-engine-selection.md#open-items), open item 2), because coding agents now do most of the rebasing. The earlier recommendation re-evaluated ESR at that count or when a rebase took more than one working day. What limits the stack now is time: every engine update still meets the targets above (the 24-hour target for urgent releases, the 72-hour deadline), build and tests included. ADR 0001 is reopened by its reversal criterion 2: two consecutive critical or high security releases that miss the 72-hour deadline because of fork or rebase cost.
