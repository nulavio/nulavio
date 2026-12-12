#!/usr/bin/env bash
# Rehearse a security release end to end and time each step (update SLA).
#
#   scripts/release/rehearse_release.sh <firefox-version> [out-dir]
#   scripts/release/rehearse_release.sh --precheck <firefox-version> [out-dir]
#
# Steps: verify Mozilla's signed checksums, build (scripts/build/build_nulavio.sh,
# incremental when the tree is already there), install the tree, unit and
# integration tests, RPM and .deb with their clean-container checks, the
# signed-repository check (throwaway key), SBOMs. Writes <out>/rehearsal.md.
# Publishing is not rehearsed: it needs the release key and the host.
#
# --precheck (#430) is not a rehearsal of a release: it is what a machine that cannot make
# the release build does with a new engine version before the pin moves. It builds the
# mozconfig.no-lto variant, reads that build's Rust library for the engine's networking
# check (scripts/build/networking_check.py, which writes browser/build/networking-check.json:
# the release build is cross-language since #364 and cannot be read for it), then runs the
# unit and the integration tests. It makes no package and no manifest.json, only
# <out>/precheck.json, so nothing it leaves can be signed or published. autobuild.py runs it.
set -euo pipefail

precheck=0
if [[ ${1:-} == --precheck ]]; then
    precheck=1
    shift
fi
version=${1:?usage: rehearse_release.sh [--precheck] <firefox-version> [out-dir]}
[[ -z ${NULAVIO_MOZCONFIG_EXTRA:-} ]] || { echo "rehearse_release: unset NULAVIO_MOZCONFIG_EXTRA: a variant build is never a release" >&2; exit 2; }
# The one variant a pre-check builds, chosen here and never by the caller (a sanitised build stays refused above).
if (( precheck )); then export NULAVIO_MOZCONFIG_EXTRA=mozconfig.no-lto; fi
repo=$(cd "$(dirname "$0")/../.." && pwd)
work=${NULAVIO_BUILD_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/nulavio-build}
install="$work/install/nulavio"
# Package exactly the tree installed below, including with a private build cache.
export NULAVIO_INSTALL_DIR="$install"
# The package release: one above the published one for the same Firefox, so that
# dnf upgrades the people who installed it (release_manifest.py verify refuses less).
NULAVIO_RELEASE=${NULAVIO_RELEASE:-$(python3 -I "$repo/scripts/release/release_manifest.py" next-release "$version")}
export NULAVIO_RELEASE
kind=rehearsal
if (( precheck )); then kind=precheck; fi
out=$(mkdir -p "${2:-$repo/dist/$kind-$version}" && cd "${2:-$repo/dist/$kind-$version}" && pwd)
mkdir -p "$out/logs"
report="$out/rehearsal.md"
start=$(date +%s)

# A reused directory (the default is per Firefox version) may hold another revision's packages or portable
# archive. The manifest would list them, and the SBOMs would describe those packages as this release's.
of_this_release() {
    local file name dist release="$version-$NULAVIO_RELEASE"
    for file in "$@"; do
        name=${file##*/}
        # An RPM is nulavio-<release>.<one distribution segment>.x86_64.rpm, as release_manifest.py names it: a
        # longer tail (0.2.alpha.fc44) is another revision, not this one.
        dist=${name#"nulavio-$release."}
        dist=${dist%.x86_64.rpm}
        if [[ $name == "nulavio_${release}_amd64.deb" ]]; then continue; fi
        if [[ $name == "nulavio-$release.linux-x86_64.tar.xz" ]]; then continue; fi
        if [[ $name == "nulavio-$release.$dist.x86_64.rpm" && $dist =~ ^[a-z][a-z0-9_]*$ ]]; then continue; fi
        echo "rehearsal: $name is not of release $release: rehearse into a clean directory" >&2
        return 1
    done
}

# Check the very paths passed to each step. A missing RPM or .deb leaves an unmatched glob
# that of_this_release refuses. The portable archive is optional.
with_release_files() {
    local action=$1 packages=("$out"/packages/x86_64/nulavio-*.rpm "$out"/packages/nulavio_*.deb)
    shopt -s nullglob
    packages+=("$out"/packages/nulavio-*.linux-x86_64.tar.xz)
    shopt -u nullglob
    of_this_release "${packages[@]}" || return 1
    "$action" "${packages[@]}"
}

if (( precheck )); then
    # Nothing a release run could take for its own: no manifest, no packages, and a report that says so.
    rm -f "$out/manifest.json" "$out/precheck.json"
    printf '# Engine pre-check: Firefox %s\n\nNot a release: the mozconfig.no-lto variant, no packages, nothing to sign.\nStarted %s.\n\n| Step | Time | Result |\n|---|---|---|\n' "$version" "$(date -u +%FT%TZ)" > "$report"
else
    mkdir -p "$out/packages"
    # Refused before anything runs, and before the earlier rehearsal's report is overwritten.
    shopt -s nullglob
    found=("$out"/packages/x86_64/nulavio-*.rpm "$out"/packages/nulavio_*.deb "$out"/packages/nulavio-*.linux-x86_64.tar.xz)
    shopt -u nullglob
    of_this_release "${found[@]}" || exit 2
    printf '# Release rehearsal: Firefox %s\n\nStarted %s.\n\n| Step | Time | Result |\n|---|---|---|\n' "$version" "$(date -u +%FT%TZ)" > "$report"
fi

step() {
    local name=$1 t0 status
    shift
    t0=$(date +%s)
    # In a subshell with errexit on: a step that is a function of this script (install_tree, sbom, manifest)
    # stops at its first failing command. Called plainly here, with errexit off to read the status, it would
    # carry on past a failure and report "ok".
    set +e
    ( set -e; "$@" ) > "$out/logs/$name.log" 2>&1
    status=$?
    set -e
    local took=$(( $(date +%s) - t0 ))
    if (( status != 0 )); then
        printf '| %s | %d min %02d s | failed (logs/%s.log) |\n' "$name" $((took / 60)) $((took % 60)) "$name" >> "$report"
        echo "rehearsal: $name failed, see $out/logs/$name.log" >&2
        exit 1
    fi
    printf '| %s | %d min %02d s | ok |\n' "$name" $((took / 60)) $((took % 60)) >> "$report"
    echo "rehearsal: $name ok (${took}s)"
}

install_tree() {
    local tarball
    # shellcheck disable=SC2012 # the newest by time; the build names these files (nulavio-<version>.<locale>.linux-x86_64.tar.xz)
    tarball=$(ls -t "$work/firefox-$version"/obj-nulavio/dist/nulavio-*.tar.xz | head -1)
    rm -rf "$install"
    mkdir -p "$work/install"
    tar -xJf "$tarball" -C "$work/install"
    # policies.json carries uBlock Origin's list registry from the repository. make_distribution.py compares that
    # copy with a checksum kept beside it; this compares it with the pinned package itself (from the cache or from
    # AMO, checked against the lock), and stops the release when it differs or the package cannot be had.
    python3 -I "$repo/scripts/upstream/refresh_extensions_lock.py" --check-registry
    NULAVIO_VERSION="$version-$NULAVIO_RELEASE" python3 -I "$repo/scripts/build/make_distribution.py" --out "$install/distribution"
    python3 -I "$repo/scripts/build/make_tools.py" --out "$install/nulavio-tools"
}

sbom() {
    local file
    for file in "$@"; do
        [[ $file == *.rpm || $file == *.deb ]] || continue
        python3 -I "$repo/scripts/release/sbom.py" --package "$file" --engine-version "$version" \
            --release-version "$version-$NULAVIO_RELEASE" > "$file.cdx.json"
    done
}

# <out>/precheck.json: what the pre-check built and read. Not a manifest: release_manifest.py takes none of it.
precheck_result() {
    python3 -I - "$out" "$version" "$repo" "$work/firefox-$version" <<'EOF'
import datetime
import json
import subprocess
import sys
from pathlib import Path

out, version, repo, tree = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4])
record = json.loads((repo / "browser" / "build" / "networking-check.json").read_text(encoding="utf-8"))
built = (tree / ".nulavio-source-sha256").read_text(encoding="ascii").strip()
if (record.get("firefox"), record.get("source_sha256"), record.get("result")) != (version, built, "passed"):
    sys.exit("precheck: networking-check.json is not this build's passing record")
head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True).stdout.decode().strip()
result = {
    "precheck": "ok",
    "signable": False,
    "firefox": version,
    "source_sha256": built,
    "variant": "mozconfig.no-lto",
    "networking_check": {"result": record["result"], "checked": record["checked"], "how": record["how"]},
    "nulavio_base_commit": head,
    "finished_at": datetime.datetime.now(datetime.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
}
(out / "precheck.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
print("precheck: built, read and tested; nothing here is a release")
EOF
}

step verify-source python3 -I "$repo/scripts/upstream/verify_firefox_release.py" "$version"
step build "$repo/scripts/build/build_nulavio.sh" "$version"
if (( precheck )); then
    # Right after the build, before the unit tests: they compare the record with the pin (test_track_b).
    step networking-check python3 -I "$repo/scripts/build/networking_check.py" "$version" --work "$work" --write
fi
step install install_tree
step unit-tests python3 -I "$repo/tests/run.py" unit
step integration-tests "$repo/scripts/release/run_integration.sh" "$install"
if (( precheck )); then
    step precheck-result precheck_result
    total=$(( $(date +%s) - start ))
    printf '\nTotal: %d h %02d min. A pre-check, not a release: the release is built from main by release.yml.\n' \
        $((total / 3600)) $(( (total % 3600) / 60 )) >> "$report"
    cat "$report"
    exit 0
fi
step rpm "$repo/scripts/release/make_rpm.sh" "$out/packages"
# shellcheck disable=SC2016 # the inner bash expands $0 and $1 (the checker and the package directory)
step check-rpm bash -c '"$0" "$1"/x86_64/nulavio-*.rpm' "$repo/scripts/release/check_rpm.sh" "$out/packages"
step deb "$repo/scripts/release/make_deb.sh" "$out/packages"
# shellcheck disable=SC2016 # as above
step check-deb bash -c '"$0" "$1"/nulavio_*.deb' "$repo/scripts/release/check_deb.sh" "$out/packages"
step signed-repository "$repo/scripts/release/test_signed_repo.sh" "$out/packages"
step kms-signing "$repo/scripts/release/test_kms_signing.sh"
step apt-repository "$repo/scripts/release/test_apt_repo.sh"
step archive "$repo/scripts/release/make_archive.sh" "$install" "$out/packages/nulavio-$version-$NULAVIO_RELEASE.linux-x86_64.tar.xz"
step sbom with_release_files sbom

# <out>/manifest.json: what this rehearsal verified, built and checked. Signing
# takes only the files listed there, with these digests (autobuild.py checks it).
# source_sha256 is the digest the built source tree was extracted from
# (fetch_firefox_source.py's marker); it must be the one Mozilla signed above.
manifest() {
    python3 -I - "$out" "$version" "$repo" "$work/firefox-$version" "$install" "$@" <<'EOF'
import datetime
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

out, version, repo, tree, install = Path(sys.argv[1]), sys.argv[2], sys.argv[3], Path(sys.argv[4]), Path(sys.argv[5])
log = (out / "logs" / "verify-source.log").read_text(encoding="utf-8")
subkey = re.search(r"\(subkey ([0-9A-F]{16,40})\)", log)
digest = re.search(r"^([0-9a-f]{64})  source/firefox-" + re.escape(version) + r"\.source\.tar\.xz$", log, re.M)
if not (subkey and digest):
    sys.exit("manifest: verify-source.log has no verified source digest")
try:
    built = (tree / ".nulavio-source-sha256").read_text(encoding="ascii").strip()
except (OSError, UnicodeDecodeError):
    built = ""
if not re.fullmatch(r"[0-9a-f]{64}", built):
    sys.exit(f"manifest: {tree} has no verified digest (.nulavio-source-sha256): refusing")
if built != digest.group(1):
    sys.exit(f"manifest: {tree} was extracted from {built}, Mozilla signed {digest.group(1)}: refusing")

# Which Rust compiler built this release (#472), from the build's own configuration, read as text. The
# networking reading's claim names the compiler of the build that was read; signing asks for an attestation
# of the claim with this one in it (release_manifest.py networking-claim).
sys.path.insert(0, str(Path(repo) / "scripts" / "build"))
import networking_check

try:
    compiled_with = networking_check.compiler(networking_check.substs(tree / "obj-nulavio" / "config.status"))
except networking_check.CannotCheck as error:
    sys.exit(f"manifest: which Rust compiler built this release cannot be said ({error}): refusing")


sys.path.insert(0, str(Path(repo) / "scripts" / "release"))
from release_manifest import ManifestError, checked_sbom_sha256, sha256


def git(*args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True).stdout


packages = []
sboms = []
for path in sorted(Path(name) for name in sys.argv[6:]):
    package_digest = sha256(path)
    packages.append({"file": str(path.relative_to(out)), "sha256": package_digest})
    if path.suffix in (".rpm", ".deb"):
        sidecar = Path(f"{path}.cdx.json")
        try:
            sidecar_digest = checked_sbom_sha256(sidecar, package_digest)
        except ManifestError as error:
            sys.exit(f"manifest: {error}")
        sboms.append({"file": str(sidecar.relative_to(out)), "sha256": sidecar_digest})
engine = json.loads((Path(repo) / "browser" / "build" / "engine.json").read_text(encoding="utf-8"))
try:
    notes = json.loads((install / "distribution" / "whats-new.json").read_text(encoding="utf-8"))
except (OSError, ValueError):
    notes = None
manifest = {
    "firefox": version,
    "source_sha256": built,
    "signing_subkey": subkey.group(1),
    "compiled_with": compiled_with,
    "engine_json": {"firefox": engine.get("firefox"), "source_sha256": engine.get("source_sha256")},
    "nulavio_base_commit": git("rev-parse", "HEAD").decode().strip(),
    "worktree_diff_sha256": hashlib.sha256(git("diff", "HEAD", "--binary")).hexdigest(),
    "untracked": sorted(git("ls-files", "--others", "--exclude-standard").decode().splitlines()),
    "packages": packages,
    "sboms": sboms,
    # The version whose notes the packages carry (make_distribution.py, #198), or null: publishing
    # refuses packages without their own version's notes (release_manifest.py).
    "whats_new": notes.get("version") if isinstance(notes, dict) else None,
    "rehearsal": "ok",
    "finished_at": datetime.datetime.now(datetime.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
}
(out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
print(f"manifest: {len(packages)} packages, {len(sboms)} SBOMs")
EOF
}
step manifest with_release_files manifest

total=$(( $(date +%s) - start ))
printf '\nTotal: %d h %02d min, against the 72-hour target from Mozilla'"'"'s release (stretch: 24 h).\nNot rehearsed: signing with the release key and publishing (they need the key and the host).\n' \
    $((total / 3600)) $(( (total % 3600) / 60 )) >> "$report"
cat "$report"
