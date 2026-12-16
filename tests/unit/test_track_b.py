"""Track B (source build) inputs: mozconfig, patch stack, branding."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "build"))
sys.path.insert(0, str(ROOT / "scripts" / "upstream"))
sys.path.insert(0, str(ROOT / "tests" / "lib"))

import apply_patches  # noqa: E402
import fetch_firefox_l10n  # noqa: E402
import make_distribution  # noqa: E402
import make_tools  # noqa: E402
import refresh_extensions_lock  # noqa: E402
from child_env import child_env  # noqa: E402


MOZCONFIG = ROOT / "browser" / "build" / "mozconfig"
BRANDING = ROOT / "browser" / "branding" / "nulavio"
FORBIDDEN_OPTIONS = (
    "--disable-sandbox",
    "--enable-debug",
    "--disable-fission",
    "MOZ_REQUIRE_SIGNING=0",
    "--with-unsigned-addon-scopes",
    "--enable-official-branding",  # Mozilla trademarks
)


def active_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]


class MozconfigTest(unittest.TestCase):
    def setUp(self):
        self.lines = active_lines(MOZCONFIG.read_text())

    def test_required_options(self):
        for required in (
            "ac_add_options --with-branding=browser/branding/nulavio",
            "ac_add_options MOZ_REQUIRE_SIGNING=1",
            "ac_add_options --with-app-name=nulavio",
            "ac_add_options --enable-release",
            # System native-messaging hosts are in /usr/lib64/mozilla on Fedora (Nulavio Connect).
            "ac_add_options --libdir=/usr/lib64",
        ):
            self.assertIn(required, self.lines)

    def test_link_time_optimisation_is_cross_language_and_rust_is_not_asked_for_its_own(self):
        """#364: the release build optimises C++ and Rust across each other at the link. rustc refuses its own
        -Clto together with the -Cembed-bitcode=no Cargo passes for such a build ("options `-C embed-bitcode=no`
        and `-C lto` are incompatible", tried with the build image's rustc), so the line that asked for thin
        Rust LTO must not be in the release mozconfig."""
        self.assertIn("ac_add_options --enable-lto=cross", self.lines)
        self.assertFalse([line for line in self.lines if "CARGO_RUSTCFLAGS" in line or "-Clto" in line], self.lines)

    def test_the_variants_without_cross_lto_keep_rust_lto_thin(self):
        """Without cross-language LTO the release default is a fat pass over gkrust, which does not fit the build
        laptop. Only "export" lines reach the makefiles that run Cargo: without the word the build silently goes
        back to the fat pass (seen on 2026-11-09). A later option wins over an earlier one, as in autoconf."""
        build = ROOT / "browser" / "build"
        for name in ("mozconfig.no-lto", "mozconfig.asan"):
            with self.subTest(variant=name):
                lines = [line for line in (build / name).read_text(encoding="utf-8").splitlines() if not line.startswith("#")]
                self.assertIn("ac_add_options --disable-lto", lines)
                self.assertIn('mk_add_options "export CARGO_RUSTCFLAGS=-Clto=thin"', lines)
        # A variant is never a release.
        rehearsal = (ROOT / "scripts" / "release" / "rehearse_release.sh").read_text(encoding="utf-8")
        self.assertIn("[[ -z ${NULAVIO_MOZCONFIG_EXTRA:-} ]]", rehearsal)

    def test_no_weakening_or_mozilla_branding(self):
        joined = "\n".join(self.lines)
        for option in FORBIDDEN_OPTIONS:
            self.assertNotIn(option, joined)

    def test_secrets_never_committed(self):
        for line in self.lines:
            if "keyfile" in line:
                self.assertRegex(line, r"keyfile=/run/secrets/", "API keys must come from a secret mount")
        self.assertIn(
            "ac_add_options --with-google-safebrowsing-api-keyfile=/run/secrets/google-safebrowsing.key",
            self.lines,
            "the Safe Browsing key must be wired from the secret mount",
        )

    def test_build_script_requires_safe_browsing_key(self):
        script = (ROOT / "scripts" / "build" / "build_nulavio.sh").read_text()
        self.assertIn("/run/secrets/google-safebrowsing.key:ro", script, "key must be mounted read-only")
        self.assertIn("NULAVIO_ALLOW_NO_SAFEBROWSING_KEY", script, "building without a key must be an explicit opt-out")
        self.assertRegex(script, r"missing Google Safe Browsing key[^\n]*\n[^\n]*\n\s*exit 2", "missing key must fail")

    def test_no_api_key_material_in_repo(self):
        pattern = re.compile(r"AIza[0-9A-Za-z_-]{35}")
        offenders = []
        for path in ROOT.rglob("*"):
            if ".git" in path.parts or not path.is_file() or path.stat().st_size > 2_000_000:
                continue
            try:
                if pattern.search(path.read_text(encoding="utf-8")):
                    offenders.append(str(path.relative_to(ROOT)))
            except (UnicodeDecodeError, OSError):
                continue
        self.assertEqual(offenders, [], "Google API key material committed")


class NetworkingCheckRecordTest(unittest.TestCase):
    """#430: the engine pin may only name a release whose Rust code passed the engine's networking check.

    A cross-language or sanitised build skips that check (Rust code must import no networking function), so
    it is made on a build that can be read, the mozconfig.no-lto variant, by scripts/build/networking_check.py,
    which writes this record. A pull request that moves the pin fails here until the record names the new
    release: run `scripts/release/rehearse_release.sh --precheck <version>` (autobuild.py does it by itself)."""

    def setUp(self):
        build = MOZCONFIG.parent
        self.engine = json.loads((build / "engine.json").read_text())
        self.record = json.loads((build / "networking-check.json").read_text())

    def test_the_record_names_the_pinned_release(self):
        how_to = (
            f"Firefox {self.engine['firefox']} is pinned, but browser/build/networking-check.json is about "
            f"{self.record.get('firefox')}: run scripts/release/rehearse_release.sh --precheck {self.engine['firefox']} "
            "(it builds the variant, reads the Rust library and writes the record)"
        )
        self.assertEqual(
            (self.record.get("firefox"), self.record.get("source_sha256")),
            (self.engine["firefox"], self.engine["source_sha256"]),
            how_to,
        )

    def test_the_record_was_read_with_this_trees_mozconfig_and_patch_stack(self):
        # A patch added or changed, or a configure option, can change which Rust code is compiled: the record
        # is good only for the inputs it was read with. Changing one of them needs a new reading, by
        # `rehearse_release.sh --precheck`, or by networking_check.py --write after a build of the variant. A
        # record the maintainer accepted without a reading is bound the same way: it was accepted for these inputs.
        sys.path.insert(0, str(ROOT / "scripts" / "build"))
        import networking_check

        self.assertEqual(
            self.record.get("built_with"),
            networking_check.repository_inputs(ROOT),
            "browser/build/mozconfig, mozconfig.no-lto or the patch stack changed since networking-check.json was written",
        )

    def test_the_record_is_a_result_or_the_maintainers_word(self):
        self.assertIn(self.record.get("result"), ("passed", "accepted"))
        self.assertRegex(self.record.get("checked", ""), r"^\d{4}-\d{2}-\d{2}$")
        self.assertGreater(len(self.record.get("how", "")), 20)
        if self.record["result"] == "accepted":  # not run: only on the maintainer's recorded word
            self.assertRegex(self.record.get("accepted_in", ""), r"^#\d+$")
        else:
            # The script's own wording and what it read. Still a statement by whoever ran it (R79): what CI
            # checks is that it names the pinned release, and the review of its pull request is the control.
            self.assertIn("networking_check.py", self.record["how"])
            self.assertRegex(self.record.get("library_sha256", ""), r"^[0-9a-f]{64}$")

    def test_the_variant_that_can_be_read_stays_readable(self):
        variant = active_lines((MOZCONFIG.parent / "mozconfig.no-lto").read_text())
        self.assertIn("ac_add_options --disable-lto", variant)  # no cross-language LTO: Rust keeps its own
        self.assertIn('mk_add_options "export CARGO_RUSTCFLAGS=-Clto=thin"', variant)
        self.assertFalse([line for line in variant if "sanitizer" in line or "--enable-debug" in line], variant)


class BrandingPrefsTest(unittest.TestCase):
    def test_restores_official_devtools_defaults(self):
        # Without MOZILLA_OFFICIAL the engine enables the privileged Browser Console and
        # remote debugging by default (modules/libpref/init/all.js).
        text = (BRANDING / "pref" / "firefox-branding.js").read_text()
        for pref in (
            "devtools.chrome.enabled",
            "devtools.debugger.remote-enabled",
            "browser.dom.window.dump.enabled",
            "devtools.console.stdout.chrome",
        ):
            self.assertIn(f'pref("{pref}", false, sticky);', text)
        self.assertIn('pref("devtools.selfxss.count", 0);', text)

    def test_safe_browsing_lists_match_what_the_key_can_fetch(self):
        text = (BRANDING / "pref" / "firefox-branding.js").read_text()
        lists = re.search(r'pref\("browser\.safebrowsing\.provider\.google5\.lists", "([^"]+)"\)', text)
        self.assertIsNotNone(lists)
        names = lists.group(1).split(",")
        for required in ("googpub-phish-proto", "goog-malware-proto", "goog-unwanted-proto", "goog-harmful-proto"):
            self.assertIn(required, names)
        for unavailable in ("goog-badbinurl-proto", "goog-downloadwhite-proto"):
            self.assertNotIn(unavailable, names, "one unavailable list makes the whole batch update fail")


class LocalizationTest(unittest.TestCase):
    REV = "1e95d1c5f519c3fbde715345ae7beb56a2c79077"

    def source(self, changesets: dict) -> Path:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "browser" / "locales").mkdir(parents=True)
        (tmp / "browser" / "locales" / "l10n-changesets.json").write_text(json.dumps(changesets))
        return tmp

    def test_revision_comes_from_the_verified_source(self):
        src = self.source({"pt-BR": {"platforms": ["linux64"], "revision": self.REV}})
        self.assertEqual(fetch_firefox_l10n.revisions(src, ["pt-BR"]), {"pt-BR": self.REV})

    def test_rejects_unknown_unshipped_or_malformed_input(self):
        src = self.source(
            {
                "pt-BR": {"platforms": ["win64"], "revision": self.REV},
                "de": {"platforms": ["linux64"], "revision": "main"},
            }
        )
        for locales in (["pt-BR"], ["de"], ["xx"], ["../etc"]):
            with self.subTest(locales=locales), self.assertRaises(SystemExit):
                fetch_firefox_l10n.revisions(src, locales)

    def test_brand_translation_matches_english_ids_and_keeps_the_name(self):
        def ids(path: Path) -> set[str]:
            lines = path.read_text().splitlines()
            return {line.split("=")[0].strip() for line in lines if "=" in line and not line.startswith("#")}

        en = BRANDING / "locales" / "en-US"
        pt = ROOT / "browser" / "l10n" / "pt-BR" / "browser" / "branding" / "nulavio"
        self.assertEqual(ids(en / "brand.ftl"), ids(pt / "brand.ftl"))
        self.assertEqual(ids(en / "brand.properties"), ids(pt / "brand.properties"))
        for line in (pt / "brand.ftl").read_text().splitlines():
            if line.startswith("-"):
                self.assertTrue(line.endswith("= Nulavio"), line)

    def test_branding_strings_are_localizable_and_follow_the_os(self):
        jar = (BRANDING / "locales" / "jar.mn").read_text()
        self.assertIn("(%*.ftl)", jar)
        self.assertIn("(%brand.properties)", jar)
        self.assertIn('pref("intl.locale.requested", "");', (BRANDING / "pref" / "firefox-branding.js").read_text())

    def test_build_packages_the_locales(self):
        script = (ROOT / "scripts" / "build" / "build_nulavio.sh").read_text()
        self.assertIn("fetch_firefox_l10n.py", script)
        self.assertIn("package-multi-locale --locales en-US", script)


# Rust code, and the build files that decide which Rust code is compiled, how it is linked and
# whether the engine's networking check runs.
RUST_PATH = re.compile(
    r"(\.rs|(^|/)Cargo\.(toml|lock)|(^|/)\.cargo/.*)$|^third_party/rust/|^toolkit/library/rust/|^build/rust/"
    r"|^build/moz\.configure/(rust|lto-pgo)\.configure$|^config/makefiles/rust\.mk$|^build/mozconfig\.rust$"
    r"|^python/mozbuild/mozbuild/(rust_commands\.py|frontend/emitter\.py|action/(run_cargo|check_binary)\.py)$"
)


def patch_paths(text: str) -> set[str]:
    """Every path a patch names, whatever its first component is called (git apply -p1 strips any):
    the ---/+++ lines, git's "diff --git" line, and its rename and copy headers."""
    paths = set(re.findall(r'(?m)^(?:---|\+\+\+) "?(?!/dev/null)[^/\s"]+/([^\s"]+)', text))
    for old, new in re.findall(r'(?m)^diff --git "?[^/\s"]+/([^\s"]+)"? "?[^/\s"]+/([^\s"]+)"?$', text):
        paths |= {old, new}
    paths |= set(re.findall(r'(?m)^(?:rename|copy) (?:from|to) "?([^\s"]+)"?$', text))
    return paths


class PatchStackTest(unittest.TestCase):
    def test_series_is_documented(self):
        # No cap on the count: ADR 0001 follows Release past ten patches (decided 2026-11-14).
        patches = apply_patches.series()
        self.assertTrue(patches)
        for patch_file in patches:
            with self.subTest(patch=patch_file.name):
                self.assertTrue(patch_file.is_file())
                text = patch_file.read_text()
                self.assertRegex(text, r"(?m)^Owner: ")
                self.assertRegex(text, r"(?m)^Upstream: ")
                self.assertRegex(patch_file.name, r"^\d{4}-[a-z0-9-]+\.patch$")
                self.assertNotRegex(text, r"(?m)^[-+].*(security\.sandbox|MOZ_DISABLE_.*SANDBOX|xpinstall\.signatures)")

    def test_no_patch_touches_rust_code(self):
        # The networking check's record (#430) is about Mozilla's Rust code at the pinned release. It only
        # covers what ships if Nulavio's patches change none of it, nor the build files that decide which Rust
        # code is compiled and whether the check can run. A patch that needs Rust: say so in
        # docs/security/residual-risks.md, and have the pre-check read a build with the patch, before changing this.
        for patch_file in apply_patches.series():
            with self.subTest(patch=patch_file.name):
                text = patch_file.read_text()
                touched = patch_paths(text)
                self.assertTrue(touched, "no path read from the patch")
                self.assertEqual(sorted(path for path in touched if RUST_PATH.search(path)), [])
                # A rename, a copy or a binary hunk can carry a file past a reading of the path lines.
                self.assertNotRegex(text, r"(?m)^(rename|copy) (from|to) |^GIT binary patch$|^Binary files .* differ$")

    def test_the_rust_guard_reads_every_kind_of_patch_header(self):
        self.assertEqual(patch_paths("--- a/dom/x.cpp\n+++ b/dom/x.cpp\n"), {"dom/x.cpp"})
        self.assertEqual(patch_paths("--- /dev/null\n+++ b/servo/new.rs\n"), {"servo/new.rs"})
        self.assertEqual(patch_paths("--- old/servo/lib.rs\n+++ new/servo/lib.rs\n"), {"servo/lib.rs"})  # not a/ and b/
        quoted = '--- "a/servo/components/style/lib.rs"\n+++ "b/servo/components/style/lib.rs"\n'  # as git quotes a path
        self.assertEqual(patch_paths(quoted), {"servo/components/style/lib.rs"})
        self.assertEqual(patch_paths('diff --git "a/Cargo.lock" "b/Cargo.lock"\n'), {"Cargo.lock"})
        self.assertRegex("python/mozbuild/mozbuild/frontend/emitter.py", RUST_PATH)  # it picks the Rust features
        git = "diff --git a/old/lib.rs b/new/lib.txt\nsimilarity index 100%\nrename from old/lib.rs\nrename to new/lib.txt\n"
        self.assertEqual(patch_paths(git), {"old/lib.rs", "new/lib.txt"})
        self.assertEqual(patch_paths("diff --git x/Cargo.lock y/Cargo.lock\nGIT binary patch\n"), {"Cargo.lock"})
        for path in ("servo/components/style/lib.rs", "Cargo.lock", "toolkit/library/rust/Cargo.toml",
                     "third_party/rust/x/y.c", ".cargo/config.toml.in", "build/rust/x/build.rs",
                     "toolkit/library/rust/gkrust-features.mozbuild", "build/moz.configure/rust.configure",
                     "build/moz.configure/lto-pgo.configure", "config/makefiles/rust.mk",
                     "python/mozbuild/mozbuild/action/run_cargo.py", "python/mozbuild/mozbuild/action/check_binary.py",
                     "python/mozbuild/mozbuild/rust_commands.py"):  # fmt: skip
            self.assertRegex(path, RUST_PATH)
        for path in ("dom/base/nsFoo.cpp", "browser/Cargo.tomlx", "docs/a.rst", "third_party/rustx/a.c", "browser/moz.configure"):
            self.assertNotRegex(path, RUST_PATH)


CONF = 'line1\nvendor = "Mozilla"\nappid = "x"\ndevtools = "all"\n'
# Two patches on neighbouring lines of one file, like 0001 (vendor) and 0009 (User-Agent name)
# in browser/moz.configure: with the second applied, the first neither reverses nor applies alone.
VENDOR = """--- a/conf.txt
+++ b/conf.txt
@@ -1,4 +1,4 @@
 line1
-vendor = "Mozilla"
+vendor = "Nulavio"
 appid = "x"
 devtools = "all"
"""
UA_NAME = """--- a/conf.txt
+++ b/conf.txt
@@ -1,4 +1,5 @@
 line1
 vendor = "Nulavio"
+ua = "Firefox"
 appid = "x"
 devtools = "all"
"""
BOTH = 'line1\nvendor = "Nulavio"\nua = "Firefox"\nappid = "x"\ndevtools = "all"\n'


class ApplyPatchesTest(unittest.TestCase):
    """A tree an earlier build patched is built again (the release rehearsal on 2026-11-10 stopped here)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nv-patches-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.source = self.tmp / "src"
        self.source.mkdir()
        (self.source / "conf.txt").write_text(CONF)
        self.patches = []
        for name, text in (("0001-vendor.patch", VENDOR), ("0002-ua-name.patch", UA_NAME)):
            (self.tmp / name).write_text(text)
            self.patches.append(self.tmp / name)

    def run_series(self):
        lines = []
        apply_patches.apply_series(self.source, self.patches, log=lines.append)
        return lines

    def test_fresh_tree_gets_the_whole_series(self):
        self.assertEqual(self.run_series(), ["+ 0001-vendor.patch", "+ 0002-ua-name.patch"])
        self.assertEqual((self.source / "conf.txt").read_text(), BOTH)

    def test_a_patched_tree_is_left_as_it_is(self):
        self.run_series()
        self.assertEqual(self.run_series(), ["= 0001-vendor.patch (already applied)", "= 0002-ua-name.patch (already applied)"])
        self.assertEqual((self.source / "conf.txt").read_text(), BOTH)
        # Checked on its own, the first patch neither reverses nor applies: the old check stopped here.
        self.assertFalse(apply_patches.patch(self.source, self.patches[0], "--reverse", "--check"))
        self.assertFalse(apply_patches.patch(self.source, self.patches[0], "--check"))

    def test_a_tree_with_the_head_of_the_series_gets_the_rest(self):
        self.assertTrue(apply_patches.patch(self.source, self.patches[0]))
        self.assertEqual(self.run_series(), ["= 0001-vendor.patch (already applied)", "+ 0002-ua-name.patch"])
        self.assertEqual((self.source / "conf.txt").read_text(), BOTH)

    def test_a_patch_that_does_not_fit_stops_the_build(self):
        (self.source / "conf.txt").write_text(CONF.replace("appid", "app_id"))
        with self.assertRaises(SystemExit):
            self.run_series()


class BrandingTest(unittest.TestCase):
    def test_names_are_nulavio(self):
        ftl = (BRANDING / "locales" / "en-US" / "brand.ftl").read_text()
        for key in ("-brand-shorter-name", "-brand-short-name", "-brand-full-name", "-brand-product-name"):
            self.assertRegex(ftl, rf"(?m)^{key} = Nulavio$")
        props = (BRANDING / "locales" / "en-US" / "brand.properties").read_text()
        self.assertNotRegex(props, r"(?i)firefox|nightly")
        self.assertIn("MOZ_APP_DISPLAYNAME=Nulavio", (BRANDING / "configure.sh").read_text())

    def test_no_mozilla_marks_outside_the_disclaimer(self):
        for path in BRANDING.rglob("*"):
            if path.is_dir() or path.name in {"moz.build", "jar.mn"}:
                continue
            for line in active_lines(path.read_text()):
                if line.startswith(("//", "/*", "*")) or "Source Code Form" in line or "mozilla.org/MPL" in line:
                    continue
                if "not affiliated with Mozilla" in line or "Gecko engine by Mozilla" in line:
                    continue
                with self.subTest(file=str(path.relative_to(ROOT)), line=line):
                    self.assertNotRegex(line, r"(?i)\bfirefox\b|\bnightly\b")

    def test_self_xss_gate_stays_on(self):
        prefs = (BRANDING / "pref" / "firefox-branding.js").read_text()
        self.assertIn('pref("devtools.selfxss.count", 0);', prefs)

    @unittest.skipUnless(shutil.which("magick"), "ImageMagick not installed")
    def test_generator_produces_every_jar_entry(self):
        import make_branding

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nulavio"
            make_branding.build(target)
            jar = (target / "content" / "jar.mn").read_text()
            for match in re.finditer(r"^\s+content/branding/(\S+)(?:\s+\((\S+)\))?", jar, re.M):
                source = match.group(2) or match.group(1)
                with self.subTest(entry=match.group(1)):
                    self.assertTrue((target / "content" / source).resolve().exists(), source)
            for size in (16, 32, 48, 64, 128):
                self.assertTrue((target / f"default{size}.png").exists())


class DistributionTest(unittest.TestCase):
    def test_ini_contains_seed_prefs_as_defaults(self):
        ini = make_distribution.distribution_ini()
        self.assertIn("[Preferences]", ini)
        self.assertIn("dom.security.https_only_mode=true", ini)
        # Only works as a user value; the Shell sets it once per profile (NulavioPrivacy.seedDefaults).
        self.assertNotIn("browser.contentblocking.category", ini)
        shell = (ROOT / "browser" / "shell" / "modules" / "NulavioPrivacy.sys.mjs").read_text(encoding="utf-8")
        self.assertIn('Services.prefs.setStringPref("browser.contentblocking.category", "strict")', shell)
        self.assertNotIn("@STARTPAGE_URL@", ini)
        self.assertNotRegex(ini, r"(?m)^security\.sandbox|^xpinstall\.signatures")

    def test_policies_install_pinned_filter_without_forcing(self):
        data = make_distribution.policies()
        settings = data["policies"]["ExtensionSettings"]
        self.assertEqual(list(settings), ["uBlock0@raymondhill.net"])
        ublock = settings["uBlock0@raymondhill.net"]
        self.assertEqual(ublock["installation_mode"], "normal_installed", "users must be able to disable it")
        self.assertTrue(ublock["install_url"].startswith("https://addons.mozilla.org/"))
        self.assertTrue(ublock["private_browsing"])
        self.assertNotIn("*", settings, "do not block user-installed extensions by default")

    # #624, #643: the policy named the pinned file but passed neither its SHA-256 nor its version, so the build's
    # first install of uBlock Origin was checked for Mozilla's signature and the ID only, while the documents said
    # it was pinned by SHA-256. Engine patch 0017 reads these two keys.
    PATCH_0017 = ROOT / "browser" / "patches" / "0017-policies-an-extensions-first-install-is-bound-to-a-hash-and-version.patch"

    def test_policies_bind_the_first_install_to_the_lock(self):
        lock = make_distribution.extensions.load_lock()["ublock-origin"]
        ublock = make_distribution.policies()["policies"]["ExtensionSettings"][lock.id]
        self.assertEqual(ublock["install_url"], lock.url)
        self.assertEqual(ublock["install_hash"], f"sha256:{lock.sha256}")
        self.assertEqual(ublock["install_version"], lock.version)
        # The form the patch's schema accepts: anything else makes the engine drop the whole entry.
        self.assertRegex(ublock["install_hash"], r"\Asha256:[0-9a-f]{64}\Z")
        # Policy, then the digests the Shell compares the policies in effect with (make_distribution --own-policies).
        own = json.loads((ROOT / "browser" / "shell" / "shared" / "own-policies.json").read_text(encoding="utf-8"))
        self.assertEqual(own, make_distribution.own_policies())

    def test_patch_0017_passes_the_policys_hash_and_version(self):
        """The keys the policy writes are the ones the patch adds to the schema and hands to the install.

        The engine's validator strips keys its schema does not name (allowAdditionalProperties), so a key the
        schema hunk lacks would be dropped without a word and the install would go on without the check."""
        self.assertIn(self.PATCH_0017, apply_patches.series())
        text = self.PATCH_0017.read_text(encoding="utf-8")
        added = "\n".join(line[1:] for line in text.splitlines() if line.startswith("+") and not line.startswith("+++"))
        files = re.findall(r"(?m)^\+\+\+ b/(\S+)", text)
        self.assertEqual(
            files,
            [
                "browser/components/enterprisepolicies/Policies.sys.mjs",
                "browser/components/enterprisepolicies/schemas/policies-schema.json",
            ],
        )
        lock = make_distribution.extensions.load_lock()["ublock-origin"]
        ublock = make_distribution.policies()["policies"]["ExtensionSettings"][lock.id]
        for key, option in (("install_hash", "hash"), ("install_version", "version")):
            with self.subTest(key=key):
                self.assertIn(key, ublock)
                self.assertIn(f'"{key}": {{', added)
                self.assertIn(f"{option}: extensionSettings[extensionID].{key},", added)
        schema = re.search(r'"install_hash": \{\s*"type": "string",\s*"pattern": "(.+)"\s*\}', added)
        self.assertIsNotNone(schema, "the schema hunk gives install_hash a pattern")
        self.assertRegex(ublock["install_hash"], json.loads(f'"{schema.group(1)}"'))
        self.assertNotRegex(f"sha256:{lock.sha256.upper()}", json.loads(f'"{schema.group(1)}"'))
        # Nothing the patch adds turns a check off: no flag, no pref, no removed line.
        self.assertNotRegex(text, r"(?m)^-(?!--)")

    def test_the_documents_say_what_the_first_install_is_bound_to(self):
        # #624: "a test that fails if policies.json and the docs disagree about what is pinned". Each document that
        # says the build's first install is pinned names the keys that pin it, and the policy carries them.
        ublock = make_distribution.policies()["policies"]["ExtensionSettings"]["uBlock0@raymondhill.net"]
        self.assertIn("install_hash", ublock)
        self.assertIn("install_version", ublock)
        for name in (
            "docs/security/threat-model.md",
            "docs/architecture/extension-model.md",
            "docs/security/hardening.md",
            "docs/security/residual-risks.md",
            "browser/distribution/extensions.lock.json",
        ):
            with self.subTest(document=name):
                text = (ROOT / name).read_text(encoding="utf-8")
                self.assertIn("patch 0017", text)
        lock = json.loads((ROOT / "browser" / "distribution" / "extensions.lock.json").read_text(encoding="utf-8"))
        self.assertIn("install_hash", lock["comment"])

    def test_review_i5_says_what_each_extension_install_checks(self):
        # #1553, #624: REVIEW.md I5 said every extension XPI was pinned "by SHA-256, size, AMO host and Mozilla
        # signature", but each path that installs one checks a different part. I5 names each path and what it
        # checks, and each claim is read here from the code it describes.
        review = (ROOT / "REVIEW.md").read_text(encoding="utf-8")
        i5 = review[review.index("**I5-supply-chain.**") : review.index("**I6-patch-policy.**")].splitlines()
        start = next(n for n, line in enumerate(i5) if line.startswith("- extension XPIs"))
        self.assertIn("with permission changes reviewed", i5[start])
        self.assertIn("the Nulavio build installs only files Mozilla signed", i5[start])
        self.assertIn("ac_add_options MOZ_REQUIRE_SIGNING=1", MOZCONFIG.read_text(encoding="utf-8").splitlines())
        # Another engine (the launcher on a system Firefox) is not built with that flag: its Guard reads the pref.
        self.assertIn("`xpinstall.signatures.required`", i5[start])
        rules = json.loads((ROOT / "browser" / "config" / "guard-rules.json").read_text(encoding="utf-8"))["rules"]
        self.assertIn(("xpinstall.signatures.required", False), {(r.get("pref"), r.get("value")) for r in rules})
        paths = {}
        for line in i5[start + 1 :]:
            if not line.startswith("  - "):
                break
            key = next(k for k in ("`extensions.py`", "patch 0017", "`NulavioPasswords.sys.mjs`", "language pack") if k in line)
            paths[key] = line
        self.assertEqual(len(paths), 4, paths)

        launcher = (ROOT / "launcher" / "nulavio_launcher" / "extensions.py").read_text(encoding="utf-8")
        for said, code in (
            ("SHA-256", "digest.hexdigest() != entry.sha256"),
            ("size", "received != entry.size"),
            ("host allow-list", "final.hostname not in ALLOWED_HOSTS"),
            ("redirects", "class _NoCrossHostRedirect"),
        ):
            with self.subTest(path="launcher", said=said):
                self.assertIn(said, paths["`extensions.py`"])
                self.assertIn(code, launcher)

        policy = make_distribution.policies()["policies"]["ExtensionSettings"][self.UBLOCK]
        patch = self.PATCH_0017.read_text(encoding="utf-8")
        for said, key, option in (("SHA-256", "install_hash", "hash"), ("version", "install_version", "version")):
            with self.subTest(path="policy", said=said):
                self.assertIn(said, paths["patch 0017"])
                self.assertIn(key, policy)
                self.assertIn(f"+                  {option}: extensionSettings[extensionID].{key},", patch)
        self.assertIn("add-on ID", paths["patch 0017"])
        self.assertIn(" id: extensionID,", patch)

        source = (ROOT / "browser" / "shell" / "modules" / "NulavioPasswords.sys.mjs").read_text(encoding="utf-8")
        call = source[source.index("AddonManager.getInstallForURL(pinned.url, {") :]
        call = call[: call.index("});")]
        self.assertIn("hash: `sha256:${pinned.sha256}`,", call)
        self.assertIn("version: pinned.version,", call)
        # #1556: the lock's add-on ID goes to the engine too, which refuses another ID before it installs anything
        # (AddonInstall.loadManifest, ERROR_INCORRECT_ID); the comparison after the install is only a second check.
        self.assertIn("id: pinned.id,", call)
        self.assertIn("addon.id !== pinned.id", source)
        for said in ("SHA-256", "version", "add-on ID, which the engine checks before the install"):
            with self.subTest(path="shell", said=said):
                self.assertIn(said, paths["`NulavioPasswords.sys.mjs`"])
        self.assertNotIn("after the install", paths["`NulavioPasswords.sys.mjs`"])

        # Neither engine path compares the size on its own (a file of another size has another SHA-256).
        self.assertNotIn("size", call)
        for key in ("patch 0017", "`NulavioPasswords.sys.mjs`"):
            self.assertNotIn("size", paths[key])

        engine = (ROOT / "launcher" / "nulavio_launcher" / "engine.py").read_text(encoding="utf-8")
        self.assertIn('candidate = engine.path.parent / "langpacks" /', engine)
        self.assertIn("not downloaded", paths["language pack"])

    def test_the_documents_agree_on_whether_the_pin_was_seen_on_a_build(self):
        # The engine's refusal of a file that differs was read in the Firefox source; test_content_filter_pin is
        # what sees it on a build. Each line that names that test says the same about whether it has run, so that
        # one document does not state as seen what another says is not yet verified.
        not_run = re.compile(r"(?i)not yet (?:been )?run|not verified on a build yet")
        said = {}
        for name in (
            "docs/security/changelog.md",
            "docs/architecture/extension-model.md",
            "docs/security/threat-model.md",
            "docs/security/hardening.md",
            "docs/security/residual-risks.md",
        ):
            text = (ROOT / name).read_text(encoding="utf-8")
            for number, line in enumerate(text.splitlines(), 1):
                if "test_content_filter_pin" in line:
                    said[f"{name}:{number}"] = bool(not_run.search(line))
        self.assertEqual(len(said), 5, said)
        self.assertEqual(len(set(said.values())), 1, said)

    UBLOCK = "uBlock0@raymondhill.net"
    # What Helium switches on, of uBlock Origin's own lists: cookie, newsletter and notification notices, uBlock's
    # annoyances, AdGuard's ads list and tracking parameters in addresses.
    DEFAULT_ON = frozenset(
        {
            "adguard-generic",
            "adguard-spyware-url",
            "adguard-cookies",
            "fanboy-cookiemonster",
            "ublock-cookies-easylist",
            "easylist-newsletters",
            "easylist-notifications",
            "ublock-annoyances",
        }
    )

    def bootstrap_address(self) -> str:
        managed = make_distribution.policies()["policies"]["3rdparty"]["Extensions"]
        self.assertEqual(list(managed), [self.UBLOCK])
        # `toOverwrite`, `userSettings` and the rest are applied by uBlock Origin at every start: they would
        # undo what the person chose in its dashboard. Only the registry of a new profile is Nulavio's.
        self.assertEqual(list(managed[self.UBLOCK]), ["adminSettings"])
        admin = json.loads(managed[self.UBLOCK]["adminSettings"])
        self.assertEqual(list(admin), ["assetsBootstrapLocation"])
        return admin["assetsBootstrapLocation"]

    def test_a_new_profile_starts_with_cookie_notice_lists_on_and_nothing_else_changed(self):
        address = self.bootstrap_address()
        prefix = "data://application/json,"
        # What uBlock Origin 1.75 needs to load it without the network: `scheme://`, and a closing `#` that
        # swallows the cache token it appends. ASCII, because the engine reads the unknown type as US-ASCII.
        self.assertTrue(address.startswith(prefix) and address.endswith("#"), address[:40])
        self.assertTrue(address.isascii())
        self.assertEqual(address.count("#"), 1)
        self.assertNotRegex(address, r"[?\s\"\\]")
        registry = json.loads(urllib.parse.unquote(address[len(prefix) : -1]))
        stock = json.loads((make_distribution.REGISTRY_DIR / "assets.json").read_text(encoding="utf-8"))
        self.assertEqual(list(registry), list(stock))
        self.assertEqual({key for key in stock if registry[key] != stock[key]}, self.DEFAULT_ON)
        for key in self.DEFAULT_ON:
            self.assertIs(stock[key]["off"], True)
            # `false`, not absent: a list without `off` is part of the stock default set, and uBlock Origin
            # drops it from the selection when a registry update no longer has it there.
            self.assertEqual(registry[key], {**stock[key], "off": False})

    def test_the_registry_is_the_pinned_packages(self):
        config = json.loads(make_distribution.CONTENT_FILTER.read_text(encoding="utf-8"))
        ublock = make_distribution.extensions.load_lock()[config["extension"]]
        raw = (make_distribution.REGISTRY_DIR / "assets.json").read_bytes()
        self.assertEqual(config["registry"], {"version": ublock.version, "sha256": hashlib.sha256(raw).hexdigest()})
        self.assertEqual(set(config["default_on"]), self.DEFAULT_ON)
        licence = (make_distribution.REGISTRY_DIR / "LICENSE.txt").read_text(encoding="utf-8")
        self.assertIn("GNU GENERAL PUBLIC LICENSE", licence[:200])
        self.assertIn("Version 3", licence[:200])
        package = make_distribution.extensions.cached_path(ublock)
        if not package.is_file() or make_distribution.extensions.sha256_file(package) != ublock.sha256:
            self.skipTest("the pinned uBlock Origin package is not in the local cache: the copy is compared by hash only")
        with zipfile.ZipFile(package) as archive:
            self.assertEqual(archive.read("assets/assets.json"), raw)
            self.assertEqual(archive.read("LICENSE.txt").decode("utf-8"), licence)
            # The pinned package still has what the default lists rest on (dependency-updates.md).
            self.assertEqual(refresh_extensions_lock.bootstrap_report(archive), [])

    def test_a_package_that_changed_what_the_default_rests_on_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "changed.xpi"
            with zipfile.ZipFile(path, "w") as archive:
                for name, markers in refresh_extensions_lock.BOOTSTRAP_MARKERS.items():
                    if name != "js/assets.js":  # one file gone, one marker gone
                        archive.writestr(name, "\n".join(markers[1:] if name == "js/storage.js" else markers))
            with zipfile.ZipFile(path) as archive:
                report = refresh_extensions_lock.bootstrap_report(archive)
        self.assertEqual(
            report,
            ["js/storage.js: µb.assetsBootstrapLocation = data.assetsBootstrapLocation;", "js/assets.js: the file is gone"],
        )

    def test_a_copy_that_is_not_the_packages_is_refused_whatever_its_checksum_says(self):
        """The gate of CI and of the release rehearsal (`--check-registry`), on a stand-in for the pinned package."""
        raw = (make_distribution.REGISTRY_DIR / "assets.json").read_bytes()
        licence = (make_distribution.REGISTRY_DIR / "LICENSE.txt").read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            package, copy, changed = Path(tmp) / "pinned.xpi", Path(tmp) / "ublock-origin", Path(tmp) / "content-filter.json"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("assets/assets.json", raw)
                archive.writestr("LICENSE.txt", licence)
                for name, markers in refresh_extensions_lock.BOOTSTRAP_MARKERS.items():
                    archive.writestr(name, "\n".join(markers))
            copy.mkdir()
            (copy / "assets.json").write_bytes(raw)
            (copy / "LICENSE.txt").write_bytes(licence)

            def gate(**fetch) -> int:
                said = io.StringIO()
                with (
                    mock.patch.object(refresh_extensions_lock.extensions, "fetch", **fetch),
                    mock.patch.object(refresh_extensions_lock, "REGISTRY_DIR", copy),
                    contextlib.redirect_stdout(said),
                    contextlib.redirect_stderr(said),
                ):
                    return refresh_extensions_lock.check_registry()

            self.assertEqual(gate(return_value=package), 0)
            # One of uBlock Origin's own default lists taken out of the copy, and the checksum in content-filter.json
            # brought along: the copy and the checksum agree, so the build's own check has nothing to say.
            edited = json.loads(raw)
            del edited["easyprivacy"]
            edited_raw = json.dumps(edited, indent="\t").encode("utf-8")
            (copy / "assets.json").write_bytes(edited_raw)
            config = json.loads(make_distribution.CONTENT_FILTER.read_text(encoding="utf-8"))
            config["registry"]["sha256"] = hashlib.sha256(edited_raw).hexdigest()
            changed.write_text(json.dumps(config), encoding="utf-8")
            with (
                mock.patch.object(make_distribution, "CONTENT_FILTER", changed),
                mock.patch.object(make_distribution, "REGISTRY_DIR", copy),
            ):
                self.assertNotIn("easyprivacy", make_distribution.filter_registry())
            # The comparison with the package says which list, and the gate refuses.
            with zipfile.ZipFile(package) as archive:
                report = refresh_extensions_lock.registry_report(archive, copy)
            self.assertEqual(
                report, ["assets.json: not the package's assets/assets.json", "    easyprivacy: only in the package"]
            )
            self.assertEqual(gate(return_value=package), 1)
            # No package to compare with (no network and nothing cached, or a download that is not the pinned file):
            # not compared is not passed.
            (copy / "assets.json").write_bytes(raw)
            for error in (OSError("no network"), refresh_extensions_lock.extensions.IntegrityError("integrity mismatch")):
                self.assertEqual(gate(side_effect=error), 2)
            # A package that lost what the default rests on is refused as well, with the copy byte for byte its own.
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("assets/assets.json", raw)
                archive.writestr("LICENSE.txt", licence)
            self.assertEqual(gate(return_value=package), 1)

    def test_the_gate_runs_in_ci_and_before_the_release_writes_the_policies(self):
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        self.assertEqual(ci.count("run: python3 -I scripts/upstream/refresh_extensions_lock.py --check-registry\n"), 1)
        rehearsal = (ROOT / "scripts" / "release" / "rehearse_release.sh").read_text()
        gate = rehearsal.find('python3 -I "$repo/scripts/upstream/refresh_extensions_lock.py" --check-registry\n')
        self.assertTrue(0 < gate < rehearsal.find('python3 -I "$repo/scripts/build/make_distribution.py"'), "no gate")
        # The release's integration run does not skip the test of the lists for want of the network.
        runner = (ROOT / "scripts" / "release" / "run_integration.sh").read_text()
        self.assertIn("export NULAVIO_REQUIRE_NETWORK=${NULAVIO_REQUIRE_NETWORK:-1}", runner)
        self.assertIn('-e "NULAVIO_REQUIRE_NETWORK=$NULAVIO_REQUIRE_NETWORK"', runner)
        # Nor does it skip a test of what an engine patch adds: the engine it runs is a build of this tree.
        self.assertIn("export NULAVIO_BUILT_FROM_TREE=${NULAVIO_BUILT_FROM_TREE:-1}", runner)
        self.assertIn('-e "NULAVIO_BUILT_FROM_TREE=$NULAVIO_BUILT_FROM_TREE"', runner)
        harness_text = (ROOT / "tests" / "lib" / "harness.py").read_text()
        self.assertIn('return os.environ.get("NULAVIO_BUILT_FROM_TREE") == "1"', harness_text)
        for name in ("test_fingerprinting.py", "test_privacytests.py"):
            self.assertIn("harness.built_from_this_tree()", (ROOT / "tests" / "integration" / name).read_text())
        # The job that runs a published release's archive with that release's own tests says so too.
        device = (ROOT / ".github" / "workflows" / "privacytests.yml").read_text()
        self.assertIn("docker run --rm --security-opt seccomp=unconfined -e NULAVIO_BUILT_FROM_TREE=1 \\\n", device)
        module = (ROOT / "tests" / "integration" / "test_content_filter.py").read_text()
        self.assertIn('os.environ.get("NULAVIO_REQUIRE_NETWORK") == "1"', module)

    def test_a_stale_default_stops_the_build(self):
        config = json.loads(make_distribution.CONTENT_FILTER.read_text(encoding="utf-8"))
        stale = (
            {**config, "registry": {**config["registry"], "version": "0.0.1"}},  # the pin moved, the copy did not
            {**config, "registry": {**config["registry"], "sha256": "0" * 64}},  # the copy was edited
            {**config, "default_on": ["nulavio-no-such-list"]},
            {**config, "default_on": ["easylist"]},  # already on upstream: nothing for Nulavio to switch on
            {**config, "default_on": ["assets.json"]},  # not a list
        )
        with tempfile.TemporaryDirectory() as tmp:
            changed = Path(tmp) / "content-filter.json"
            for case in stale:
                changed.write_text(json.dumps(case), encoding="utf-8")
                with mock.patch.object(make_distribution, "CONTENT_FILTER", changed), self.assertRaises(SystemExit, msg=case):
                    make_distribution.policies()
            # No default list: no managed setting at all, and no registry in the package.
            changed.write_text(json.dumps({**config, "default_on": []}), encoding="utf-8")
            with mock.patch.object(make_distribution, "CONTENT_FILTER", changed):
                self.assertNotIn("3rdparty", make_distribution.policies()["policies"])

    def test_the_shell_carries_the_digests_of_the_policies_a_build_ships(self):
        """The settings page hides "managed by your organization" while only Nulavio's own policies are in effect,
        and learns which those are from digests inside the Shell, not from the file an administrator edits."""
        current = make_distribution.own_policies()
        self.assertEqual(set(current["policies"]), set(make_distribution.policies()["policies"]))
        self.assertEqual(
            make_distribution.OWN_POLICIES.read_text(encoding="utf-8"),
            make_distribution.own_policies_text(),
            "browser/shell/shared/own-policies.json is not current: run scripts/build/make_distribution.py --own-policies",
        )
        for digest in current["policies"].values():
            self.assertRegex(digest, r"^[0-9a-f]{64}$")
        # A policy that changes changes its digest, and one that sets nothing has none.
        changed = {"policies": {**make_distribution.policies()["policies"], "DisableTelemetry": False, "Empty": {}}}
        with mock.patch.object(make_distribution, "policies", return_value=changed):
            other = make_distribution.own_policies()["policies"]
        self.assertNotEqual(other["DisableTelemetry"], current["policies"]["DisableTelemetry"])
        self.assertNotIn("Empty", other)
        self.assertEqual({k: v for k, v in other.items() if k != "DisableTelemetry"},
                         {k: v for k, v in current["policies"].items() if k != "DisableTelemetry"})  # fmt: skip
        # A value Python and the engine would write differently never becomes a digest: the build stops.
        for label, value in (("a fraction", 1.0), ("a huge number", 2**60), ("a key outside ASCII", {"é": True})):
            unlike = {"policies": {**make_distribution.policies()["policies"], "Odd": {"inside": [value]}}}
            patched = mock.patch.object(make_distribution, "policies", return_value=unlike)
            with self.subTest(label), patched, self.assertRaises(SystemExit):
                make_distribution.own_policies()
        guard = (ROOT / "browser" / "shell" / "modules" / "NulavioGuard.sys.mjs").read_text(encoding="utf-8")
        self.assertIn('"resource://builtin-addons/nulavio-shell/shared/own-policies.json"', guard)
        self.assertNotIn('"XREAppDist"', guard, "the Guard reads the application's own policies file again")

    def test_the_licence_goes_out_with_the_registry(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = ROOT / "scripts" / "build" / "make_distribution.py"
            subprocess.run([sys.executable, "-I", str(script), "--out", tmp], check=True, capture_output=True)
            names = sorted(path.name for path in Path(tmp).iterdir())
            self.assertEqual(
                names, ["distribution.ini", "policies.json", "uBlock-Origin-LICENSE.txt", "uBlock-Origin-NOTICE.txt"]
            )
            licence = (make_distribution.REGISTRY_DIR / "LICENSE.txt").read_bytes()
            self.assertEqual((Path(tmp) / "uBlock-Origin-LICENSE.txt").read_bytes(), licence)
            # The copy in policies.json is a modified one: the notice says so, by whom, when, and what was changed.
            config = json.loads(make_distribution.CONTENT_FILTER.read_text(encoding="utf-8"))
            notice = (Path(tmp) / "uBlock-Origin-NOTICE.txt").read_text(encoding="utf-8")
            self.assertRegex(config["changed_on"], r"^20\d\d-\d\d-\d\d$")
            for said in ("modified copy", f"uBlock Origin {config['registry']['version']}", "GNU General Public License",
                         f"on {config['changed_on']}", "uBlock-Origin-LICENSE.txt", *config["default_on"]):  # fmt: skip
                self.assertIn(said, notice)
            self.assertEqual(json.loads((Path(tmp) / "policies.json").read_text()), make_distribution.policies())


if __name__ == "__main__":
    unittest.main()


class ToolsBundleTest(unittest.TestCase):
    def test_tools_are_copied_next_to_the_build(self):
        import importlib.util
        import tempfile

        spec = importlib.util.spec_from_file_location("make_tools", ROOT / "scripts" / "build" / "make_tools.py")
        make_tools = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(make_tools)
        out = Path(tempfile.mkdtemp()) / "nulavio-tools"
        try:
            make_tools.build(out)
            self.assertTrue((out / "bin" / "nulavio").stat().st_mode & 0o111)
            self.assertTrue((out / "launcher" / "nulavio_launcher" / "vault" / "cli.py").is_file())
            self.assertTrue((out / "browser" / "config" / "prefs" / "baseline.js").is_file())
            self.assertFalse(list(out.rglob("__pycache__")))
        finally:
            import shutil

            shutil.rmtree(out.parent, ignore_errors=True)


class PackagingTest(unittest.TestCase):
    """RPM and .deb (phase 6): one engine build, root-owned install, identity that matches the build."""

    def test_desktop_entry_matches_the_build_identity(self):
        desktop = (ROOT / "packaging" / "linux" / "nulavio.desktop").read_text(encoding="utf-8")
        mozconfig = (ROOT / "browser" / "build" / "mozconfig").read_text(encoding="utf-8")
        self.assertIn("ac_add_options MOZ_APP_REMOTINGNAME=nulavio", mozconfig)
        self.assertIn("StartupWMClass=nulavio\n", desktop)  # the Wayland app_id is the remoting name
        self.assertIn("Exec=nulavio %u\n", desktop)
        self.assertIn("x-scheme-handler/https", desktop)

    def test_deb_lets_the_engine_sandbox_use_user_namespaces_and_nothing_else(self):
        """Ubuntu 24.04+ restricts unprivileged user namespaces to programs with an AppArmor profile."""
        profile = (ROOT / "packaging" / "linux" / "apparmor-nulavio").read_text(encoding="utf-8")
        rules = [line.strip() for line in profile.splitlines() if line.strip() and not line.strip().startswith("#")]
        self.assertIn("profile nulavio /usr/lib/nulavio/nulavio{,-bin} flags=(unconfined) {", rules)
        body = rules[rules.index("profile nulavio /usr/lib/nulavio/nulavio{,-bin} flags=(unconfined) {") + 1 : -1]
        self.assertEqual(body, ["userns,", "include if exists <local/nulavio>"])
        make_deb = (ROOT / "scripts" / "release" / "make_deb.sh").read_text(encoding="utf-8")
        self.assertIn('"$pkg/etc/apparmor.d/nulavio"', make_deb)
        self.assertIn("printf '/etc/apparmor.d/nulavio\\n' > \"$pkg/DEBIAN/conffiles\"", make_deb)
        self.assertIn("apparmor_parser -Q -K /etc/apparmor.d/nulavio", (ROOT / "scripts/release/check_deb.sh").read_text())

    def test_every_package_names_both_licences(self):
        """A build carries one GPL-3.0 data file, uBlock Origin's list registry inside distribution/policies.json
        (issue #137): each package's own licence field says so, and the .deb's copyright file says where the text is."""
        config = json.loads(make_distribution.CONTENT_FILTER.read_text(encoding="utf-8"))
        self.assertTrue(config["default_on"], "no registry is shipped any more: the licence fields can go back to MPL-2.0")
        spec = (ROOT / "packaging" / "rpm" / "nulavio.spec").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"(?m)^License:\s+(.+)$", spec), ["MPL-2.0 AND GPL-3.0-only"])
        self.assertIn("%license nulavio/LICENSE*", spec)  # LICENSE and LICENSES.md, which make_rpm.sh puts in the tree
        metainfo = (ROOT / "packaging" / "flatpak" / "net.nulavio.Nulavio.metainfo.xml").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"<project_license>([^<]+)</project_license>", metainfo), ["MPL-2.0 AND GPL-3.0-only"])
        deb = (ROOT / "scripts" / "release" / "make_deb.sh").read_text(encoding="utf-8")
        note = deb.split("<<'NOTE'\n", 1)[1].split("\nNOTE\n", 1)[0]
        for said in ("Mozilla Public License, version 2.0", "GNU General Public License, version 3 only", "all rights reserved",
                     f"/usr/lib/nulavio/distribution/{make_distribution.LICENCE_NAME}", make_distribution.NOTICE_NAME,
                     "/usr/share/doc/nulavio/LICENSES.md"):  # fmt: skip
            self.assertIn(said, note)
        self.assertIn('cat "$repo/LICENSE"\n} > "$pkg/usr/share/doc/nulavio/copyright"', deb)
        self.assertIn('cp "$repo/LICENSES.md" "$pkg/usr/share/doc/nulavio/LICENSES.md"', deb)
        for packager in ("make_rpm.sh", "make_archive.sh"):
            self.assertIn('"$repo/LICENSES.md"', (ROOT / "scripts" / "release" / packager).read_text(encoding="utf-8"))

    def test_both_packages_ask_for_the_systems_codec_library(self):
        """#377: the engine loads libavcodec at run time for AAC and for audio in MP4, so no package tool finds it
        among the linked libraries. Without it those streams do not play, with no message."""
        spec = (ROOT / "packaging" / "rpm" / "nulavio.spec").read_text(encoding="utf-8")
        self.assertIn("libavcodec-free", re.findall(r"(?m)^Recommends:\s+(\S+)$", spec))
        deb = (ROOT / "scripts" / "release" / "make_deb.sh").read_text(encoding="utf-8")
        codecs = re.search(r'(?m)^codecs="([^"]+)"$', deb).group(1)
        self.assertIn("\nRecommends: libsodium23, gocryptfs, fuse3, pkexec, $codecs\n", deb)
        names = [name.strip() for name in codecs.split("|")]
        # One alternative per version of the library the engine loads, newest first, each with Debian's fuller build.
        self.assertEqual(names, [f"libavcodec{extra}{major}" for major in (62, 61, 60, 59, 58) for extra in ("", "-extra")])
        # Recommended, not required: a person may have the library from elsewhere.
        for field in re.findall(r"(?m)^(?:Requires|Depends):.*$", spec + deb):
            self.assertNotIn("libavcodec", field)

    def test_automatic_updates_are_shipped_off_and_need_no_install_script(self):
        """#241: a timer and a service updating only nulavio, enabled by the package's own link (no script at install),
        doing nothing until /etc/nulavio/automatic-updates exists; one polkit-guarded helper creates or removes it."""
        updates = ROOT / "packaging" / "linux" / "updates"
        flag = "ConditionPathExists=/etc/nulavio/automatic-updates"
        timer = (updates / "nulavio-update.timer").read_text(encoding="utf-8")
        service = (updates / "nulavio-update.service").read_text(encoding="utf-8")
        for unit in (timer, service):
            self.assertIn(f"\n{flag}\n", unit)
        self.assertIn("\nWantedBy=timers.target\n", timer)
        self.assertIn("\nExecStart=/usr/libexec/nulavio/update-nulavio\n", service)
        self.assertNotIn("[Install]", service)  # started by the timer only
        # Both packages carry the same files at the same places, the timer's link included.
        installed = {
            "/usr/lib/systemd/system/nulavio-update.timer",
            "/usr/lib/systemd/system/nulavio-update.service",
            "/usr/lib/systemd/system/timers.target.wants/nulavio-update.timer",
            "/usr/libexec/nulavio/automatic-updates",
            "/usr/libexec/nulavio/update-nulavio",
            "/usr/share/polkit-1/actions/net.nulavio.automatic-updates.policy",
        }
        spec = (ROOT / "packaging" / "rpm" / "nulavio.spec").read_text(encoding="utf-8").replace("%{_datadir}", "/usr/share")
        deb = (ROOT / "scripts" / "release" / "make_deb.sh").read_text(encoding="utf-8")
        files = spec.split("\n%files\n", 1)[1]
        for path in installed - {"/usr/libexec/nulavio/automatic-updates", "/usr/libexec/nulavio/update-nulavio"}:
            self.assertIn(f"\n{path}\n", files, path)
            self.assertIn(f'"$pkg{path}"', deb, path)
        self.assertIn("\n/usr/libexec/nulavio\n", files)
        for path in ("/usr/libexec/nulavio/automatic-updates", "/usr/libexec/nulavio/update-nulavio"):
            self.assertIn(f"%{{buildroot}}{path}", spec)
            self.assertIn(f'"$pkg{path}"', deb)
        self.assertNotRegex(spec, r"(?m)^%(pre|post|preun|postun|posttrans)\b")  # nothing runs at install
        # The policy: the helper only, with the administrator's password every time.
        policy = (updates / "net.nulavio.automatic-updates.policy").read_text(encoding="utf-8")
        self.assertIn('<annotate key="org.freedesktop.policykit.exec.path">/usr/libexec/nulavio/automatic-updates</annotate>',
                      policy)  # fmt: skip
        defaults = re.findall(r"<(allow_\w+)>(\w+)<", policy)
        self.assertEqual(defaults, [(who, "auth_admin") for who in ("allow_any", "allow_inactive", "allow_active")])
        # The helper takes "on" or "off" and nothing else; anything else changes nothing.
        helper = updates / "automatic-updates"
        for args in ([], ["status"], ["on", "now"], ["--on"], ["../on"]):
            with self.subTest(args=args):
                done = subprocess.run(["sh", str(helper), *args], capture_output=True, text=True)
                self.assertEqual(done.returncode, 2, done)
                self.assertIn("usage: automatic-updates on|off", done.stderr)
        # What runs as root updates the nulavio package and nothing else.
        update = (updates / "update-nulavio").read_text(encoding="utf-8")
        commands = [line.strip() for line in update.splitlines() if re.match(r"\s*(exec )?(dnf|apt-get) ", line)]
        self.assertEqual(
            commands,
            [
                'exec dnf -y --refresh "--setopt=nulavio.gpgkey=file://$key" upgrade --from-repo=nulavio nulavio',
                'apt-get -q update -o Dir::Etc::sourcelist="$list" -o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=0'
                " -o APT::Update::Error-Mode=any",
                "exec apt-get -q -y --no-remove -o Dpkg::Options::=--force-confold install --only-upgrade nulavio",
            ],
        )
        # A failed refresh of Nulavio's index fails the run (#713); the probe of a clean .deb install points the list at
        # an address that refuses the connection and expects that failure, with the package unchanged.
        probe = (ROOT / "scripts" / "release" / "updates_probe.sh").read_text(encoding="utf-8")
        self.assertIn("URIs: http://127.0.0.1:9/apt", probe)
        self.assertIn("fail \"update-nulavio succeeded when the refresh of Nulavio's index failed", probe)
        self.assertIn('if ! grep -q "^E: Failed to fetch http://127.0.0.1:9/apt/" "$out" ||', probe)
        # The refused connection to 127.0.0.1:9 itself: a proxy set for that host in apt.conf.d wins over DIRECT, and its
        # 403 also gives "E: Failed to fetch" (OCR on #751).
        self.assertIn(
            '! grep -qF "Could not connect to 127.0.0.1:9 (127.0.0.1). - connect (111: Connection refused)" "$out"; then',
            probe,
        )
        # An image that already has Nulavio's APT list fails the probe, instead of the list being taken for a missing
        # repository, then overwritten and removed (OCR on #751).
        guard = 'if [ -n "$deb" ] && { [ -e "$list" ] || [ -L "$list" ]; }; then'
        self.assertIn(guard, probe)
        self.assertLess(probe.index(guard), probe.index('if /usr/libexec/nulavio/update-nulavio >"$out"'))
        # Straight to the refusing address, so a proxy's 403 cannot stand in for the failure, and in English for the grep.
        self.assertIn('printf \'Acquire::http::Proxy::127.0.0.1 "DIRECT";\\n\' >"$conf/direct.conf"', probe)
        self.assertIn(
            'if NULAVIO_PROBE_CALLS="$conf/calls" APT_CONFIG="$conf/direct.conf" LC_ALL=C /usr/libexec/nulavio/update-nulavio'
            ' \\\n        >"$out" 2>&1; then\n',
            probe,
        )
        # What it writes as root, after the browser ran as an unprivileged user, never at a fixed name in /tmp (#775).
        self.assertNotIn("/tmp/", probe)
        self.assertNotRegex(update, r"(?m)^[^#]*\b(curl|wget)\b")
        for weaker in ("gpgcheck", "allowerasing", "AllowUnauthenticated", "allow-unauthenticated",
                       "allow-downgrades", "force-yes", "trusted=yes"):  # fmt: skip
            self.assertNotIn(weaker, " ".join(commands))
        timer_fields = dict(line.split("=", 1) for line in timer.splitlines() if "=" in line and not line.startswith("#"))
        self.assertEqual((timer_fields["OnCalendar"], timer_fields["Persistent"]), ("*-*-* 00,12:00:00", "true"))

    def _run_updates_probe(self, *, rpm: bool, plant=None, updater=None):
        """Runs updates_probe.sh with /etc, /usr and /tmp moved under a temporary root and stub package tools, as the
        package check containers would after a clean install; plant(root) adds what an image could already hold, and
        updater(text) turns the shipped update-nulavio into another one (#775)."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        root = tmp / "root"
        text = (ROOT / "scripts" / "release" / "updates_probe.sh").read_text(encoding="utf-8")
        probe = tmp / "updates_probe.sh"

        # The probe's fixed paths point into `root` relative to its working folder `tmp`: the probe splits its list of
        # shipped files on spaces, as it may with the package's own paths, so they hold no byte from TMPDIR (#1004).
        def into_root(script: str) -> str:
            return re.sub(r"(?<![\w.:/])/(etc|usr|tmp)/", lambda m: f"root/{m.group(1)}/", script)

        probe.write_text(into_root(text), encoding="utf-8")
        units = root / "usr/lib/systemd/system"
        libexec = root / "usr/libexec/nulavio"
        for d in (units / "timers.target.wants", libexec, root / "usr/share/polkit-1/actions", root / "usr/share/nulavio",
                  root / "usr/sbin", root / "usr/bin", root / "etc/nulavio", root / "etc/apt/sources.list.d",
                  root / "etc/apt/apt.conf.d", root / "tmp", tmp / "bin"):  # fmt: skip
            d.mkdir(parents=True)
        for f in (units / "nulavio-update.timer", units / "nulavio-update.service",
                  root / "usr/share/polkit-1/actions/net.nulavio.automatic-updates.policy",
                  root / "usr/share/nulavio/nulavio-packages.asc"):  # fmt: skip
            f.write_text("x\n", encoding="utf-8")
        (units / "timers.target.wants/nulavio-update.timer").symlink_to("../nulavio-update.timer")
        flag = root / "etc/nulavio/automatic-updates"

        def q(path: Path) -> str:
            return shlex.quote(str(path))

        # The shipped updater, with its paths in `root` and its PATH on the stand-ins below: /usr/sbin first, as its own.
        update = (ROOT / "packaging" / "linux" / "updates" / "update-nulavio").read_text(encoding="utf-8")
        if updater:
            changed = updater(update)
            self.assertNotEqual(changed, update)
            update = changed
        update, paths = re.subn(
            r"(?m)^PATH=root/usr/sbin:/usr/bin:/sbin:/bin$",
            f"PATH={q(root / 'usr/sbin')}:{q(root / 'usr/bin')}:{q(tmp / 'bin')}",
            into_root(update),
        )
        self.assertEqual(paths, 1)
        refused = ("Failed to fetch http://127.0.0.1:9/apt/dists/stable/InRelease  Could not connect to 127.0.0.1:9"
                   " (127.0.0.1). - connect (111: Connection refused)")  # fmt: skip
        some = "Some index files failed to download. They have been ignored, or old ones used instead."
        scripts = {
            libexec / "automatic-updates": f'case "$1" in on) : >{q(flag)}; echo on;; off) rm -f {q(flag)}; echo off;; esac\n',
            libexec / "update-nulavio": update,
            # APT: a refused refresh of 127.0.0.1:9 only warns unless Error-Mode=any is on its command line or in
            # apt.conf.d; an install fails while another APT process holds the lock, else finds nothing newer.
            root / "usr/bin/apt-get": "PATH=/usr/bin:/bin\n"
            'case " $* " in\n'
            '*" update "*)\n'
            f'    case " $* " in *" APT::Update::Error-Mode=any "*) mode=any;; *) mode=;; esac\n'
            f"    if grep -qs 'Error-Mode \"any\"' {q(root / 'etc/apt/apt.conf.d')}/*; then mode=any; fi\n"
            f'    if [ "$mode" = any ]; then echo "E: {refused}"; echo "E: {some}"; exit 100; fi\n'
            f"    if [ -e {q(root / 'apt-quiet')} ]; then exit 0; fi\n"
            f'    echo "W: {refused}"; echo "W: {some}"; exit 0;;\n'
            '*" install "*)\n'
            f"    if [ -e {q(root / 'apt-lock-held')} ]; then\n"
            '        echo "E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 1 (apt-get)"; exit 100\n'
            "    fi\n"
            '    echo "nulavio is already the newest version (1.0)."; exit 0;;\n'
            "esac\n"
            "exit 1\n",
            tmp / "bin/rpm": "exit 0\n" if rpm else "exit 1\n",
            tmp / "bin/dnf": "echo 'Error: Unknown repo: nulavio' >&2; exit 1\n",
            tmp / "bin/dpkg-query": 'case "$2" in *Status*) printf "install ok installed";; *) echo 1.0;; esac\n',
            tmp / "bin/systemd-analyze": "exit 0\n",
        }
        for path, body in scripts.items():
            if not body.startswith("#!"):
                body = "#!/bin/sh\n" + body
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)
        if plant:
            plant(root)
        shipped = [units / "nulavio-update.timer", units / "nulavio-update.service", units / "timers.target.wants",
                   libexec, root / "usr/share/polkit-1", root / "usr/share/nulavio"]  # fmt: skip
        remove = "rm -rf " + " ".join(q(p) for p in shipped)
        env = {"PATH": f"{tmp / 'bin'}:/usr/bin:/bin", "TMPDIR": str(root / "tmp"), "LC_ALL": "C"}
        return root, subprocess.run(["sh", str(probe), "sh", "-c", remove], cwd=tmp, env=env, capture_output=True, text=True)

    def test_the_updates_probe_leaves_what_the_image_holds_alone(self):
        """OCR round 3 on #751: the probe's APT-only steps stay on a .deb install, never write through a link the image
        holds at Nulavio's list, and keep APT's configuration in a private directory, not at a fixed /tmp name."""
        with self.subTest("a clean .deb install"):
            root, done = self._run_updates_probe(rpm=False)
            self.assertEqual(done.returncode, 0, done)
            self.assertIn("or when the refresh of its index fails;", done.stdout)
            # What the probe wrote went with its private directory, and its wrapper of apt-get with it (#775).
            self.assertEqual(list((root / "tmp").iterdir()), [])
            self.assertEqual(sorted(p.name for p in (root / "usr/sbin").iterdir()), [])
        with self.subTest("an APT list in a Fedora image"):  # an RPM install never reads it
            listed = "etc/apt/sources.list.d/nulavio.sources"
            root, done = self._run_updates_probe(rpm=True, plant=lambda r: (r / listed).write_text("x", encoding="utf-8"))
            self.assertEqual(done.returncode, 0, done)
            self.assertNotIn("refresh of its index", done.stdout)
        with self.subTest("a dangling link at Nulavio's list"):  # refused, and nothing written where it points
            root, done = self._run_updates_probe(
                rpm=False, plant=lambda r: (r / "etc/apt/sources.list.d/nulavio.sources").symlink_to(r / "etc/x.sources")
            )
            self.assertEqual(done.returncode, 1, done)
            self.assertIn("is there before the checks", done.stdout)
            self.assertFalse((root / "etc/x.sources").exists())
        with self.subTest("a link at the old fixed name /tmp/direct.conf"):  # not written through

            def direct(r):
                (r / "etc/sentinel").write_text("kept\n", encoding="utf-8")
                (r / "tmp/direct.conf").symlink_to(r / "etc/sentinel")

            root, done = self._run_updates_probe(rpm=False, plant=direct)
            self.assertEqual(done.returncode, 0, done)
            self.assertEqual((root / "etc/sentinel").read_text(encoding="utf-8"), "kept\n")

    def test_the_updates_probe_tells_an_updater_without_the_713_fix_apart(self):
        """#775: the probe fails with an updater whose failed refresh only warns even where the image makes that refresh
        fatal, with one that goes on to an install that fails too, and never writes its output through /tmp."""

        def error_mode(r):
            (r / "etc/apt/apt.conf.d/99error-mode").write_text('APT::Update::Error-Mode "any";\n', encoding="utf-8")

        def without_713(text):  # the updater before #713: its refresh only warns
            return text.replace(" -o APT::Update::Error-Mode=any\n", "\n")

        def goes_on(text):  # the refresh fails the run no more: on to the install
            return text.replace(" -o APT::Update::Error-Mode=any\n", " -o APT::Update::Error-Mode=any || :\n")

        with self.subTest("the shipped updater, with nothing in apt.conf.d"):
            root, done = self._run_updates_probe(rpm=False)
            self.assertEqual(done.returncode, 0, done)
        with self.subTest("an updater without the fix, in a plain image"):  # it installs, and succeeds
            root, done = self._run_updates_probe(rpm=False, updater=without_713)
            self.assertEqual(done.returncode, 1, done)
            self.assertIn("succeeded when the refresh of Nulavio's index failed", done.stdout)
            self.assertFalse((root / "usr/sbin/apt-get").exists())  # the wrapper goes on the way out through fail
        with self.subTest("an updater without the fix, in an image with Error-Mode any in apt.conf.d"):
            root, done = self._run_updates_probe(rpm=False, plant=error_mode, updater=without_713)
            self.assertEqual(done.returncode, 1, done)
            self.assertIn("did not only warn", done.stdout)
        with self.subTest("the shipped updater, in an image with Error-Mode any in apt.conf.d"):  # nothing to compare
            root, done = self._run_updates_probe(rpm=False, plant=error_mode)
            self.assertEqual(done.returncode, 1, done)
            self.assertIn("did not only warn", done.stdout)
        with self.subTest("an image whose refresh succeeds without a warning"):  # no failed fetch seen, nothing to compare
            root, done = self._run_updates_probe(rpm=False, plant=lambda r: (r / "apt-quiet").write_text("", encoding="utf-8"))
            self.assertEqual(done.returncode, 1, done)
            self.assertIn("did not only warn", done.stdout)
        with self.subTest("an updater that goes on to install, which fails on another APT process's lock"):
            root, done = self._run_updates_probe(
                rpm=False, plant=lambda r: (r / "apt-lock-held").write_text("", encoding="utf-8"), updater=goes_on
            )
            self.assertEqual(done.returncode, 1, done)
            self.assertIn("did not stop after the failed refresh", done.stdout)
            self.assertIn("install --only-upgrade nulavio", done.stdout)
            self.assertFalse((root / "usr/sbin/apt-get").exists())
        with self.subTest("an updater whose apt-get the wrapper does not see"):  # calls: none, so the probe fails
            root, done = self._run_updates_probe(
                rpm=False, updater=lambda text: text.replace("    apt-get -q update ", "    /usr/bin/apt-get -q update ")
            )
            self.assertEqual(done.returncode, 1, done)
            self.assertIn("its apt-get calls: none", done.stdout)
        with self.subTest("an apt-get at /usr/sbin already"):  # refused, and left as the image has it
            root, done = self._run_updates_probe(
                rpm=False, plant=lambda r: (r / "usr/sbin/apt-get").write_text("kept\n", encoding="utf-8")
            )
            self.assertEqual(done.returncode, 1, done)
            self.assertIn("/usr/sbin/apt-get is there before the checks", done.stdout)
            self.assertEqual((root / "usr/sbin/apt-get").read_text(encoding="utf-8"), "kept\n")
        for rpm in (False, True):
            with self.subTest("a link at the old fixed name /tmp/update.out", rpm=rpm):  # not written through

                def output(r):
                    (r / "etc/sentinel").write_text("kept\n", encoding="utf-8")
                    (r / "tmp/update.out").symlink_to(r / "etc/sentinel")

                root, done = self._run_updates_probe(rpm=rpm, plant=output)
                self.assertEqual(done.returncode, 0, done)
                self.assertEqual((root / "etc/sentinel").read_text(encoding="utf-8"), "kept\n")

    def test_automatic_updates_on_fedora_take_signing_keys_only_from_the_packaged_key(self):
        """The unattended dnf run imports signing keys from the key file the RPM installed, never from the repository
        file's gpgkey address, and refuses without that file; the RPM carries the site's public key there.
        scripts/release/test_update_key.sh checks the same with dnf itself, in a container."""
        key = "/usr/share/nulavio/nulavio-packages.asc"
        update = (ROOT / "packaging" / "linux" / "updates" / "update-nulavio").read_text(encoding="utf-8")
        dnf = update.split("rpm -q nulavio >/dev/null 2>&1; then\n", 1)[1].split("\nfi\n", 1)[0]
        steps = [line.strip() for line in dnf.splitlines() if line.strip() and not line.strip().startswith("#")]
        self.assertEqual(
            steps,
            [
                f"key={key}",
                '[ -s "$key" ] || { echo "$key is missing: reinstall the nulavio package" >&2; exit 1; }',
                'exec dnf -y --refresh "--setopt=nulavio.gpgkey=file://$key" upgrade --from-repo=nulavio nulavio',
            ],
        )
        # The RPM installs the site's key at that place, as a plain file (not %config, so `rpm -V` reports a change).
        spec = (ROOT / "packaging" / "rpm" / "nulavio.spec").read_text(encoding="utf-8").replace("%{_datadir}", "/usr/share")
        source = re.search(r"(?m)^(Source\d+):\s+nulavio-packages\.asc$", spec)
        self.assertIsNotNone(source, "the spec carries no nulavio-packages.asc")
        self.assertIn(f"install -Dm0644 %{{{source.group(1).upper()}}} %{{buildroot}}{key}\n", spec)
        files = spec.split("\n%files\n", 1)[1].split("\n%changelog", 1)[0]
        self.assertIn("\n/usr/share/nulavio\n", files)
        self.assertNotIn("%config", files)
        make_rpm = (ROOT / "scripts" / "release" / "make_rpm.sh").read_text(encoding="utf-8")
        self.assertIn('cp "$repo/site/keys/nulavio-packages.asc" "$work/"', make_rpm)
        # The probe of a clean RPM install checks the file is there and goes with the package.
        probe = (ROOT / "scripts" / "release" / "updates_probe.sh").read_text(encoding="utf-8")
        self.assertIn(f'shipped="$shipped {key}"', probe)
        # The site's repository file keeps its gpgkey address for the first, manual install (the person checks the
        # fingerprint there), so the unattended run has to override it.
        repo = (ROOT / "site" / "rpm" / "nulavio.repo").read_text(encoding="utf-8").splitlines()
        self.assertEqual(repo[0], "[nulavio]")
        self.assertIn("gpgkey=https://nulavio.net/keys/nulavio-packages.asc", repo)

    def test_packages_install_under_system_directories_only(self):
        spec = (ROOT / "packaging" / "rpm" / "nulavio.spec").read_text(encoding="utf-8")
        self.assertIn("%global nulavio_dir %{_libdir}/nulavio", spec)
        self.assertNotIn("%post", spec)  # no scripts run as root at install time
        self.assertNotRegex(spec, r"(?m)^\s*(curl|wget)\b")
        deb = (ROOT / "scripts" / "release" / "make_deb.sh").read_text(encoding="utf-8")
        self.assertIn("--root-owner-group", deb)
        # The only maintainer scripts load and unload the AppArmor profile (as dh_apparmor does), nothing else.
        for name in ("POSTINST", "POSTRM"):
            script = deb.split(f"<<'{name}'\n", 1)[1].split(f"\n{name}\n", 1)[0]
            commands = [line.strip() for line in script.splitlines() if line.strip() and not line.strip().startswith("#")]
            self.assertTrue(script.startswith("#!/bin/sh\nset -e\n"), script)
            calls = [c for c in commands if "apparmor_parser" in c and not c.startswith("if ")]
            self.assertEqual(len(calls), 1, script)
            self.assertRegex(calls[0], r"^apparmor_parser -(r -T -W|R) /etc/apparmor\.d/nulavio")
            self.assertNotRegex(script, r"\b(curl|wget|rm|chmod|chown|useradd|systemctl)\b")

    def test_both_packages_offer_the_doctor_without_changing_what_nulavio_does(self):
        # #470: `nulavio` alone stays the browser; `nulavio-doctor` runs the doctor of the tools the package carries,
        # for the package's own engine, and the package checks run it in a clean container.
        spec = (ROOT / "packaging" / "rpm" / "nulavio.spec").read_text(encoding="utf-8")
        self.assertIn('exec %{nulavio_dir}/nulavio "$@"', spec)
        doctor = spec.split("%{buildroot}%{_bindir}/nulavio-doctor <<'SH'\n", 1)[1].split("\nSH\n", 1)[0]
        self.assertEqual(
            doctor.splitlines(),
            ["#!/bin/sh", "NULAVIO_ENGINE=%{nulavio_dir}/nulavio", "export NULAVIO_ENGINE",
             'exec %{nulavio_dir}/nulavio-tools/bin/nulavio doctor "$@"'],
        )  # fmt: skip
        self.assertIn("%{_bindir}/nulavio-doctor\n", spec.split("%files", 1)[1])
        deb = (ROOT / "scripts" / "release" / "make_deb.sh").read_text(encoding="utf-8")
        self.assertIn('printf \'#!/bin/sh\\nexec /usr/lib/nulavio/nulavio "$@"\\n\' > "$pkg/usr/bin/nulavio"', deb)
        self.assertIn(
            "printf '#!/bin/sh\\nNULAVIO_ENGINE=/usr/lib/nulavio/nulavio\\nexport NULAVIO_ENGINE\\n"
            'exec /usr/lib/nulavio/nulavio-tools/bin/nulavio doctor "$@"\\n\' > "$pkg/usr/bin/nulavio-doctor"',
            deb,
        )
        for check, directory in (("check_rpm.sh", "/usr/lib64/nulavio"), ("check_deb.sh", "/usr/lib/nulavio")):
            text = (ROOT / "scripts" / "release" / check).read_text(encoding="utf-8")
            self.assertIn('su tester -c "nulavio-doctor --json" > /tmp/doctor.json', text)
            self.assertIn(f"python3 -I /checks/doctor_probe.py {directory} < /tmp/doctor.json", text)

    def test_the_doctor_probe_wants_the_packages_engine_owned_by_the_package(self):
        probe = ROOT / "scripts" / "release" / "doctor_probe.py"

        def run(checks):
            return subprocess.run([sys.executable, "-I", str(probe), "/usr/lib64/nulavio"], input=json.dumps(checks),
                                  capture_output=True, text=True, check=False)  # fmt: skip

        good = [
            {"area": "engine", "name": "binary", "status": "ok", "detail": "Nulavio 160.0 at /usr/lib64/nulavio/nulavio"},
            {"area": "engine", "name": "updates", "status": "ok", "detail": "package nulavio-160.0-0.7.fc44.x86_64: x"},
            {"area": "media", "name": "codec library", "status": "ok", "detail": "libavcodec.so.62"},
        ]
        self.assertEqual(run(good).returncode, 0, run(good).stdout)
        engine, owner, codecs = good
        bad = {
            "another directory": [dict(engine, detail="Nulavio 160.0 at /opt/nulavio/nulavio"), owner, codecs],
            "not Nulavio": [dict(engine, detail="Mozilla Firefox 160.0 at /usr/lib64/nulavio/nulavio"), owner, codecs],
            "unowned": [engine, dict(owner, status="warn"), codecs],
            "another package": [engine, dict(owner, detail="package other-1.0 (nulavio in its files): x"), codecs],
            "a sentence that names nulavio": [engine, dict(owner, detail="package o arquivo /usr/lib64/nulavio/x"), codecs],
            "no codec check": [engine, owner],
        }
        deb = [engine, dict(owner, detail="package nulavio 160.0-0.7: x"), codecs]  # dpkg's form
        self.assertEqual(run(deb).returncode, 0)
        for name, checks in bad.items():
            with self.subTest(name):
                self.assertEqual(run(checks).returncode, 1)

    def test_package_checks_install_a_distribution_firefox_and_run_the_lookup_probe(self):
        # GHSA-95h5-h3m4-3jhv (#575): the installed tools must use the package's engine with a distribution Firefox
        # present and no NULAVIO_ENGINE. Both checks put a stub at the path their distribution uses.
        for check, directory, firefox in (
            ("check_rpm.sh", "/usr/lib64/nulavio", "/usr/lib64/firefox/firefox"),
            ("check_deb.sh", "/usr/lib/nulavio", "/usr/lib/firefox/firefox"),
        ):
            text = (ROOT / "scripts" / "release" / check).read_text(encoding="utf-8")
            self.assertIn(f"> {firefox}", text)
            self.assertIn(f'[ "$({firefox} --version)" = "Mozilla Firefox 160.0" ]', text)
            self.assertIn("engine_lookup_probe.py:/checks/engine_lookup_probe.py:ro", text)
            self.assertIn(f'su tester -c "env -u NULAVIO_ENGINE python3 -I /checks/engine_lookup_probe.py {directory}"', text)

    def test_the_engine_lookup_probe_fails_when_the_tools_resolve_to_the_distribution_firefox(self):
        probe = ROOT / "scripts" / "release" / "engine_lookup_probe.py"
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            install = tmp / "usr" / "lib64" / "nulavio"
            install.mkdir(parents=True)
            engine = install / "nulavio"
            engine.write_text("#!/bin/sh\necho 'Nulavio Nulavio 160.0.1'\n")
            engine.chmod(0o755)
            (install / "application.ini").write_text("[App]\nVersion=160.0.1\n")
            make_tools.build(install / "nulavio-tools")
            firefox = tmp / "bin" / "firefox"
            firefox.parent.mkdir()
            firefox.write_text("#!/bin/sh\necho 'Mozilla Firefox 160.0'\n")
            firefox.chmod(0o755)
            env = child_env({"PATH": f"{firefox.parent}:/usr/bin:/bin"})

            def run(**extra):
                return subprocess.run([sys.executable, "-I", str(probe), str(install)], env={**env, **extra}, capture_output=True,
                                      text=True, check=False)  # fmt: skip

            good = run()
            self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
            self.assertIn("(Nulavio)", good.stdout)
            self.assertEqual(run(NULAVIO_ENGINE=str(firefox)).returncode, 1)
            # The advisory's lookup: bundled_engine() reverted, so the tools take a distribution Firefox.
            module = install / "nulavio-tools" / "launcher" / "nulavio_launcher" / "engine.py"
            source = module.read_text(encoding="utf-8")
            reverted = source.replace("    bundled = bundled_engine()\n", "    bundled = None\n")
            self.assertNotEqual(source, reverted)
            module.write_text(reverted, encoding="utf-8")
            bad = run()
            self.assertEqual(bad.returncode, 1)
            self.assertIn("expected", bad.stdout)

    def test_one_build_reads_the_system_directory_the_distribution_has(self):
        series = (ROOT / "browser" / "patches" / "series").read_text(encoding="utf-8")
        self.assertIn("0006-xre-use-the-system-mozilla-directory-the-distribution-has.patch", series)
        for check, directory in (("check_rpm.sh", "/usr/lib64/mozilla"), ("check_deb.sh", "/usr/lib/mozilla")):
            self.assertIn(f'[ "$sysdir" = "{directory}" ]', (ROOT / "scripts" / "release" / check).read_text(encoding="utf-8"))

    def test_repository_signing_never_stores_a_key(self):
        sign = (ROOT / "scripts" / "release" / "sign_repo.sh").read_text(encoding="utf-8")
        # The host's agent signs (its extra socket in the container): a passphrase works and the
        # private key never enters the container; only the exported public key does.
        self.assertIn("--list-dirs agent-extra-socket", sign)
        self.assertIn('ln -s /run/host-gpg-agent "$GNUPGHOME/S.gpg-agent"', sign)
        self.assertNotIn("/gnupg-ro", sign)
        self.assertNotIn("export-secret", sign)
        self.assertIn('rm -rf "$GNUPGHOME"', sign)
        # Both checks are on in the .repo file, which the site serves from git (not the bucket).
        self.assertIn("repo_gpgcheck=1", (ROOT / "site" / "rpm" / "nulavio.repo").read_text(encoding="utf-8"))
        test = (ROOT / "scripts" / "release" / "test_signed_repo.sh").read_text(encoding="utf-8")
        self.assertIn("tampered", test)

    def test_kms_setup_refuses_a_role_whose_trust_is_not_the_reviewed_file(self):
        # #326: the role is never rewritten by the script, so a wider trust left in the account must stop it.
        setup = (ROOT / "scripts" / "release" / "kms_setup.sh").read_text(encoding="utf-8")
        exists = setup[setup.index('if aws iam get-role --role-name "$role"') : setup.index("    aws iam create-role")]
        self.assertIn("--query Role.AssumeRolePolicyDocument", exists)
        self.assertIn('"$work/trust-live.json" "$work/release-signing-trust.json" ||', exists)
        self.assertIn("exit 1", exists)

    def test_kms_signing_passes_credentials_by_name_only(self):
        sign = (ROOT / "scripts" / "release" / "sign_repo.sh").read_text(encoding="utf-8")
        # AWS credentials reach the signing container as inherited variables (podman -e NAME), never as
        # NAME=value on a command line, where other users could read them in /proc.
        self.assertIn("-e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN -e AWS_REGION", sign)
        self.assertNotRegex(sign, r"-e AWS_[A-Z_]+=")
        self.assertIn("aws configure export-credentials --format env", sign)
        # KMS does only the RSA operation: the packages and the metadata are signed by openpgp_sign.py,
        # against the published key, and the public key copied to the repository is that one.
        self.assertIn('--define "_openpgp_sign kms"', sign)
        self.assertIn("/nulavio-release/openpgp_sign.py --public-key /public/key.asc", sign)
        self.assertIn("cp /public/key.asc /repo/nulavio-packages.asc", sign)
        publish = (ROOT / "scripts" / "release" / "publish_release.sh").read_text(encoding="utf-8")
        self.assertIn('openpgp_sign.py" --public-key "$published" --kms-key-id "$kms"', publish)
        # Whatever signed it, SHA256SUMS is checked with only the published key before anything is staged.
        self.assertIn('--verify "$stage/github/SHA256SUMS.asc"', publish)
        test = (ROOT / "scripts" / "release" / "test_kms_signing.sh").read_text(encoding="utf-8")
        self.assertIn("tampered", test)
        self.assertIn("test_kms_signing.sh", (ROOT / "scripts" / "release" / "rehearse_release.sh").read_text(encoding="utf-8"))

    def test_the_apt_repository_is_signed_through_the_same_kms_signer_and_checked_by_apt(self):
        sign = (ROOT / "scripts" / "release" / "sign_apt_repo.sh").read_text(encoding="utf-8")
        # Signing happens on the host, through openpgp_sign.py and the published key; nothing secret
        # enters the container that builds the indexes.
        self.assertIn(
            'python3 -I "$release/openpgp_sign.py" --public-key "$tmp/key.asc" --kms-key-id "$NULAVIO_KMS_KEY_ID"', sign
        )
        container = sign[sign.index("podman run") : sign.index("dists=$out/dists/$suite")]
        self.assertNotIn("AWS_", container)
        self.assertNotIn("GNUPGHOME", container)
        self.assertNotIn("-e ", container)
        test = (ROOT / "scripts" / "release" / "test_apt_repo.sh").read_text(encoding="utf-8")
        for refused in ("a changed $name was accepted", "signed by another key was accepted"):
            self.assertIn(refused, test)
        self.assertIn("for name in index package inrelease; do", test)
        self.assertIn("test_apt_repo.sh", (ROOT / "scripts" / "release" / "rehearse_release.sh").read_text(encoding="utf-8"))


class UpstreamWatchTest(unittest.TestCase):
    """Update SLA: the watcher's verdicts from Mozilla's release history."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "scripts" / "release"))
        import watch_upstream

        self.watch = watch_upstream
        self.history = {"157.0": "2026-09-29", "158.0": "2026-10-13", "158.0.1": "2026-10-20", "153.5.1": "2026-10-20"}

    def at(self, text: str):
        import datetime as dt

        return dt.datetime.fromisoformat(text).replace(tzinfo=dt.UTC)

    def test_up_to_date_ignores_older_and_esr_lines(self):
        result = self.watch.status("158.0.1", self.history, self.at("2026-10-27T00:00:00"))
        self.assertEqual(result["state"], "up-to-date")

    def test_pending_then_overdue_after_72_hours(self):
        history = {**self.history, "158.0.2": "2026-10-28"}
        pending = self.watch.status("158.0.1", history, self.at("2026-10-29T12:00:00"))
        self.assertEqual((pending["state"], pending["first"], pending["hours_left"]), ("pending", "158.0.2", 36.0))
        overdue = self.watch.status("158.0.1", history, self.at("2026-10-31T00:00:01"))
        self.assertEqual(overdue["state"], "overdue")
        self.assertIn("OVERDUE", self.watch.describe(overdue))

    def test_the_earliest_newer_release_sets_the_deadline(self):
        history = {**self.history, "159.0": "2026-11-06", "158.0.2": "2026-10-28"}
        result = self.watch.status("158.0.1", history, self.at("2026-10-28T01:00:00"))
        self.assertEqual(result["first"], "158.0.2")
        self.assertEqual(result["newer"], ["158.0.2", "159.0"])

    def test_pinned_version_is_the_built_one(self):
        engine = json.loads((ROOT / "browser" / "build" / "engine.json").read_text())
        self.assertRegex(engine["firefox"], r"^\d+\.\d+(\.\d+)?$")
        workflow = (ROOT / ".github" / "workflows" / "upstream.yml").read_text()
        self.assertIn("watch_upstream.py", workflow)
        self.assertIn("contents: read", workflow)


if __name__ == "__main__":
    unittest.main()
