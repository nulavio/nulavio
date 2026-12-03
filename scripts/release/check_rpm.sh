#!/usr/bin/env bash
# Install a Nulavio RPM in a clean, disposable Fedora container and check it:
# dependencies resolve from Fedora's repositories, files are root-owned and not
# writable by users, the browser starts headless and renders a page, and the
# Nulavio tools answer. Nothing touches the host.
#
#   scripts/release/check_rpm.sh dist/packages/x86_64/nulavio-<v>.rpm
set -euo pipefail

rpm=$(realpath "${1:?usage: check_rpm.sh <nulavio.rpm>}")
here=$(cd "$(dirname "$0")" && pwd)
lib=$(cd "$here/../../tests/lib" && pwd)
image=${NULAVIO_CHECK_IMAGE:-$("$here/base_image.sh" fedora-build)}

# dnf in the container retries a passing network error (retries=10, each try bounded by a 30 s timeout: the image's
# defaults, made explicit) and, when it still fails, the check fails with dnf's own lines in the step's log, which say
# which repository and why (#1102, as check_deb.sh does for apt since #1094).
podman run --rm --security-opt label=disable -v "$here/sysdir_probe.py:/checks/sysdir_probe.py:ro" -v "$here/doctor_probe.py:/checks/doctor_probe.py:ro" -v "$here/updates_probe.sh:/checks/updates_probe.sh:ro" -v "$here/engine_lookup_probe.py:/checks/engine_lookup_probe.py:ro" -v "$lib:/checks/lib:ro" -v "$rpm:/pkg/nulavio.rpm:ro" "$image" bash -euc '
    net=(--setopt=retries=10 --setopt=timeout=30)
    dnf_log=$(mktemp)
    dnf_out=$(mktemp)
    dnf -y -q "${net[@]}" install /pkg/nulavio.rpm >"$dnf_out" 2>"$dnf_log" \
        || { echo "the package could not be installed with dnf:"; cat "$dnf_out" "$dnf_log" | tail -n 25; exit 1; }
    cat "$dnf_log" >&2  # its warnings, when it worked, stay in the log of the step, and its stdout out, as before #1102
    echo "installed: $(rpm -q nulavio)"
    # What the package recommends, as a desktop installs it with the package: each name is one Fedora has, and
    # the codec library the engine loads at run time is among them (#377).
    rpm -q --recommends nulavio | xargs dnf -y -q install --setopt=install_weak_deps=False "${net[@]}" >"$dnf_log" 2>&1 \
        || { echo "a package nulavio recommends could not be installed:"; tail -n 25 "$dnf_log"; exit 1; }
    codecs=$(ls /usr/lib64/libavcodec.so.* 2>/dev/null | head -1)
    [ -n "$codecs" ] && echo "codec library: $(rpm -qf "$codecs")" || { echo "the recommended codec library was not installed"; exit 1; }
    rpm -V nulavio && echo "rpm -V: files as packaged"
    bad=$(find /usr/lib64/nulavio \( ! -user root -o -perm -o+w -o -perm -g+w \) -print | head -5)
    [ -z "$bad" ] || { echo "not root-owned or writable: $bad"; exit 1; }
    echo "ownership: root, not writable by users"
    useradd -m tester
    su tester -c "printf \"<title>ok</title><p>Nulavio package check</p>\" > /tmp/page.html"
    su tester -c "nulavio --version"
    su tester -c "timeout 120 nulavio --headless --screenshot /tmp/shot.png file:///tmp/page.html" >/dev/null 2>&1 || true
    [ -s /tmp/shot.png ] && echo "headless start: rendered a page ($(stat -c %s /tmp/shot.png) bytes)" || { echo "headless start failed"; exit 1; }
    mkdir -p /usr/lib64/mozilla/native-messaging-hosts   # as a password manager package would
    sysdir=$(su tester -c "python3 -I /checks/sysdir_probe.py /checks/lib")
    [ "$sysdir" = "/usr/lib64/mozilla" ] && echo "system Mozilla directory read: $sysdir" || { echo "reads $sysdir, expected /usr/lib64/mozilla"; exit 1; }
    answer=$(su tester -c "printf %s \"{}\" | /usr/lib64/nulavio/nulavio-tools/bin/nulavio temporary api")
    [ "$answer" = "{\"error\": \"bad-request\"}" ] && echo "nulavio-tools: answer" || { echo "nulavio-tools: $answer"; exit 1; }
    # A distribution Firefox next to Nulavio (GHSA-95h5-h3m4-3jhv, #575): a stub at the path Fedora puts it, saying it is
    # Mozilla'"'"'s. The installed tools, without NULAVIO_ENGINE, must still resolve to the package'"'"'s own engine.
    mkdir -p /usr/lib64/firefox
    printf "#!/bin/sh\necho \"Mozilla Firefox 160.0\"\n" > /usr/lib64/firefox/firefox
    chmod 755 /usr/lib64/firefox/firefox
    [ "$(/usr/lib64/firefox/firefox --version)" = "Mozilla Firefox 160.0" ] || { echo "the Firefox stub does not answer"; exit 1; }
    su tester -c "env -u NULAVIO_ENGINE python3 -I /checks/engine_lookup_probe.py /usr/lib64/nulavio"
    # The diagnostics a package install can run (#470): its own engine, owned by the package, the codecs it recommends.
    su tester -c "nulavio-doctor --json" > /tmp/doctor.json || true
    python3 -I /checks/doctor_probe.py /usr/lib64/nulavio < /tmp/doctor.json
    test -f /usr/share/applications/nulavio.desktop && test -f /usr/share/icons/hicolor/128x128/apps/nulavio.png && echo "desktop entry and icons: present"
    # Automatic updates (#241), last: it removes the package.
    sh /checks/updates_probe.sh dnf -y -q remove nulavio
'
