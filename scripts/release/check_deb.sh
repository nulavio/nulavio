#!/usr/bin/env bash
# Install a Nulavio .deb in a clean, disposable Ubuntu container and check it, as
# check_rpm.sh does for Fedora: dependencies resolve from Ubuntu's archive, files
# are root-owned and not writable by users, the browser starts headless and
# renders a page, the Nulavio tools answer, the AppArmor profile parses.
#
#   scripts/release/check_deb.sh dist/packages/nulavio_<v>_amd64.deb
set -euo pipefail

deb=$(realpath "${1:?usage: check_deb.sh <nulavio.deb>}")
here=$(cd "$(dirname "$0")" && pwd)
lib=$(cd "$here/../../tests/lib" && pwd)
image=${NULAVIO_CHECK_DEB_IMAGE:-$("$here/base_image.sh" ubuntu-itest)}

# apt in the container retries a passing network error (three more tries, each bounded by a 30 s timeout) and, when
# it still fails, the check fails with apt's own warnings and errors in the step's log (dpkg's progress lines left
# out), which say which host and why: as make_deb.sh does (#1090, #1094).
podman run --rm --security-opt label=disable -v "$here/sysdir_probe.py:/checks/sysdir_probe.py:ro" -v "$here/doctor_probe.py:/checks/doctor_probe.py:ro" -v "$here/updates_probe.sh:/checks/updates_probe.sh:ro" -v "$here/engine_lookup_probe.py:/checks/engine_lookup_probe.py:ro" -v "$lib:/checks/lib:ro" -v "$deb:/pkg/nulavio.deb:ro" "$image" bash -euc '
    export DEBIAN_FRONTEND=noninteractive
    net=(-o Acquire::Retries=3 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30)
    apt_log=$(mktemp)
    apt_said() { grep -v -E "^(\(Reading database|Selecting|Preparing to unpack|Unpacking|Setting up|Processing triggers)" "$apt_log" | tail -n "$1"; }
    apt-get -qq "${net[@]}" update >"$apt_log" 2>&1 || { echo "apt install failed:"; apt_said 25; exit 1; }
    # apt-get update warns and exits 0 when an index cannot be fetched: its warnings (its own, taken before the install
    # adds any) stay for the apparmor install below.
    update_warned=$(grep -E "^W:" "$apt_log" | tail -n 10 || true)
    apt-get -qq "${net[@]}" install -y -o APT::Install-Recommends=true /pkg/nulavio.deb \
        >>"$apt_log" 2>&1 || { echo "apt install failed:"; apt_said 25; exit 1; }
    echo "installed: $(dpkg-query -W -f="\${Package} \${Version}" nulavio)"
    # What the package recommends is installed with it, as on a desktop: the codec library the engine loads (#377).
    codecs=$(ls /usr/lib/x86_64-linux-gnu/libavcodec.so.* 2>/dev/null | head -1)
    [ -n "$codecs" ] && echo "codec library: $(dpkg -S "$codecs" | cut -d: -f1)" || { echo "the recommended codec library was not installed"; exit 1; }
    dpkg --verify nulavio && echo "dpkg --verify: files as packaged"
    bad=$(find /usr/lib/nulavio \( ! -user root -o -perm -o+w -o -perm -g+w \) -print | head -5)
    [ -z "$bad" ] || { echo "not root-owned or writable: $bad"; exit 1; }
    echo "ownership: root, not writable by users"
    useradd -m tester
    su tester -c "printf \"<title>ok</title><p>Nulavio package check</p>\" > /tmp/page.html"
    su tester -c "nulavio --version"
    su tester -c "timeout 120 nulavio --headless --screenshot /tmp/shot.png file:///tmp/page.html" >/dev/null 2>&1 || true
    [ -s /tmp/shot.png ] && echo "headless start: rendered a page ($(stat -c %s /tmp/shot.png) bytes)" || { echo "headless start failed"; exit 1; }
    # The AppArmor profile (Ubuntu 24.04+ user-namespace restriction): installed, and valid for the parser.
    apt-get -qq "${net[@]}" install -y apparmor >"$apt_log" 2>&1 \
        || { echo "apt install apparmor failed:"; [ -z "$update_warned" ] || printf "%s\n" "$update_warned"; apt_said 25; exit 1; }
    [ -f /etc/apparmor.d/nulavio ] || { echo "AppArmor profile missing"; exit 1; }
    apparmor_parser -Q -K /etc/apparmor.d/nulavio && echo "AppArmor profile: parses (userns for /usr/lib/nulavio/nulavio)"
    mkdir -p /usr/lib/mozilla/native-messaging-hosts   # as a password manager package would
    sysdir=$(su tester -c "python3 -I /checks/sysdir_probe.py /checks/lib")
    [ "$sysdir" = "/usr/lib/mozilla" ] && echo "system Mozilla directory read: $sysdir" || { echo "reads $sysdir, expected /usr/lib/mozilla"; exit 1; }
    answer=$(su tester -c "printf %s \"{}\" | /usr/lib/nulavio/nulavio-tools/bin/nulavio temporary api")
    [ "$answer" = "{\"error\": \"bad-request\"}" ] && echo "nulavio-tools: answer" || { echo "nulavio-tools: $answer"; exit 1; }
    # A distribution Firefox next to Nulavio (GHSA-95h5-h3m4-3jhv, #575): a stub at the path Mozilla'"'"'s APT package and Debian
    # use, saying it is Mozilla'"'"'s (the image has no Firefox). The installed tools, without NULAVIO_ENGINE, must still resolve
    # to the package'"'"'s own engine.
    mkdir -p /usr/lib/firefox
    printf "#!/bin/sh\necho \"Mozilla Firefox 160.0\"\n" > /usr/lib/firefox/firefox
    chmod 755 /usr/lib/firefox/firefox
    [ "$(/usr/lib/firefox/firefox --version)" = "Mozilla Firefox 160.0" ] || { echo "the Firefox stub does not answer"; exit 1; }
    su tester -c "env -u NULAVIO_ENGINE python3 -I /checks/engine_lookup_probe.py /usr/lib/nulavio"
    # The diagnostics a package install can run (#470): its own engine, owned by the package, the codecs it recommends.
    su tester -c "nulavio-doctor --json" > /tmp/doctor.json || true
    python3 -I /checks/doctor_probe.py /usr/lib/nulavio < /tmp/doctor.json
    # Automatic updates (#241), last: it removes the package.
    sh /checks/updates_probe.sh apt-get -qq remove -y nulavio
'
