#!/usr/bin/env bash
# Build the Nulavio .deb (Debian/Ubuntu) from the installed Track B tree, in a
# disposable rootless Ubuntu container. Same engine build as the RPM: the
# engine picks the system Mozilla directory the distribution has (patch 0006),
# so native-messaging hosts in /usr/lib/mozilla are read.
#
#   scripts/release/make_deb.sh [out-dir]      (default: dist/packages)
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
install_dir=${NULAVIO_INSTALL_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/nulavio-build/install/nulavio}
out=$(mkdir -p "${1:-$repo/dist/packages}" && cd "${1:-$repo/dist/packages}" && pwd)
release=${NULAVIO_RELEASE:-0.1}
image=${NULAVIO_DEB_IMAGE:-$("$repo/scripts/release/base_image.sh" ubuntu-itest)}

[[ -x $install_dir/nulavio && -d $install_dir/nulavio-tools && -f $install_dir/distribution/policies.json ]] || {
    echo "make_deb: $install_dir is not a complete Nulavio tree" >&2
    exit 2
}
version=$(sed -n 's/^Version=//p' "$install_dir/application.ini")
work=$(mktemp -d "${TMPDIR:-/tmp}/nulavio-deb-XXXXXX")
trap 'rm -rf "$work"' EXIT

pkg="$work/pkg"
mkdir -p "$pkg/usr/lib" "$pkg/usr/bin" "$pkg/usr/share/applications" "$pkg/usr/share/doc/nulavio" "$pkg/DEBIAN"
cp -a "$install_dir" "$pkg/usr/lib/nulavio"
find "$pkg" -name __pycache__ -prune -exec rm -rf {} +
printf '#!/bin/sh\nexec /usr/lib/nulavio/nulavio "$@"\n' > "$pkg/usr/bin/nulavio"
chmod 0755 "$pkg/usr/bin/nulavio"
# The diagnostics (#470): `nulavio` alone stays the browser.
printf '#!/bin/sh\nNULAVIO_ENGINE=/usr/lib/nulavio/nulavio\nexport NULAVIO_ENGINE\nexec /usr/lib/nulavio/nulavio-tools/bin/nulavio doctor "$@"\n' > "$pkg/usr/bin/nulavio-doctor"
chmod 0755 "$pkg/usr/bin/nulavio-doctor"
cp "$repo/packaging/linux/nulavio.desktop" "$pkg/usr/share/applications/"
for size in 16 32 48 64 128; do
    install -Dm0644 "$install_dir/browser/chrome/icons/default/default$size.png" \
        "$pkg/usr/share/icons/hicolor/${size}x${size}/apps/nulavio.png"
done
# The code is MPL-2.0 (the text below the note). The brand is not, and one data file is GPL-3.0-only: said
# first, with where that licence's text and the notice of what was changed are. LICENSES.md goes too.
{
    cat <<'NOTE'
Nulavio's code is licensed under the Mozilla Public License, version 2.0, whose text follows this note.

Two things in this package are not under it:

- The name "Nulavio", its symbol and its icons: all rights reserved, trademark rules apply.
- One data file: /usr/lib/nulavio/distribution/policies.json carries a modified copy of uBlock Origin's filter
  list registry, which is under the GNU General Public License, version 3 only. Its licence text is
  /usr/lib/nulavio/distribution/uBlock-Origin-LICENSE.txt (on Debian and Ubuntu also
  /usr/share/common-licenses/GPL-3), and uBlock-Origin-NOTICE.txt beside it says what was changed, by whom
  and when.

The licence of each kind of material, Nulavio's own and third parties': /usr/share/doc/nulavio/LICENSES.md.

NOTE
    cat "$repo/LICENSE"
} > "$pkg/usr/share/doc/nulavio/copyright"
cp "$repo/LICENSES.md" "$pkg/usr/share/doc/nulavio/LICENSES.md"
# Automatic updates (#241), as in the RPM: the timer is enabled by its own link in the package, not by a maintainer
# script, and runs only while /etc/nulavio/automatic-updates exists, which only the polkit helper creates.
updates="$repo/packaging/linux/updates"
install -Dm0644 "$updates/nulavio-update.timer" "$pkg/usr/lib/systemd/system/nulavio-update.timer"
install -Dm0644 "$updates/nulavio-update.service" "$pkg/usr/lib/systemd/system/nulavio-update.service"
mkdir -p "$pkg/usr/lib/systemd/system/timers.target.wants"
ln -s ../nulavio-update.timer "$pkg/usr/lib/systemd/system/timers.target.wants/nulavio-update.timer"
install -Dm0755 "$updates/automatic-updates" "$pkg/usr/libexec/nulavio/automatic-updates"
install -Dm0755 "$updates/update-nulavio" "$pkg/usr/libexec/nulavio/update-nulavio"
install -Dm0644 "$updates/net.nulavio.automatic-updates.policy" "$pkg/usr/share/polkit-1/actions/net.nulavio.automatic-updates.policy"
# Ubuntu 24.04+: without a profile the engine may not create the user namespaces its content sandbox uses.
install -Dm0644 "$repo/packaging/linux/apparmor-nulavio" "$pkg/etc/apparmor.d/nulavio"
printf '/etc/apparmor.d/nulavio\n' > "$pkg/DEBIAN/conffiles"
cat > "$pkg/DEBIAN/postinst" <<'POSTINST'
#!/bin/sh
set -e
# Load the AppArmor profile now when AppArmor is active (as dh_apparmor does); a reboot loads it otherwise.
if [ "$1" = configure ] && [ -d /sys/kernel/security/apparmor ] && command -v apparmor_parser >/dev/null 2>&1; then
    apparmor_parser -r -T -W /etc/apparmor.d/nulavio || true
fi
POSTINST
cat > "$pkg/DEBIAN/postrm" <<'POSTRM'
#!/bin/sh
set -e
if [ "$1" = remove ] && [ -d /sys/kernel/security/apparmor ] && command -v apparmor_parser >/dev/null 2>&1; then
    apparmor_parser -R /etc/apparmor.d/nulavio 2>/dev/null || true
fi
POSTRM
chmod 0755 "$pkg/DEBIAN/postinst" "$pkg/DEBIAN/postrm"
# The system's codec library, which the engine loads at run time (AAC, and Opus and FLAC in MP4), so it is not among
# the linked libraries below. Its package is named after its version, which differs between Debian and Ubuntu
# releases: the first one the system has is installed, as Debian's own firefox-esr package asks for it (#377).
codecs="libavcodec62 | libavcodec-extra62 | libavcodec61 | libavcodec-extra61 | libavcodec60 | libavcodec-extra60 | libavcodec59 | libavcodec-extra59 | libavcodec58 | libavcodec-extra58"
cat > "$pkg/DEBIAN/control.in" <<CONTROL
Package: nulavio
Version: $version-$release
Architecture: amd64
Maintainer: Nulavio maintainers <security@nulavio.net>
Section: web
Priority: optional
Homepage: https://nulavio.net
Depends: @SHLIBS@, python3 (>= 3.12), util-linux
Recommends: libsodium23, gocryptfs, fuse3, pkexec, $codecs
Provides: www-browser
Description: Private, calm web browser built on the Gecko engine
 Nulavio keeps your data with you: strict tracking protection, uBlock Origin
 from the start, HTTPS-Only, no telemetry, separate profiles, encrypted
 profiles at rest, and an AI Bridge whose permissions you decide. On its own,
 the browser contacts no Nulavio server.
CONTROL

# apt in the container retries a passing network error (three more tries, each bounded by a 30 s timeout) and, when
# it still fails, the step fails with apt's own warnings and errors in its log (dpkg's progress lines left out), which
# say which host and why (#1090).
podman run --rm --security-opt label=disable -v "$work:/work" -v "$out:/out" "$image" bash -euc '
    export DEBIAN_FRONTEND=noninteractive
    net=(-o Acquire::Retries=3 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30)
    apt_log=$(mktemp)
    apt_said() { grep -v -E "^(\(Reading database|Selecting|Preparing to unpack|Unpacking|Setting up|Processing triggers)" "$apt_log" | tail -n "$1"; }
    { apt-get -qq "${net[@]}" update && apt-get -qq "${net[@]}" install -y binutils apt-file && apt-file "${net[@]}" update; } \
        >"$apt_log" 2>&1 || { echo "make_deb: apt failed:" >&2; apt_said 25 >&2; exit 1; }
    cd /work
    tree=pkg/usr/lib/nulavio
    # Libraries the engine needs that it does not ship itself, mapped to the Ubuntu packages providing them.
    needed=$(find "$tree" -type f \( -name "*.so" -o -name nulavio-bin -o -name pingsender \) -exec readelf -d {} + 2>/dev/null \
        | sed -n "s/.*Shared library: \[\(.*\)\]/\1/p" | sort -u)
    deps=""
    for lib in $needed; do
        [ -e "$tree/$lib" ] && continue
        package=$(apt-file search -l -F "/usr/lib/x86_64-linux-gnu/$lib" | head -1)
        # apt-file update warns and exits 0 when a Contents index cannot be fetched: say which, if one could not (#1090).
        [ -n "$package" ] || { echo "make_deb: no package provides $lib" >&2; grep -E "^[WE]:" "$apt_log" | tail -n 25 >&2; exit 1; }
        deps="$deps $package"
    done
    shlibs=$(printf "%s\n" $deps | sort -u | paste -sd, | sed "s/,/, /g")
    sed "s|@SHLIBS@|$shlibs|" pkg/DEBIAN/control.in > pkg/DEBIAN/control && rm pkg/DEBIAN/control.in
    dpkg-deb --root-owner-group -Zxz --build pkg "/out/nulavio_'"$version-$release"'_amd64.deb" >/dev/null
    grep "^Depends" pkg/DEBIAN/control
'
ls "$out/nulavio_$version-${release}_amd64.deb"
