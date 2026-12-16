# Review rules

Rules for every reviewer of a Nulavio pull request: the AI review in CI (`.github/ai-review/instructions.md` adds its role, trust rules and output format to these), [OpenCodeReview](https://github.com/BridgLabs/opencodereview), which reads this file by its name, and a person or agent doing the [second review](docs/process/pull-requests.md#review-and-merging). Every reviewer reads it from the base branch, never from the pull request (`git show origin/main:REVIEW.md` for a person or agent working in the pull request's checkout), so a pull request cannot change the rules it is reviewed by. Change `REVIEW.md` in a pull request of its own, which gets a second, independent review.

Nulavio is a Linux browser built from Firefox source ("Track B", patch stack in `browser/patches`), a standard-library-only Python launcher (`launcher/`), a built-in WebExtension "Shell" (`browser/shell/`), an Android Companion (`android/`) and build and release scripts (`scripts/`, `.github/workflows/`). [AGENTS.md](AGENTS.md) holds the project rules; CI already runs ruff, the unit tests, SHA-pin and permission checks and gitleaks, so do not report what they catch, unless the change weakens those checks themselves (I12).

Security is reviewed on every change, not only in files with security in their name: workflows, release scripts, the Shell, and the docs that describe a trust boundary are all in scope. The threat models are in `docs/security/` and the trust boundaries in `docs/architecture/trust-boundaries.md`. A change that moves a secret, a permission or an approval across one of those boundaries, or lets a job or a person reach it with fewer checks than before, is a security finding until the code and the docs show it is not.

## Security invariants

Cite the ID in every security finding. A break of one of these is a finding even when nothing fails at run time.

**I1-protections.** Never disable or weaken a protection, not temporarily and not in CI or tests: the content sandbox (seccomp-bpf, user namespaces, sandbox levels), Fission, TLS and certificate checks, HTTPS-Only, extension signatures, Safe Browsing (Track B needs its key), Remote Settings (OneCRL, CRLite, add-on blocklist), extension and engine security updates, downgrade protection (keep `MOZ_ALLOW_DOWNGRADE` stripped from every environment built by `launch_env()`). Flag:
- environment variables `MOZ_*SANDBOX*`, `MOZ_MARIONETTE*`, `MOZ_REMOTE*`;
- prefs `security.sandbox.*`, `xpinstall.signatures.required`, `browser.safebrowsing.*`, `services.settings.*`, `app.update.*`, `devtools.chrome.enabled` or `devtools.debugger.remote-enabled` set to true, `devtools.selfxss.count` other than 0;
- the launcher forwarding remote-control flags or non-http(s)/file URLs;
- `browser/config/guard-rules.json` loosened;
- `browser/config/prefs/baseline.js` prefs without `@mode`, `@category`, `@why` and `@tradeoff`.

The documented test-only exceptions must stay test-only:
- Marionette on throwaway profiles;
- Docker `seccomp=unconfined`, so the browser's own sandbox can run;
- an integration test whose subject is what the browser says of a protection that is off (the Guard's finding, the welcome's warning) writes that one pref in its throwaway profile. So does the site's capture of the Guard's finding (`scripts/site/capture_site.py` `scene_guard`, run through `tests/integration/capture_site_shots.py`): its picture is that finding, in a throwaway profile (#908). `tests/unit/test_integration_hygiene.py` names each such test or scene (`SHOWN_OFF`) and fails on any other line of the tests or of `scripts/site/` that names one of those prefs other than to read it (clearing one counts as writing it). The check goes by the pref's name as written, so a name put together at run time is still for the reviewer to see. A new name in that list needs the same reason; a protection switched off to get a page loaded or a step done is still a finding (use a per-site exception, as `test_content_filter` does).

**I2-no-telemetry.** No telemetry and no remote service operated by Nulavio:
- nothing sends history, URLs, typed text, credentials or fingerprints;
- crash reports are never submitted automatically;
- remote search suggestions stay off by default and need per-provider consent at the single fetch point (patch 0004);
- no new endpoints, analytics, remote scripts or remote fonts in the start page, the Shell or `site/`.

**I3-secrets.** Secrets travel only on stdin or in 0600 files: never in argv, child environments, logs, URLs, the clipboard or fixtures (`secret-tool` and gocryptfs read stdin; `vault api` takes JSON on stdin; `--password-stdin`). Logs stay redacted. CI never holds signing keys.

**I4-subprocess.** Processes are started with argument lists: no `shell=True`, `os.system`, `os.popen`, interpolated `sh -c`, `eval` or `curl | sh`. Python helpers run with `-I`. JavaScript uses argv arrays. Shell scripts quote every expansion and stay shellcheck-clean.

**I5-supply-chain.** Every external input is pinned by version AND hash or signature, and verified before use:
- GitHub Actions by 40-hex commit SHA; workflows use least-privilege `permissions:` and `persist-credentials: false`;
- no untrusted `${{ }}` (pull request fields, model output, step or job outputs) inside `run:`; no `pull_request_target` workflow that checks out pull request code without a separate `path:` or runs it;
- pip with `--require-hashes`; the Gradle wrapper checksum and `verification-metadata.xml`, with a reason for every new entry;
- extension XPIs by the lock (`browser/distribution/extensions.lock.json`), with permission changes reviewed. Every address in the lock is on `addons.mozilla.org`, and the Nulavio build installs only files Mozilla signed (`MOZ_REQUIRE_SIGNING`); with another engine, the launcher's Guard flags `xpinstall.signatures.required` turned off. The pin governs the first install; later versions come through the engine's signed updates. Each path checks:
  - the launcher (`extensions.py`): the SHA-256, the size and the host allow-list, redirects included;
  - the Nulavio build's uBlock Origin policy (engine patch 0017): the SHA-256 and the version (`install_hash`, `install_version`), and the add-on ID;
  - the Shell's password-provider install (`NulavioPasswords.sys.mjs`): the SHA-256, the version and the add-on ID, which the engine checks before the install;
  - language packs are not downloaded: the launcher copies the engine's own into the profile;
- Firefox source through `scripts/upstream/verify_firefox_release.py` against the pinned key 14F2 6682 D091 6CDD 81E3 7B6D 61B7 B526 D98F 0353 (a change of key needs two independent channels);
- base images and downloads checksummed;
- no new git submodules, and no `.gitmodules` change;
- the launcher stays standard-library only; a new runtime dependency needs an ADR.

**I6-patch-policy.**
- Prefer prefs, policies, branding or built-in add-ons over patches.
- Every patch has `Owner:` and `Upstream:` headers, is listed in `browser/patches/series` and applies idempotently. A new patch comes with a test of what it changes. The number of patches is not capped (ADR 0001, decided 2026-11-14).
- No patch weakens a protection; no `MOZILLA_OFFICIAL`; no Mozilla or third-party trademarks.

**I7-ai-bridge.** AI Bridge least privilege:
- grants come only from the user's registry, re-read on every call; no tool reads or edits policy;
- page content is marked untrusted and never reaches the policy decision;
- the registry keeps and compares only a token's SHA-256; Nulavio writes the token itself in clear only to the agent's key file (`tokens/<agent>.token`, 0600), never to the registry, an agent's configuration, a command line or a log;
- addresses are classified before navigation (localhost, private, link-local and `.local` need `local_resources`);
- `execute_js`, `cookies_storage` and raw debugging stay blocked unless granted;
- one workspace per agent, the user's extensions never loaded there, `remote.prefs.recommended=false`;
- locked profiles are refused (a permission is never a key);
- the audit keeps metadata only;
- requests are never shown or answerable inside an AI Workspace; BiDi is loopback-only with Origin and Host checks.

**I8-vault-crypto.** Cryptography only through libsodium (`launcher/nulavio_launcher/vault/sodium.py`), Tink and Bouncy Castle (`android/nv1`) and gocryptfs `-xchacha`. No custom primitives, KDFs, MACs, random number generators or password storage. Check:
- fresh 24-byte nonces; associated data covering the header;
- constant-time comparison; secrets wiped;
- Argon2id parameters bounded when read from disk;
- the data key never in clear on disk, in logs or on the clipboard;
- canonical JSON identical in Python and Java;
- the `vault-v1` fixtures and `nv1-vectors` still open;
- format and protocol changes versioned;
- a locked mount point stays 0500.

**I9-files-launcher.** Directories 0700 and files 0600; atomic writes; symlinks and paths owned by others refused; umask 077; profiles under XDG, never `~/.mozilla`; the launcher never forwards arbitrary engine flags.

**I10-shell-ui.** Shell modules validate every input; `parent.js` stays thin and schema-checked; no `innerHTML` or `eval` with untrusted data; theme CSS has no security-UI selectors, no `!important` and no literal colours.

**I11-honest-docs.** Implemented, prototype and planned are kept separate; never claim "100%", immunity or "infostealer-proof"; a new trust boundary adds a row to `docs/architecture/trust-boundaries.md` and a threat-model scenario; behaviour changes update `docs/security/residual-risks.md` and the security changelog.

**I12-tests-ci.** Tests and CI are not weakened to pass: no new skips, no broader allow-lists (`EXECUTABLES`, secret patterns, SHA-pin and permission checks), no relaxed assertions, no dropped `NULAVIO_REQUIRE_SODIUM` or `NULAVIO_REQUIRE_GOCRYPTFS`. The AI review itself never becomes a required check. Changes to `.github/workflows/ai-review.yml`, `.github/ai-review/`, `REVIEW.md`, `scripts/ci/` or `scripts/review/` change the AI reviewer and how its comment is posted: flag any loosening (more tools, write permissions or secrets in the review job, pull request code checked out without a separate `path:` or run, fork or `synchronize` triggers, weaker validation or sanitising of the model's output).

Use `other` only for a concrete security defect that fits none of these.

## Severity of security findings

- critical: cross-boundary or remote compromise, or an invariant broken in shipped code.
- high: an invariant broken with a plausible path to users.
- medium: weakened defence in depth, or missing verification on a security path.
- low: an evidenced hardening suggestion.
