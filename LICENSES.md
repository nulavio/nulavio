# Licences and third-party components

## Nulavio's own material

| Material | Licence | Notes |
|---|---|---|
| Source code (launcher, scripts, tests, configuration, start page, mockups) | **MPL-2.0** ([LICENSE](LICENSE)) | Matches Gecko's licence, so Track B patches can be shared with upstream |
| Documentation (`docs/`, `*.md`) | **CC BY 4.0** | Attribution: "Nulavio contributors" |
| Brand assets (`docs/brand/assets/`: name, symbol, wordmark, icons) | **All rights reserved; trademark rules apply** | The SVG/PNG files are in the repo so the project can be built and documented. Use to refer to Nulavio is allowed under [guidelines](docs/brand/guidelines.md). Use in other products or modified builds is not allowed |

"Nulavio" and the Nulavio brand assets are marks of the Nulavio project ([guidelines](docs/brand/guidelines.md)).

## Third-party components

Nothing below is **redistributed** by the Track A preview. Nulavio downloads pinned files from their official source, or uses software installed by the user's distribution. One data file is the exception: uBlock Origin's list registry, in the row below it.

| Component | Version | Licence | How Nulavio uses it |
|---|---|---|---|
| Mozilla Firefox (Gecko) | ≥ 140 (tested 158.0.1) | MPL-2.0; Firefox name and logo are Mozilla trademarks | Executes the distribution package unmodified. **Not redistributed; no Mozilla marks in Nulavio assets.** A modified build (Track B) must carry no Mozilla marks ([distribution policy](https://www.mozilla.org/en-US/foundation/trademarks/distribution-policy/)) |
| Firefox language packs | match engine | MPL-2.0 | Copied from the distribution package into the user's profile |
| uBlock Origin | 1.77.4 | GPL-3.0-only | Downloaded from AMO on user setup, SHA-256 pinned |
| uBlock Origin's list registry (`assets/assets.json`) | 1.77.4 | GPL-3.0-only (Raymond Hill and contributors) | **Redistributed.** Copied unchanged into `browser/distribution/ublock-origin/` with uBlock Origin's `LICENSE.txt`. A build's `distribution/policies.json` carries it with one change, `"off": false` on the lists of `browser/distribution/content-filter.json`, and `distribution/uBlock-Origin-LICENSE.txt` goes with it, beside `distribution/uBlock-Origin-NOTICE.txt`, which says that the copy is modified, by whom, when and how. The packages' own licence fields name both licences for that reason: the RPM's `License:`, the Flatpak's `project_license`, and the note at the top of the .deb's `copyright`. A data file read by uBlock Origin, not linked with Nulavio's code |
| Proton Pass extension | 1.44.0 | GPL-3.0-only | Downloaded on explicit request |
| KeePassXC-Browser | 1.10.4.1 | GPL-3.0-only | Downloaded on explicit request |
| Bitwarden extension | 2026.11.0 | Not declared on AMO. The upstream repo mixes GPL-3.0 and the Bitwarden License | Downloaded on explicit request; **must not be bundled** until clarified |
| 1Password extension | 8.12.46.29 | Proprietary (AMO: All Rights Reserved) | Downloaded from AMO on explicit request; **must not be bundled** |
| Inter (font) | 4.1 | SIL OFL 1.1 (© The Inter Project Authors) | **Served by nulavio.net only, not in any package.** `site/assets/fonts/InterVariable.ttf`, the file of Fedora's signed `rsms-inter-vf-fonts-4.1-3.fc44` package, unmodified, with its licence beside it (`site/assets/fonts/OFL.txt`); the landing loads it from the site's own origin. The browser and its pages do not bundle it and use the system's fonts |
| JetBrains Mono, Noto Sans (fonts) | — | SIL OFL 1.1 | Referenced by CSS only; **not bundled** (system fonts are used if absent) |
| PrivacyTests.org's fingerprinting probe pages | commit `5e675fa8` (2026-11-16) | MIT (Arthur Edelstein and contributors) | **In the source repository only, not in any package.** Copied unchanged into `tests/fixtures/privacytests/` with their `LICENSE`; the integration tests load them from this machine ([#79](https://github.com/nulavio/nulavio/issues/79)) |
| ruff (dev tool) | 0.17.2 | MIT | Lint/format in development and CI only; hash-pinned |
| actionlint, gitleaks, zizmor (dev tools) | 1.7.12, 8.30.1, 1.31.1 | MIT | Security scanners in development and CI only; version and SHA-256 pinned ([code scanning](docs/security/code-scanning.md)) |
| Opengrep (dev tool) | 1.32.0 | LGPL-2.1 | Runs Nulavio's own rules in development and CI only; version and SHA-256 pinned |
| ShellCheck (dev tool) | 0.11.0 | GPL-3.0 | Shell script checks in development and CI only, run as a separate program; version and SHA-256 pinned |

## SBOM

`python3 -I scripts/release/sbom.py --committed > sbom/nulavio-preview.cdx.json` (CycloneDX 1.6). CI regenerates it on every run, without `--committed`, and attaches it as a build artifact that names the git revision it was made from. The committed copy names no revision and takes its serial from its own content: the change that regenerates it is a branch commit, which a squash merge leaves out of `main` (#920). It has to be what the generator writes from the current inputs, and to name the extensions of `browser/distribution/extensions.lock.json` with their versions, as does the table above: `tests/unit/test_sbom.py` fails when either differs.

The Companion app has its own: `scripts/release/sbom.py --companion` lists every library of its release build, from the lock of its release classpath (`android/app/gradle.lockfile`), each with its Maven purl and the SHA-256 Gradle verifies. With `--gradle-dependencies <report>` it also records the dependency graph as Gradle resolved it ([build](docs/architecture/build.md#packages-s18)).
