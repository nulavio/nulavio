# Threat matrix

At-a-glance view of [threat-model.md](threat-model.md). Ratings use likelihood (L) and impact (I) on a 1–3 scale; residual risk is after controls marked **Now**.

| ID | Scenario | Adversary | L | I | Implemented controls | Next controls | Evidence / tests | Residual |
|---|---|---|---|---|---|---|---|---|
| S1 | Malicious page | T-WEB | 3 | 2 | Fission, sandbox, ETP Strict, uBO, HTTPS-Only | Per-site dashboard | `test_03`, `test_04`, `test_08` | Medium |
| S2 | Malicious/compromised extension | T-EXT, T-SUPPLY | 2 | 3 | Signature required, 1 pinned default ext, blocklist on, doctor inventory | Permission review UI, new-extension alert | lock unit tests | Medium-high |
| S3 | Over-privileged extension | — | 2 | 2 | Reviewed permissions in lock, diff on refresh | Host-permission explainer | lock refresh | Medium |
| S4 | Compromised renderer | T-WEB | 2 | 2 | seccomp + userns + Fission, environment filtering by the source launcher | — | `test_04`, env unit test | Medium |
| S5 | Sandbox escape | T-WEB | 1 | 3 | Upstream sandbox; opt-in bubblewrap confinement (source checkout only, not part of 1.0: #466); AppArmor userns profile (.deb) | — | `test_confine`, `test_confined` | Low L / critical I |
| S6 | Phishing / lookalike | T-WEB | 3 | 3 | Safe Browsing on, provider origin matching, look-alike login warning (logins of the browser's own manager, R41) | Passkeys | guard rule, `test_passwords`, `test_lookalike_actors`, `test_lookalike_logins` | Medium-high; in opt-in Immersive the address bar is out of view and the band names the site (R64) |
| S7 | Malicious download | T-WEB | 2 | 3 | The downloads panel and Library disable Open for recognized program suffixes. The Shell warns on completion if a window in the same browsing mode is available. Safe Browsing checks page lists. Download permissions depend on startup and destination (R15, R92) | — | `test_07` (harness starts Gecko with umask 077), Shell download tests | Medium |
| S8 | Cookie/session leak | T-WEB, T-NET, T-LOCAL | 2 | 3 | TCP, ETP Strict, HTTPS-Only, 0700 profile | — | `test_03`, `test_06`, `test_09`; sensitive-sites profile clears on close (`test_profiles` 11) | High vs T-LOCAL |
| S9 | Autofill exfiltration | T-WEB, T-EXT | 2 | 3 | Single provider, engine fill off for external providers | Gesture-required fill, certification | provider unit tests | Medium |
| S10 | Native host compromised | T-LOCAL, T-SUPPLY | 1 | 3 | doctor manifest checks, allowed IDs | Package-ownership warning | doctor | High vs T-LOCAL |
| S11 | Same-user infostealer | T-LOCAL | 2 | 3 | Guard, doctor, data minimisation guidance | Integrity manifest, ext-change alert | guard tests | **High (out of prevention scope)** |
| S12 | Root malware | T-ROOT | 1 | 3 | — | — | — | **Accepted** |
| S13 | Dependency supply chain | T-SUPPLY | 1 | 3 | Stdlib-only launcher, SHA-256 pins, pinned Mozilla key, SBOM, SHA-pinned CI actions | Hermetic builds, provenance | integrity tests, `verify_firefox_release.py` | Medium |
| S14 | Update/package attack | T-SUPPLY, T-NET | 1 | 3 | Signed RPM and APT repositories, AMO signing, engine profile downgrade check with launcher filtering only where applied (R92) | — | signed repository tests, launcher environment unit test | Low-medium |
| S15 | 3rd-party ext steals creds | T-EXT | 2 | 3 | doctor inventory; sensitive-sites profile | Onboarding warning | `test_profiles` 11 | Medium |
| S16 | Cross-origin redirects | T-WEB | 2 | 2 | Default referrer policy, HTTPS-Only, query stripping | Redirect provenance on login pages | `test_06` | Medium |
| S17 | Typed text sent to search providers | Search provider | 3 | 2 | Suggestions and trending off; per-provider consent at the fetch point (Track B) | — | `test_search` | Low (B) / Medium (A, opted in) |
| S18 | Data crossing profiles | T-WEB | 2 | 2 | Separate instances and directories, engine lock, no session transfer | Routing that never moves sessions | `test_profiles` | Low |
| S19 | Malicious or mistaken change reaching `main` | T-SUPPLY, misled agent | 2 | 3 | Pull request flow (branch protection: pull request and four checks required, administrators included), SHA-pinned actions and least-privilege workflows, advisory AI review from `main` with read-only tools | Fine-grained agent token without Workflows; the engine integration result as a required check | `test_ai_review`, `test_repo_hygiene` | Medium |

## Web threats vs. host threats

| | Web threats (S1–S4, S6, S7, S9, S15, S16) | Host threats (S10, S11, S12) |
|---|---|---|
| What Nulavio can do | Prevent, contain and warn | Minimise data at rest, detect cheap tampering, guide the user |
| What Nulavio cannot do | Guarantee absence of engine zero-days | Stop same-user or root malware from reading files, memory or IPC |
| Main lever | Upstream sandbox + patch latency + defaults | Host hygiene, external vault that locks, short sessions |
