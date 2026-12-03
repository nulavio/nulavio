#!/usr/bin/env bash
# End-to-end check of the signed repository tooling with a THROWAWAY key made
# for this run (with a passphrase like the release key, expires in a day,
# deleted afterwards): sign the package and the metadata through the host's
# gpg-agent, install from the repository in a clean container with gpgcheck
# and repo_gpgcheck on, then confirm a tampered repository is refused. Real
# releases use the maintainer's key.
#
#   scripts/release/test_signed_repo.sh <packages-dir>
set -euo pipefail

repo_root=$(cd "$(dirname "$0")/../.." && pwd)
image=$("$repo_root/scripts/release/base_image.sh" fedora-build)
packages=$(realpath "${1:?usage: test_signed_repo.sh <packages-dir>}")
work=$(mktemp -d "${TMPDIR:-/tmp}/nulavio-signtest-XXXXXX")
export GNUPGHOME="$work/gnupg"
trap 'gpgconf --kill gpg-agent 2>/dev/null; rm -rf "$work"' EXIT
mkdir -m 700 "$GNUPGHOME"
# A passphrase, like the release key: the container's signing requests reach this agent through
# its extra socket, which keeps its own passphrase cache and asks pinentry. For a release that is
# the maintainer's pinentry; here a stand-in pinentry answers with the throwaway passphrase, so
# nothing ever opens on the desktop.
passphrase="throwaway-$RANDOM-$RANDOM"
cat >"$work/pinentry" <<PINENTRY
#!/bin/sh
echo "OK throwaway pinentry"
while read -r cmd _; do
    case "\$cmd" in
        GETPIN) echo "D $passphrase"; echo OK ;;
        BYE) echo OK; exit 0 ;;
        *) echo OK ;;
    esac
done
PINENTRY
chmod 700 "$work/pinentry"
printf 'pinentry-program %s\n' "$work/pinentry" >"$GNUPGHOME/gpg-agent.conf"
printf '%s' "$passphrase" | gpg --batch --quiet --pinentry-mode loopback --passphrase-fd 0 \
    --quick-gen-key "Nulavio throwaway test key <test@nulavio.invalid>" rsa3072 sign 1d
fpr=$(gpg --batch --with-colons --list-secret-keys | awk -F: '/^fpr/ {print $10; exit}')

"$repo_root/scripts/release/sign_repo.sh" "$packages" "$work/repo" "$fpr" >/dev/null
# The published site/rpm/nulavio.repo, pointed at this local repository and key.
sed -e 's|^baseurl=.*|baseurl=file:///repo|' -e 's|^gpgkey=.*|gpgkey=file:///repo/nulavio-packages.asc|' \
    "$repo_root/site/rpm/nulavio.repo" >"$work/nulavio.repo"
echo "signed with throwaway key ${fpr: -16}"

# When dnf refuses (the tampered case expects it), its own lines go to stderr, so the log says why; the result
# stays "refused" with status 3, which only dnf's refusal gives: a log that cannot be opened ends before dnf runs
# with another status, and a failed excerpt does not change it (#1102).
install_from() {
    podman run --rm --security-opt label=disable -v "$1:/repo:ro" -v "$work/nulavio.repo:/nulavio.repo:ro" "$image" bash -euc '
        cp /nulavio.repo /etc/yum.repos.d/
        dnf_log=$(mktemp)
        exec 3>"$dnf_log"
        status=0
        dnf -y -q install nulavio >&3 2>&3 || status=$?
        if ((status)); then
            echo "refused"
            { echo "test_signed_repo: dnf refused:"; tail -n 25 "$dnf_log"; } >&2 || true
            exit 3
        fi
        rpm -K /repo/x86_64/nulavio-*.rpm | grep -q "signatures OK" && echo "installed with verified signatures"
    '
}
install_from "$work/repo"

cp -a "$work/repo" "$work/tampered"
sed -i 's|</repomd>| </repomd>|' "$work/tampered/repodata/repomd.xml"
status=0
install_from "$work/tampered" || status=$?
if ((status == 0)); then
    echo "FAIL: a tampered repository was accepted" >&2
    exit 1
elif ((status != 3)); then
    echo "FAIL: the tampered install ended with status $status before dnf could refuse it" >&2
    exit 1
fi
echo "tampered metadata: refused"
