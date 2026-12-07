<p align="center">
  <a href="https://nulavio.net/en/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/brand/assets/logo/nulavio-lockup-horizontal-on-dark.svg">
      <img src="docs/brand/assets/logo/nulavio-lockup-horizontal.svg" alt="Nulavio" width="238">
    </picture>
  </a>
</p>

<p align="center"><strong>The Linux browser that comes protected.</strong></p>

<p align="center">
  <a href="https://github.com/nulavio/nulavio/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/nulavio/nulavio/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="LICENSE"><img alt="License: MPL-2.0" src="https://img.shields.io/badge/license-MPL--2.0-0F7A68"></a>
  <img alt="Platform: Linux" src="https://img.shields.io/badge/platform-Linux-0B1623">
  <img alt="Engine: Firefox 160" src="https://img.shields.io/badge/engine-Firefox%20160-0F7A68">
  <a href="https://github.com/nulavio/nulavio/releases/latest"><img alt="Release: alpha" src="https://img.shields.io/github/v/release/nulavio/nulavio?include_prereleases&label=alpha&color=B45309"></a>
  <a href="https://scorecard.dev/viewer/?uri=github.com/nulavio/nulavio"><img alt="OpenSSF Scorecard" src="https://api.scorecard.dev/projects/github.com/nulavio/nulavio/badge"></a>
  <a href="https://www.bestpractices.dev/projects/16551"><img alt="OpenSSF Best Practices" src="https://www.bestpractices.dev/projects/16551/badge"></a>
</p>

<p align="center">
  <a href="https://nulavio.net/en/">Website</a> ·
  <a href="#install">Install</a> ·
  <a href="#build-from-source">Build from source</a> ·
  <a href="#documentation">Documentation</a> ·
  <a href="https://github.com/nulavio/nulavio/discussions">Discussions</a> ·
  <a href="SECURITY.md">Security</a> ·
  <a href="README.pt-BR.md">Português</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="site/assets/shots/window-en-US-dark.webp">
    <img src="site/assets/shots/window-en-US-light.webp" alt="The Nulavio window: the identity band names the profile, the vertical tab list on the left, the new tab with the protections of this profile" width="860">
  </picture>
</p>

Nulavio is an open-source desktop browser for Linux, built from Mozilla's signature-verified Firefox source. The engine’s Strict tracking protection is active from the first launch. uBlock Origin installs itself and adds ad and tracker filtering once its lists are loaded. Nulavio keeps each part of your life in its own profile and encrypts the profiles you protect. There is no telemetry and no Nulavio account, and on its own the browser contacts no Nulavio server.

## Highlights

- **Protected before the first click.** uBlock Origin with cookie, newsletter and notification notices hidden, Enhanced Tracking Protection in Strict mode, HTTPS-Only, Global Privacy Control and Google Safe Browsing are on in a new profile. Canvas and WebGL readings differ from site to site, and pages cannot see your extra fonts or your graphics card ([what a page can read](docs/research/fingerprinting.md)).
- **One profile for each part of your life.** Personal, work, banking and research profiles, each in its own browser instance with its own cookies, logins and extensions. Links from other apps and addresses you type open in the profile your rules say.
- **Profiles encrypted on disk, and you hold the key.** A protected profile opens with its password, a recovery code or your desktop login. There is no master key, not even for Nulavio ([ADR 0006](docs/adr/0006-nulavio-vault.md)).
- **You hear about changes made from outside.** Nulavio Guard compares each start with the last one: extensions, certificate authorities, security modules, protective settings, `user.js`. You keep each change, or undo it where Guard can; for `user.js` it shows you the file to fix.
- **AI that goes only as far as you let it.** Connect Claude Code, Codex or any MCP client. By default each one works in an AI Workspace, a profile of its own, away from your logins; it reaches one of your profiles only if you give it that profile. You grant its permissions, can review its activity log and can use the emergency stop ([ADR 0007](docs/adr/0007-ai-bridge.md)).
- **Also built in:** your password manager (Proton Pass, Bitwarden, KeePassXC or the browser's own), search suggestions only from the engines you allow, your choice of DNS, downloads that never start a program from the browser, links that open a page at a highlighted passage (with a clean version that drops tracking parameters; not in PDFs), split view (two tabs side by side, from the tab's menu; the address bar names the focused side's site), tab groups (named and coloured, never in the colours Nulavio keeps for its alerts; restored with the session), KDE Plasma and desktop portal integration, English and Portuguese.

## Status

**Alpha.** The public alpha, now <!--release-->[v161.0.1-0.1](https://github.com/nulavio/nulavio/releases/tag/v161.0.1-0.1)<!--/release-->, is out for **Fedora** and **Ubuntu**, through signed dnf and APT repositories. A profile can be unlocked with a phone through the Nulavio Companion app for Android, which comes with each release (it is not on F-Droid yet); a FIDO2 security key comes after 1.0 and is shown as "not available yet" in the browser. The [release criteria](docs/product/release-criteria.md) list what is done and what is left, and the [roadmap](docs/product/roadmap.md) the phases.

Nulavio follows Firefox's release channel and aims to ship each Firefox security release within 24 hours, 72 at most ([update policy](docs/architecture/update-policy.md)).

## Install

On Fedora 44 or later, x86_64:

```sh
sudo dnf config-manager addrepo --from-repofile=https://nulavio.net/rpm/nulavio.repo
sudo dnf install nulavio
```

On Ubuntu 24.04 or later, x86_64. Paste the whole block into bash, Ubuntu's default shell; in another shell, such as fish, run `bash` first:

```sh
(d=$(mktemp -d -p /tmp) && trap 'rm -rf -- "$d"' EXIT && cd -- "$d" &&
  curl -q -fsSLO --proto '=https' https://nulavio.net/apt/nulavio.sources &&
  echo 'f77857a1515bcf9cb07a5e213f0525e36784e1d47bafb700f9d3e158fc537745  nulavio.sources' | sha256sum --check &&
  sudo install -m 0644 nulavio.sources /etc/apt/sources.list.d/ &&
  { sudo apt-get update || true; } &&
  sudo apt-get -o Dir::Etc::sourcelist=/etc/apt/sources.list.d/nulavio.sources -o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=0 -o APT::Update::Error-Mode=any update &&
  sudo apt install nulavio)
```

The steps run in a subshell, so your terminal stays where it was. They run in a new folder only your account can open, made in `/tmp` whatever `TMPDIR` says (`mktemp -d -p /tmp`; they stop if it cannot be made), so no other account can swap the file between the check and the install: a `TMPDIR` other accounts can write without the sticky bit, or a relative one that `cd` would look up in `CDPATH`, could let one. The folder is removed when the steps end, whether they finish or stop (the `trap`). `curl -q` leaves out your curl settings (`~/.curlrc`), so one such as `output-dir` cannot send the file elsewhere. `sha256sum --check` stops them unless the file has exactly that SHA-256. The first `apt-get update` then refreshes every repository, so that apt knows the packages Nulavio needs and recommends as they are now (gocryptfs for encrypted profiles, the system's codec library for media): from lists that are out of date, apt may not find or download one of them, and it leaves out without an error a recommended package they do not name. `|| true` lets the steps go on when a repository fails, such as another one whose signing key expired; apt still prints which one failed. The second `apt-get update` refreshes Nulavio's repository only, and strictly: `sourcelist` names its file and `sourceparts=-` leaves the others out, `List-Cleanup=0` keeps the lists the first one fetched for the others, and `Error-Mode=any` stops the steps when Nulavio's index cannot be fetched, instead of installing from the list apt had before. The file carries the public key named just below, and apt accepts from Nulavio's repository only what that key signed; like any apt source, though, another repository you added that offers a newer `nulavio` would win ([R83](docs/security/residual-risks.md)).

Packages and the repository metadata are signed with the OpenPGP key `298A 9093 BAAB B26F 79BB  29F4 BF47 E5FA 9EDB 8DB1` ([public key](https://nulavio.net/keys/nulavio-packages.asc)). Every [release](https://github.com/nulavio/nulavio/releases) comes with a CycloneDX SBOM and a signed `SHA256SUMS`. Other systems: [join the waitlist](https://nulavio.net/en/) and you get an e-mail when yours is supported.

## Build from source

Requirements: Linux x86_64, about 25 GB of disk, and a [Google Safe Browsing API key](docs/architecture/build.md#google-safe-browsing-key) in `~/.config/nulavio-build/google-safebrowsing.key`. The source download, its signature check, the branding and the patches run on the host before the container starts, so the host needs Python 3.11 or later, `git`, GnuPG, `tar`, ImageMagick 7 with SVG support (librsvg) and rootless Podman. On Fedora:

```sh
sudo dnf install python3 git-core gnupg2 tar ImageMagick librsvg2 podman
```

The build itself runs in a disposable container limited to 16 GiB of memory and two processors; on the reference laptop a full release build takes about 2 h 20 min.

```sh
git clone https://github.com/nulavio/nulavio.git && cd nulavio
scripts/build/build_nulavio.sh 161.0.1
```

The script checks Mozilla's signed checksums before it builds anything, applies the [patch stack](browser/patches/series), and writes `nulavio-161.0.1.en-US.linux-x86_64.tar.xz`. Packaging, signing and the release rehearsal are described in [build](docs/architecture/build.md) and the [update policy](docs/architecture/update-policy.md).

### If you used the preview

The preview, which ran Nulavio's profile on your distribution's Firefox (`bin/nulavio setup` and `run`), is no longer offered: install the [package](#install) instead. `bin/nulavio setup` and `run` now refuse an engine that is not the Nulavio build. Nothing is deleted: the preview's profiles stay in `~/.local/share/nulavio/profiles/`, and the packaged browser does not open them (its own profiles are in `~/.config/nulavio/nulavio`). To bring a profile's bookmarks and saved passwords along:

1. Find the profile's folder: `bin/nulavio profile path default` prints it (another profile's name instead of `default`; it differs from the path below if you set `XDG_DATA_HOME` or `NULAVIO_HOME`).
2. Open the preview profile in the distribution's Firefox, with that Firefox closed: `firefox --new-instance --profile ~/.local/share/nulavio/profiles/default` (another profile's name instead of `default`). An encrypted profile (`nulavio vault`) is unlocked first with `bin/nulavio vault unlock default`, and locked again afterwards with `bin/nulavio vault lock default`.
3. Bookmarks: Bookmarks → Manage Bookmarks → Import and Backup → Export Bookmarks to HTML. Passwords: Passwords (`about:logins`) → ⋯ → Export Passwords. That file is not encrypted: keep it out of shared folders.
4. In Nulavio: Bookmarks → Manage Bookmarks → Import and Backup → Import Bookmarks from HTML; Passwords → ⋯ → Import from a File. Then delete the exported password file.

A password manager's extension (Proton Pass, Bitwarden, KeePassXC) keeps its vault in its own account or database: sign in again in Nulavio, nothing to export. If you ran `bin/nulavio desktop install`, its menu entry starts the preview, which now refuses to open, and the command is gone (#465): delete `~/.local/share/applications/nulavio-preview.desktop` and the `nulavio-preview.png` and `nulavio-preview.svg` icons under `~/.local/share/icons/hicolor/` (under `$XDG_DATA_HOME` instead of `~/.local/share` if you had set it). When you no longer need the preview's profiles, delete `~/.local/share/nulavio/profiles/`.

## Tests

```sh
python3 -I tests/run.py unit          # no engine, no network
python3 -I tests/run.py integration   # the real engine, headless
```

The integration suite drives the real browser through Marionette; the tests that need the network, a phone or a visible window run on request.

## Documentation

| Area | Where |
|---|---|
| Decisions | [ADRs](docs/adr/): engine, search, profiles and routing, Connect, phone unlock, Vault, AI Bridge |
| Product | [vision](docs/product/vision.md) · [requirements](docs/product/requirements.md) · [roadmap](docs/product/roadmap.md) · [release criteria](docs/product/release-criteria.md) |
| Architecture | [overview](docs/architecture/overview.md) · [build](docs/architecture/build.md) · [update policy](docs/architecture/update-policy.md) · [trust boundaries](docs/architecture/trust-boundaries.md) · [performance](docs/architecture/performance.md) |
| Security | [threat model](docs/security/threat-model.md) · [hardening](docs/security/hardening.md) · [what a new profile contacts](docs/security/new-profile-connections.md) · [residual risks](docs/security/residual-risks.md) · [assurance case](docs/security/assurance-case.md) · [changelog](docs/security/changelog.md) |
| Design | [design system](docs/design/design-system.md) · [UX principles](docs/design/ux-principles.md) · [accessibility](docs/design/accessibility.md) |
| Process | [contributing](CONTRIBUTING.md) · [pull requests](docs/process/pull-requests.md) · [governance](GOVERNANCE.md) · [code of conduct](CODE_OF_CONDUCT.md) · [release notes](CHANGELOG.md) |

## Security

Report a vulnerability through GitHub's [private vulnerability reporting](https://github.com/nulavio/nulavio/security/advisories/new) or to **security@nulavio.net**. [SECURITY.md](SECURITY.md) says what is in scope and how reports are handled. Firefox engine bugs go to Mozilla.

A browser cannot protect you from malware that already runs as your user or as root. Nulavio reduces what is exposed and reports some tampering; it does not make a computer "infostealer-proof". The [residual risks](docs/security/residual-risks.md) say what each protection does not do.

## Contributing

Read [CONTRIBUTING.md](CONTRIBUTING.md). In short: conventional commits signed off (`git commit -s`), one change per pull request, and a description that says how it was verified and what was not. Changes reach `main` only through a pull request with green CI.

## Supporters

- **[LESIS](https://lesis.lat)** gives Nulavio free use of its vulnerability platform for automated code and security scans on this repository. Findings go through the [security process](SECURITY.md).
- **[CodeRabbit](https://coderabbit.ai)** provides free open-source automated pull request reviews (advisory; see [pull requests](docs/process/pull-requests.md)).

## License and trademarks

Code under the [Mozilla Public License 2.0](LICENSE); brand assets and trademark terms in [LICENSES.md](LICENSES.md). Nulavio is not affiliated with Mozilla; Firefox is a trademark of the Mozilla Foundation.
