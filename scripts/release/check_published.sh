#!/usr/bin/env bash
# After an upload, install nulavio from what was published, the way a user does,
# and require <version>-<release>:
# - dnf, in a clean Fedora container, from the site's repository file
#   (https://nulavio.net/rpm/nulavio.repo), which must be byte for byte the
#   reviewed site/rpm/nulavio.repo (both signature checks on, the key and the base URL);
# - APT, in a clean Ubuntu container, from the site's source file
#   (https://nulavio.net/apt/nulavio.sources), which must be byte for byte the
#   reviewed site/apt/nulavio.sources (one stanza, the release key in Signed-By).
# Each retries for up to ten minutes, while caches still serve the previous metadata.
#
#   scripts/release/check_published.sh 160.0-0.4
set -euo pipefail

expected=${1:?usage: check_published.sh <version>-<release>}
here=$(dirname "$0")
repo=$(cd "$here/../.." && pwd)
fedora=$("$here/base_image.sh" fedora-build)
ubuntu=$("$here/base_image.sh" ubuntu-itest)
repo_file=${NULAVIO_REPO_FILE:-https://nulavio.net/rpm/nulavio.repo}
sources_file=${NULAVIO_SOURCES_FILE:-https://nulavio.net/apt/nulavio.sources}

# The file that decides what a package manager trusts is fetched here and compared, whole, with the
# reviewed one; that exact copy is what the container uses. Prints why when it is not the same.
reviewed_copy() {
    local url=$1 reviewed=$2 copy
    copy=$(mktemp)
    if ! curl -fsSL --proto '=https' --retry 3 "$url" -o "$copy"; then
        echo "the file could not be fetched"
    elif ! cmp -s "$copy" "$reviewed"; then
        echo "the published file is not ${reviewed#"$repo/"}"
    else
        chmod 0644 "$copy"
        echo "$copy"
        return 0
    fi
    rm -f "$copy"
    return 1
}

dnf_install() {
    local repo_copy
    repo_copy=$(reviewed_copy "$repo_file" "$repo/site/rpm/nulavio.repo") || { echo "$repo_copy"; return 0; }
    # dnf retries a passing network error, as in sign_repo.sh; nothing is printed but the version, or why not: dnf's
    # last lines join the attempt's line (#1102, as the APT check does since #1090).
    podman run --rm --security-opt label=disable -v "$repo_copy:/nulavio.repo:ro" "$fedora" bash -euc '
        net=(--setopt=retries=10 --setopt=timeout=30)
        dnf_log=$(mktemp)
        cp /nulavio.repo /etc/yum.repos.d/nulavio.repo
        dnf -y -q --refresh "${net[@]}" install nulavio >"$dnf_log" 2>&1 \
            || { echo "dnf refused or failed: $(tail -n 5 "$dnf_log")"; exit 4; }
        rpm -q --qf "%{VERSION}-%{RELEASE}\n" nulavio
    ' 2>&1 || true
    rm -f "$repo_copy"
}

apt_install() {
    local sources
    sources=$(reviewed_copy "$sources_file" "$repo/site/apt/nulavio.sources") || { echo "$sources"; return 0; }
    # apt retries a passing network error, as in make_deb.sh; nothing is printed but the version, or why not (#1090).
    podman run --rm --security-opt label=disable -v "$sources:/nulavio.sources:ro" "$ubuntu" bash -euc '
        export DEBIAN_FRONTEND=noninteractive
        net=(-o Acquire::Retries=3 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30)
        apt_log=$(mktemp)
        apt_said() { grep -v -E "^(\(Reading database|Selecting|Preparing to unpack|Unpacking|Setting up|Processing triggers)" "$apt_log" | tail -n "$1"; }
        { apt-get -qq "${net[@]}" update && apt-get -qq "${net[@]}" install -y ca-certificates; } >"$apt_log" 2>&1 \
            || { echo "apt failed (Ubuntu archive): $(apt_said 8)"; exit 5; }
        cp /nulavio.sources /etc/apt/sources.list.d/nulavio.sources
        # Any failed fetch or signature problem is an error, not a warning apt carries on past.
        apt-get -q "${net[@]}" -o APT::Update::Error-Mode=any update >"$apt_log" 2>&1 \
            || { echo "apt update refused or failed: $(apt_said 3)"; exit 4; }
        apt-get -qq "${net[@]}" install -y nulavio >"$apt_log" 2>&1 || { echo "apt install failed: $(apt_said 3)"; exit 4; }
        dpkg-query -W -f="\${Version}\n" nulavio
    ' 2>&1 || true
    rm -f "$sources"
}

# rpm prints the distribution after the release (160.0-0.4.fc44); a .deb's version is exact.
matches() {
    case $1 in
        dnf*) [[ $2 == "$expected" || $2 == "$expected".fc* ]] ;;
        *) [[ $2 == "$expected" ]] ;;
    esac
}

check() {
    local name=$1 install=$2 got
    for attempt in 1 2 3 4 5 6 7 8 9 10; do
        got=$($install)
        if matches "$name" "$got"; then
            echo "check_published: $name installed nulavio $got with the signature checks on"
            return 0
        fi
        echo "check_published: $name, attempt $attempt: $got" >&2
        sleep 60
    done
    echo "check_published: the published $name repository does not install $expected" >&2
    return 1
}

check "dnf ($repo_file)" dnf_install
check "APT ($sources_file)" apt_install
