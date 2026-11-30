# site/: nulavio.net

Read the root [AGENTS.md](../AGENTS.md) first; its rules apply here and are not repeated.

## What is here

Static pages in Portuguese and English: the landing (`index.html`, `en/index.html`), which presents Nulavio as it is meant to ship; the engineering document (`engenharia/`, `en/engineering/`), which says what is ready today; the download pages, built from `packaging/release.json`; the waitlist pages and their worker (`_worker.js`, `_routes.json`); the dnf and APT files and the public keys (`rpm/`, `apt/`, `keys/`); the headers (`_headers`); the captures of the real window (`assets/shots/`) and the recorded scenes (`assets/clips/`), each with a `manifest.json` that the build reads; the brand's face for the landing (`assets/fonts/`, Inter with its licence).

## Rules that apply here

- Static pages (I2): no JavaScript in them, no third-party resource, no cookie; security headers in `_headers`.
- The landing is short and carries no technical data (the maintainer's decisions of 2026-11-28 and 2026-11-30, #173): no commit, build, hash, loopback address or version on it, in text, alt text or pictures. It shows only real captures, each one unaltered rectangle of a screenshot, never enlarged, never a rebuilt window; nothing it draws is styled as the browser's band or chrome (`--nv-color-band-*`, `-chrome-*`, `-control-selected-*`, `-fullscreen-*`, `-group-*` stay out of `landing.css`). Where the captures come from is said once, on the engineering pages (`#captures`), which the landing's footer links to; the full comparison is there too (`#comparison`). Its record, with the lines of copy that are new (approved under the maintainer's word of 2026-11-30), is [docs/design/site-landing-adiante.md](../docs/design/site-landing-adiante.md).
- Motion and media: CSS only, and every animation inside `prefers-reduced-motion: no-preference`. The recorded scenes are on the engineering pages: a still frame, a loop that plays once and lasts 5 s at most, and the whole video with controls, `preload="none"`, captions and a transcript, never playing by itself; all of it from this origin (`media-src 'self'` is the policy's only allowance for it). A capture's commit, build and hash on a page come from its manifest, never typed, and so does what was done to a recording after its capture (drawn cursor, typing pace, cuts, held frame): an edit the page has no words for stops the build. A scene's still is one rectangle of one frame of its own recording, the one its title names (`scripts/site/scene_stills.py`). The captures in `assets/shots/` come from one engine build, the one the recordings were made with; a capture taken again later says its own date and tree state in the manifest. The landing's captures (`assets/shots/`) show no loopback address, and no alt text names one: the hero window loads a reserved `.example` name mapped to the capture's own server in its throwaway profile only, and the manifest says how (`profile_changes`). The recorded scenes on the engineering pages are not there yet: two of them still show a loopback address in their pixels (the address bar of their stills and videos), and the transcript of the routed link, which says what is on screen, names it; recording them again on `.example` names is tracked in [#1092](https://github.com/nulavio/nulavio/issues/1092), with the recording pipeline of #859.
- Fonts: the landing serves the brand's face from this origin (`inter.css`, `assets/fonts/InterVariable.ttf` with `OFL.txt` beside it; `font-src 'self'` is the policy's only allowance for it). No other font file, and none from another origin; the other pages keep the system's fonts.
- The worker answers `/api/*` and the two link pages only, and stores the address, the language, the platform, the time and the hash of the link's key, nothing else. An entry changes or goes only through its link, never on an address alone; no answer (status, headers, body, whether the database was written) tells whether an address or a key is on the list. New sign-ups keep to unaccented letters, digits and `. _ % + -` before the `@` and unaccented letters, digits and hyphens after it, the address and each label of the domain starting with a letter or a digit (entries from before can hold any character but whitespace and `@`, control characters included); an entry removed by hand goes through `scripts/site/waitlist_remove.py`, never through SQL written with the address in it.
- Claims (I11): a claim or comparison row changes in both languages, and what is ready today is never confused with what is planned. The engineering pages must agree with `packaging/release.json` and the download pages.

Documents: CONTRIBUTING's [Website](../CONTRIBUTING.md#website-nulavionet) section (build, deploy, the waitlist's operation), [residual risks](../docs/security/residual-risks.md) R69 and R71.

## Checks

- `python3 -I scripts/site/build_site.py` (writes `dist/site/`), then `python3 -I tests/run.py unit` (`test_site.py` runs the worker under Node and its SQL in SQLite; `test_site_discovery.py`).
- Look at the built pages in both languages, at phone width too, before claiming a visual change is done.

## Not here

The deploy workflow is `.github/workflows/site.yml` and its tools are locked in `ci/site/`; the build script is `scripts/site/build_site.py`; the brand assets come from `docs/brand/`.
