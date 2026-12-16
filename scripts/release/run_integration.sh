#!/usr/bin/env bash
# Run the integration suite against an installed Nulavio tree.
#
#   scripts/release/run_integration.sh <install-dir> [test-file-pattern]
#
# NULAVIO_INTEGRATION_IMAGE=<name>: in the pinned container ci/containers/<name>.Containerfile
# (fedora-release-itest: the fonts and tools are fixed, so the component gallery's pixel
# baselines hold on any host; the release workflow and asan.yml use it). Otherwise on this
# host, as before. In the container the tree is mounted read-only and the tests run on a
# copy of it (some hide part of it; the packages are made from the original afterwards).
# The checkout is copied in too. FUSE works for the Vault tests (/dev/fuse, SYS_ADMIN
# inside the rootless user namespace only); the test user is mapped to the caller, so what
# it writes stays the caller's.
# The network is required: a test that needs it and cannot reach it fails here instead of
# being skipped (NULAVIO_REQUIRE_NETWORK=1; set it to 0 to get the skips back).
# The engine is taken for a build of this tree, with every patch in browser/patches/series: a test of
# what a patch adds fails here when the engine does not have it, instead of being skipped
# (NULAVIO_BUILT_FROM_TREE=1; set it to 0 for an older engine with this tree's Shell).
# NULAVIO_TEST_ARTIFACTS and NULAVIO_ASAN_LOG_DIR (AddressSanitizer reports, sets
# ASAN_OPTIONS) are directories on the host, mounted in.
# The container mounts with `podman run -v src:dst`, which splits at ':': a checkout, install
# directory or one of those two directories whose path has one is refused (status 2) before
# anything is built, made or run.
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
install=$(realpath "${1:?usage: run_integration.sh <install-dir> [test-file-pattern]}")
pattern=${2:-test*.py}
export NULAVIO_REQUIRE_NETWORK=${NULAVIO_REQUIRE_NETWORK:-1}
export NULAVIO_BUILT_FROM_TREE=${NULAVIO_BUILT_FROM_TREE:-1}
[[ -x $install/nulavio ]] || { echo "run_integration: $install has no nulavio executable" >&2; exit 2; }
if [[ -n ${NULAVIO_INTEGRATION_IMAGE:-} ]]; then
    # Each path as it is mounted: the two directories by their resolved paths, checked before they are made.
    for path in "$repo" "$install" \
        ${NULAVIO_TEST_ARTIFACTS:+"$(realpath -m -- "$NULAVIO_TEST_ARTIFACTS")"} \
        ${NULAVIO_ASAN_LOG_DIR:+"$(realpath -m -- "$NULAVIO_ASAN_LOG_DIR")"}; do
        if [[ $path == *:* ]]; then
            printf "run_integration: %q has a ':', which podman's -v cannot mount; use a path without one\n" "$path" >&2
            exit 2
        fi
    done
fi
asan=
if [[ -n ${NULAVIO_ASAN_LOG_DIR:-} ]]; then
    mkdir -p "$NULAVIO_ASAN_LOG_DIR"
    asan=$(realpath "$NULAVIO_ASAN_LOG_DIR")
fi

if [[ -z ${NULAVIO_INTEGRATION_IMAGE:-} ]]; then
    [[ -n $asan ]] && export ASAN_OPTIONS="log_path=$asan/asan:detect_leaks=0"
    exec env NULAVIO_ENGINE="$install/nulavio" python3 -I "$repo/tests/run.py" integration "$pattern"
fi

name=$NULAVIO_INTEGRATION_IMAGE
[[ $name =~ ^[a-z0-9-]+$ && -f $repo/ci/containers/$name.Containerfile ]] ||
    { echo "run_integration: no ci/containers/$name.Containerfile" >&2; exit 2; }
image=localhost/nulavio-$name
podman build -q -t "$image" -f "$repo/ci/containers/$name.Containerfile" "$repo/ci/containers" >/dev/null
args=(--rm --security-opt label=disable --device /dev/fuse --cap-add SYS_ADMIN
      "--userns=keep-id:uid=1000,gid=1000"
      -v "$repo:/src:ro" -v "$install:/opt/nulavio-built:ro" -e "NULAVIO_REQUIRE_NETWORK=$NULAVIO_REQUIRE_NETWORK"
      -e "NULAVIO_BUILT_FROM_TREE=$NULAVIO_BUILT_FROM_TREE"
      -e "NULAVIO_INTEGRATION_IMAGE=$name") # which image this is: the site's captures name it (#908)
if [[ -n ${NULAVIO_TEST_ARTIFACTS:-} ]]; then
    mkdir -p "$NULAVIO_TEST_ARTIFACTS"
    args+=(-v "$(realpath "$NULAVIO_TEST_ARTIFACTS"):/artifacts" -e NULAVIO_TEST_ARTIFACTS=/artifacts)
fi
[[ -n $asan ]] && args+=(-v "$asan:/asan" -e "ASAN_OPTIONS=log_path=/asan/asan:detect_leaks=0")
# shellcheck disable=SC2016 # expanded by the container's shell
exec podman run "${args[@]}" "$image" sh -c 'cp -a /opt/nulavio-built "$HOME/engine" && cp -r /src "$HOME/nulavio" && cd "$HOME/nulavio" &&
    NULAVIO_ENGINE="$HOME/engine/nulavio" exec python3 -I tests/run.py integration "$0"' "$pattern"
