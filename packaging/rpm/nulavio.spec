# Nulavio, packaged from the Track B build (scripts/build/build_nulavio.sh) by
# scripts/release/make_rpm.sh in a disposable Fedora container. The engine is
# built from Mozilla's verified source release with Nulavio's patches; this
# spec only lays the built tree out on the system, owned by root, so programs
# running as the user cannot modify the browser (hardening.md, Guard R38).

%global nulavio_dir %{_libdir}/nulavio
# The tree is already stripped and carries its own libraries: no debuginfo,
# no automatic "Provides" for the private libraries (nothing else links to them).
%global debug_package %{nil}
%global __provides_exclude_from ^%{nulavio_dir}/.*$
%global __requires_exclude ^(libxul|libmoz.*|libnss3|libnssutil3|libsmime3|libssl3|libsoftokn3|libfreeblpriv3|libnspr4|libplc4|libplds4|liblgpllibs|libgkcodecs|libonnxruntime)\\.so.*$
%global __brp_strip %{nil}
%global __brp_strip_static_archive %{nil}
%global __brp_strip_comment_note %{nil}
%global __brp_mangle_shebangs %{nil}

Name:           nulavio
Version:        %{nulavio_version}
Release:        %{nulavio_release}%{?dist}
Summary:        Private, calm web browser built on the Gecko engine
# The browser is MPL-2.0. One data file in it is not: distribution/policies.json carries a modified copy of
# uBlock Origin's filter list registry, GPL-3.0-only, with the licence text and a notice of the change beside it
# (uBlock-Origin-LICENSE.txt, uBlock-Origin-NOTICE.txt); LICENSES.md lists it.
License:        MPL-2.0 AND GPL-3.0-only
URL:            https://nulavio.net
Source0:        nulavio-tree.tar
Source1:        nulavio.desktop
# Automatic updates (#241), off until the person turns them on in Nulavio: packaging/linux/updates/.
Source2:        nulavio-update.timer
Source3:        nulavio-update.service
Source4:        automatic-updates
Source5:        update-nulavio
Source6:        net.nulavio.automatic-updates.policy
# The repository's public key (site/keys/nulavio-packages.asc): the automatic updates take signing keys from this
# file only, never from the repository file's gpgkey address.
Source7:        nulavio-packages.asc
ExclusiveArch:  x86_64

# The Nulavio tools (Vault, AI Bridge, temporary profiles) run on the system Python.
Requires:       python3 >= 3.12
Requires:       util-linux
Requires:       hicolor-icon-theme
# Protected profiles: encryption (libsodium) and storage (gocryptfs on FUSE).
# The system's codec library: the engine loads it at run time for AAC, and for Opus and FLAC in MP4. Fedora's
# own firefox recommends it too (through ffmpeg-free). A system with RPM Fusion's ffmpeg-libs has it already (#377).
Recommends:     libavcodec-free
Recommends:     libsodium
Recommends:     gocryptfs
Recommends:     fuse3
# Turning automatic updates on asks for the administrator's password through polkit (pkexec).
Recommends:     polkit

%description
Nulavio is a browser for Linux that keeps your data with you: tracking
protection in its strict setting, uBlock Origin from the start, HTTPS-Only,
no telemetry, separate profiles, encrypted profiles at rest, and an AI
Bridge whose permissions you decide. On its own, the browser contacts no
Nulavio server.

%prep
%setup -q -c -T
tar -xf %{SOURCE0}

%build
# Built by scripts/build/build_nulavio.sh (Mozilla's source release, Nulavio's patches).

%install
mkdir -p %{buildroot}%{nulavio_dir} %{buildroot}%{_bindir}
cp -a nulavio/. %{buildroot}%{nulavio_dir}/
# The launcher entry runs the engine from its fixed place; profiles stay in the user's home.
cat > %{buildroot}%{_bindir}/nulavio <<'SH'
#!/bin/sh
exec %{nulavio_dir}/nulavio "$@"
SH
chmod 0755 %{buildroot}%{_bindir}/nulavio
# The diagnostics (#470): `nulavio` alone stays the browser; this runs the doctor of the tools the browser carries,
# for the engine this package installed.
cat > %{buildroot}%{_bindir}/nulavio-doctor <<'SH'
#!/bin/sh
NULAVIO_ENGINE=%{nulavio_dir}/nulavio
export NULAVIO_ENGINE
exec %{nulavio_dir}/nulavio-tools/bin/nulavio doctor "$@"
SH
chmod 0755 %{buildroot}%{_bindir}/nulavio-doctor
install -Dm0644 %{SOURCE1} %{buildroot}%{_datadir}/applications/nulavio.desktop
for size in 16 32 48 64 128; do
  install -Dm0644 nulavio/browser/chrome/icons/default/default${size}.png \
    %{buildroot}%{_datadir}/icons/hicolor/${size}x${size}/apps/nulavio.png
done
# Automatic updates (#241). The timer is enabled by its own link in the package, not by a script at install, and
# runs only while /etc/nulavio/automatic-updates exists, which only the polkit helper creates.
install -Dm0644 %{SOURCE2} %{buildroot}/usr/lib/systemd/system/nulavio-update.timer
install -Dm0644 %{SOURCE3} %{buildroot}/usr/lib/systemd/system/nulavio-update.service
mkdir -p %{buildroot}/usr/lib/systemd/system/timers.target.wants
ln -s ../nulavio-update.timer %{buildroot}/usr/lib/systemd/system/timers.target.wants/nulavio-update.timer
install -Dm0755 %{SOURCE4} %{buildroot}/usr/libexec/nulavio/automatic-updates
install -Dm0755 %{SOURCE5} %{buildroot}/usr/libexec/nulavio/update-nulavio
install -Dm0644 %{SOURCE6} %{buildroot}%{_datadir}/polkit-1/actions/net.nulavio.automatic-updates.policy
install -Dm0644 %{SOURCE7} %{buildroot}%{_datadir}/nulavio/nulavio-packages.asc

%files
%license nulavio/LICENSE*
%{nulavio_dir}
%{_bindir}/nulavio
%{_bindir}/nulavio-doctor
%{_datadir}/applications/nulavio.desktop
%{_datadir}/icons/hicolor/*/apps/nulavio.png
/usr/lib/systemd/system/nulavio-update.timer
/usr/lib/systemd/system/nulavio-update.service
/usr/lib/systemd/system/timers.target.wants/nulavio-update.timer
/usr/libexec/nulavio
%{_datadir}/polkit-1/actions/net.nulavio.automatic-updates.policy
%{_datadir}/nulavio

%changelog
* Mon Oct 26 2026 Caio Barbieri <caio@lombello.com> - %{nulavio_version}-%{nulavio_release}
- Packaged from the Track B build.
