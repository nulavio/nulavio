#!/bin/sh
# Check Nulavio's automatic updates on a clean package install (#241), as root inside the package check containers:
# they are off after the install, the helper turns them on and off, the units are valid where systemd-analyze is
# there, the update fails without Nulavio's repository and, on APT, when the refresh of its index fails, stopping there
# (an image where an updater without that fix would fail the same way is refused: #775), and removing the package takes
# the units away (the flag file stays, empty, read by nothing).
#
#   updates_probe.sh <command that removes the nulavio package>...
set -eu
flag=/etc/nulavio/automatic-updates
units=/usr/lib/systemd/system
helper=/usr/libexec/nulavio/automatic-updates
link=$units/timers.target.wants/nulavio-update.timer
shipped="$units/nulavio-update.timer $units/nulavio-update.service $helper /usr/libexec/nulavio/update-nulavio
/usr/share/polkit-1/actions/net.nulavio.automatic-updates.policy"
# The RPM also carries the key its automatic updates take signing keys from (APT has it in nulavio.sources).
if command -v rpm >/dev/null 2>&1 && rpm -q nulavio >/dev/null 2>&1; then
    shipped="$shipped /usr/share/nulavio/nulavio-packages.asc"
fi
fail() { echo "automatic updates: $*"; exit 1; }
for f in $shipped; do
    [ -e "$f" ] || fail "$f is missing"
done
[ "$(readlink "$link")" = ../nulavio-update.timer ] || fail "the timer's link is missing"
[ ! -e "$flag" ] || fail "on right after the install"
verified=""
if command -v systemd-analyze >/dev/null 2>&1; then
    systemd-analyze verify "$units/nulavio-update.timer" "$units/nulavio-update.service" || fail "systemd-analyze verify failed"
    verified=", units verified"
fi
# No systemd runs in the container: the helper says the timer starts at the next boot, and still sets the state.
[ "$("$helper" on 2>/dev/null)" = on ] && [ -f "$flag" ] && [ ! -s "$flag" ] || fail "on did not create $flag"
[ "$("$helper" off 2>/dev/null)" = off ] && [ ! -e "$flag" ] || fail "off did not remove $flag"
# What the service runs, with no Nulavio repository configured in the container: it refuses, and changes nothing. On a
# .deb install, an image that already has Nulavio's APT list, or a link at its place, would make this case, and the
# next one, check something else (an RPM install never reads that list).
deb=""
rpm -q nulavio >/dev/null 2>&1 || deb=1
list=/etc/apt/sources.list.d/nulavio.sources
if [ -n "$deb" ] && { [ -e "$list" ] || [ -L "$list" ]; }; then
    fail "$list is there before the checks: the image must not configure Nulavio's repository"
fi
# What the updater says goes in a private directory, as does APT's setting below: written as root after the browser
# has run as an unprivileged user, never at a fixed name in /tmp that the image or the earlier checks could hold (#775).
# The probe's wrapper of apt-get (below) goes with it, on every way out.
conf=$(mktemp -d)
wrapper=""
trap 'if [ -n "$wrapper" ]; then rm -f "$wrapper"; fi; rm -rf "$conf"' EXIT
out=$conf/update.out
before=$(rpm -q nulavio 2>/dev/null || dpkg-query -W -f='${Version}' nulavio)
if /usr/libexec/nulavio/update-nulavio >"$out" 2>&1; then
    fail "update-nulavio succeeded without Nulavio's repository: $(cat "$out")"
fi
after=$(rpm -q nulavio 2>/dev/null || dpkg-query -W -f='${Version}' nulavio)
[ "$before" = "$after" ] || fail "update-nulavio changed the package without Nulavio's repository"
# On APT, with Nulavio's list pointing at an address that refuses the connection: the failed refresh of its index fails
# the run (#713), instead of a warning and an install from the lists APT had before.
refresh=""
if [ -n "$deb" ]; then
    printf 'Types: deb\nURIs: http://127.0.0.1:9/apt\nSuites: stable\nComponents: main\n' >"$list"
    # Straight to that address, past any proxy the container got from podman (a proxy's 403 also fails the fetch, even
    # without Error-Mode=any), and with APT's messages in English for the checks below.
    printf 'Acquire::http::Proxy::127.0.0.1 "DIRECT";\n' >"$conf/direct.conf"
    # The same refresh as an updater without the #713 fix runs it, without APT::Update::Error-Mode=any: it has to only
    # warn. Where it fails by itself (that Error-Mode set in apt.conf.d, which APT reads after APT_CONFIG), such an
    # updater fails here as the fixed one does, and nothing below could tell them apart (#775).
    if ! APT_CONFIG="$conf/direct.conf" LC_ALL=C /usr/bin/apt-get -q update -o Dir::Etc::sourcelist="$list" \
        -o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=0 >"$out" 2>&1 ||
        ! grep -q "^W: Failed to fetch http://127.0.0.1:9/apt/" "$out"; then
        fail "a failed refresh of Nulavio's index did not only warn without update-nulavio's Error-Mode=any, so this image \
cannot tell an updater without the #713 fix apart from the fixed one: $(cat "$out")"
    fi
    # Every apt-get the updater runs, through a wrapper where its own PATH looks first: after the failed refresh it
    # stops, and does not go on to an install that could fail too (another APT process holding the lock) and give the
    # same exit (#775). An apt-get already at that place (or /usr/sbin a link to /usr/bin) is left alone, and refused.
    if [ -e /usr/sbin/apt-get ] || [ -L /usr/sbin/apt-get ]; then
        fail "/usr/sbin/apt-get is there before the checks: the probe cannot watch the apt-get calls of update-nulavio"
    fi
    wrapper=/usr/sbin/apt-get
    cat >"$wrapper" <<'EOF'
#!/bin/sh
printf '%s\n' "$*" >>"$NULAVIO_PROBE_CALLS"
exec /usr/bin/apt-get "$@"
EOF
    chmod 0755 "$wrapper"
    if NULAVIO_PROBE_CALLS="$conf/calls" APT_CONFIG="$conf/direct.conf" LC_ALL=C /usr/libexec/nulavio/update-nulavio \
        >"$out" 2>&1; then
        fail "update-nulavio succeeded when the refresh of Nulavio's index failed: $(cat "$out")"
    fi
    rm -f "$wrapper"
    wrapper=""
    # The refused connection to that address itself, not a proxy's answer for it (a proxy set for 127.0.0.1 in
    # apt.conf.d, read after APT_CONFIG, would win over the DIRECT setting).
    if ! grep -q "^E: Failed to fetch http://127.0.0.1:9/apt/" "$out" ||
        ! grep -qF "Could not connect to 127.0.0.1:9 (127.0.0.1). - connect (111: Connection refused)" "$out"; then
        fail "update-nulavio did not fail on the refresh of Nulavio's index: $(cat "$out")"
    fi
    # One apt-get, the refresh: none that the wrapper did not see, and no install after it.
    if [ "$(grep -c '' "$conf/calls" 2>/dev/null)" != 1 ] || ! grep -qw update "$conf/calls" ||
        grep -qw install "$conf/calls"; then
        fail "update-nulavio did not stop after the failed refresh of Nulavio's index; its apt-get calls: \
$(cat "$conf/calls" 2>/dev/null || echo none)"
    fi
    rm -f "$list"
    after=$(dpkg-query -W -f='${Version}' nulavio)
    [ "$before" = "$after" ] || fail "update-nulavio changed the package when the refresh of Nulavio's index failed"
    refresh=" or when the refresh of its index fails"
fi
"$helper" on >/dev/null 2>&1
"$@" >/dev/null 2>&1 || fail "removing the package failed"
for f in $shipped; do
    [ ! -e "$f" ] || fail "$f is still there after removal"
done
[ ! -L "$link" ] || fail "the timer's link is still there after removal"
[ -f "$flag" ] || fail "$flag went with the package"
echo "automatic updates: off after install, the helper turns them on and off$verified, update-nulavio refuses without Nulavio's repository$refresh; removal takes the units, leaves $flag"
