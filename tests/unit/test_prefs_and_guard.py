"""Preference files and Nulavio Guard rules."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "launcher"))
sys.path.insert(0, str(ROOT / "tests" / "lib"))

from node_tool import requires_node  # noqa: E402
from nulavio_launcher import guard, paths, prefs, profile  # noqa: E402

# Prefs that weaken protections the project promises never to weaken
# (sandbox, isolation, signatures, TLS/certs, Safe Browsing, updates).
FORBIDDEN = {
    "security.sandbox.content.level": lambda v: v < 4,
    "security.sandbox.rdd.level": lambda v: True,
    "security.sandbox.socket.process.level": lambda v: True,
    "fission.autostart": lambda v: v is False,
    "xpinstall.signatures.required": lambda v: v is False,
    "extensions.webextensions.remote": lambda v: v is False,
    "security.tls.version.min": lambda v: v < 3,
    "security.cert_pinning.enforcement_level": lambda v: v < 1,
    "security.OCSP.enabled": lambda v: v == 0,
    "browser.safebrowsing.phishing.enabled": lambda v: v is False,
    "browser.safebrowsing.malware.enabled": lambda v: v is False,
    "browser.safebrowsing.downloads.enabled": lambda v: v is False,
    "app.update.enabled": lambda v: True,
    "extensions.update.enabled": lambda v: v is False,
    "extensions.blocklist.enabled": lambda v: v is False,
    "services.settings.server": lambda v: True,
    "network.dns.disableIPv6": lambda v: True,
}


class BaselineTest(unittest.TestCase):
    def setUp(self):
        self.baseline = profile.baseline_prefs()

    def test_every_pref_is_documented(self):
        for pref in self.baseline:
            with self.subTest(pref=pref.name):
                self.assertIn(pref.mode, prefs.VALID_MODES)
                self.assertTrue(pref.category, "missing @category")
                if pref.mode == "seed":
                    self.assertIn(pref.meta.get("seed"), {"ordinary", "protective"})
                self.assertGreater(len(pref.why), 20, "missing or too short @why")

    def test_no_protection_is_weakened(self):
        for pref in self.baseline:
            check = FORBIDDEN.get(pref.name)
            if check:
                self.assertFalse(check(pref.value), f"{pref.name}={pref.value!r} weakens a protection")
            self.assertFalse(pref.name.startswith(("security.sandbox.", "marionette.", "remote.", "devtools.debugger.remote")))

    def test_no_remote_endpoints_are_introduced(self):
        for pref in self.baseline:
            if isinstance(pref.value, str):
                self.assertFalse(pref.value.startswith(("http://", "https://")), f"{pref.name} points to a server")

    def test_privacy_defaults_present(self):
        names = {p.name: p.value for p in self.baseline}
        self.assertIs(names["datareporting.healthreport.uploadEnabled"], False)
        self.assertIs(names["dom.security.https_only_mode"], True)
        self.assertEqual(names["browser.contentblocking.category"], "strict")
        self.assertEqual(names["browser.startup.homepage"], "@STARTPAGE_URL@")

    def test_unsafe_renegotiation_is_shown_as_broken_and_watched(self):
        # #1319: a TLS 1.2 server without secure renegotiation (RFC 5746) is shown as not secure, not as secure.
        # Only how it is shown: refusing the connection (require_safe_negotiation) stays the engine's default.
        baseline = {p.name: p for p in self.baseline}
        pref = baseline["security.ssl.treat_unsafe_negotiation_as_broken"]
        self.assertIs(pref.value, True)
        self.assertEqual((pref.mode, pref.meta.get("seed"), pref.category), ("seed", "protective", "https"))
        self.assertGreater(len(pref.tradeoff), 20, "missing or too short @tradeoff")
        self.assertNotIn("security.ssl.require_safe_negotiation", baseline)
        guard_module = (ROOT / "browser" / "shell" / "modules" / "NulavioGuard.sys.mjs").read_text(encoding="utf-8")
        start = guard_module.index("WATCHED_PREFS = Object.freeze([")
        watched = guard_module[start : guard_module.index("]);", start)]
        for name in ("security.ssl.treat_unsafe_negotiation_as_broken", "security.ssl.require_safe_negotiation"):
            with self.subTest(watched=name):
                self.assertIn(f'"{name}",', watched, "a change made outside the browser must be reported at the next start")

    def test_parser_rejects_garbage_and_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.js"
            bad.write_text('user_pref("a.b", true);\nuser_pref("a.b", false);\n')
            with self.assertRaises(prefs.PrefFileError):
                prefs.parse_annotated(bad)
            bad.write_text("pref_without_call\n")
            with self.assertRaises(prefs.PrefFileError):
                prefs.parse_annotated(bad)
            bad.write_text('// @mode sometimes\nuser_pref("a.b", true);\n')
            with self.assertRaises(prefs.PrefFileError):
                prefs.parse_annotated(bad)

    def test_gecko_saved_strings_have_literal_controls_and_escaped_line_endings(self):
        value = 'a\tb\v\f\x08\x1c\x85\u2028\u2029"\\\r\nend'
        raw = '"a\tb\v\f\x08\x1c\x85\u2028\u2029' + r'\"\\\r\nend"'
        self.assertEqual(prefs.parse_user_prefs(f'user_pref("example", {raw});\r\n'), {"example": value})
        with self.assertRaises(prefs.PrefFileError):
            prefs.parse_value(raw)

    def test_format_roundtrip_and_escaping(self):
        line = prefs.format_pref("x.y", 'say "hi" \\ there')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.js"
            path.write_text(line + '\nuser_pref("n", 3);\nuser_pref("n", 4);\n')
            values = prefs.read_user_prefs(path)
        self.assertEqual(values["x.y"], 'say "hi" \\ there')
        self.assertEqual(values["n"], 4, "last value must win, as in the engine")
        with self.assertRaises(prefs.PrefFileError):
            prefs.format_pref('bad"); evil("', True)

    def test_a_pref_name_with_a_trailing_line_feed_is_refused(self):
        # #1053: `$` also matches before one final line feed; the line written would be split in two.
        for bad in ("a.b\n", "a.b\r\n", "\n"):
            with self.subTest(name=bad), self.assertRaises(prefs.PrefFileError):
                prefs.format_pref(bad, True)


MOZILLA_AI_OFF = {  # decision D-UX7: the Nulavio assistant (ADR 0007) is the one AI path
    "browser.ml.chat.enabled": False,
    "browser.ml.chat.page": False,
    "browser.ml.chat.menu": False,
    "browser.ml.chat.shortcuts": False,
    "browser.ai.control.sidebarChatbot": "blocked",
    "browser.ai.control.smartTabGroups": "blocked",
    "browser.ai.control.linkPreviewKeyPoints": "blocked",
    "browser.ai.control.smartWindow": "blocked",
    "browser.tabs.groups.smart.enabled": False,
    "browser.ml.linkPreview.enabled": False,
    "extensions.ml.enabled": False,
    "nimbus.rollouts.enabled": False,
}
NO_REGION_LOOKUP = {  # no request to Mozilla's location service on a new profile (review 2026-11-09, RT-1)
    "browser.region.network.url": "",
    "browser.region.update.enabled": False,
}
NO_DRM_UPDATE_PROBE = {  # no request to Google about a DRM module that is off (issue #103)
    "media.gmp-widevinecdm.allow-chromium-update": False,
}
# No feature tips from Mozilla's messaging system (#929): since the 161 engine the tab group tips have no gate of their
# own, and they load Mozilla's artwork from its CDN. A default the person turns on in Settings, never locked.
NO_FEATURE_TIPS = {
    "browser.newtabpage.activity-stream.asrouter.userprefs.cfr.features": False,
}
# The two daily checks at Mozilla's update server say nothing about the system or the distribution (issue #126).
UPDATE_CHECKS = {
    "media.gmp-manager.url": "GMP",
    "extensions.systemAddon.update.url": "SystemAddons",
}
FINGERPRINTING = "privacy.fingerprintingProtection.overrides"  # docs/research/fingerprinting.md
# Changing these breaks sites or accessibility; they belong to an opt-in mode, never to the default. The time
# zone left this list on 2026-11-14 by the maintainer's decision, with a per-site switch (ADR 0017), and reduced
# motion with a setting and a bar that offers it (ADR 0018).
NEVER_BY_DEFAULT = {
    "AllTargets",
    "JSLocale",
    "CSSPrefersColorScheme",
    "KeyboardEvents",
    "RoundWindowSize",
}
TRACK_B_ONLY = {  # Mozilla account, promos and artwork in the Nulavio build (D-UX8, WCS-10)
    "identity.fxaccounts.enabled": False,
    "browser.aboutaddons.novaThemesPickerEnabled": False,
    "sidebar.verticalTabs.dragToPinPromo.dismissed": True,  # #925: no drag-to-pin card with Mozilla artwork
    "browser.topsites.useRemoteSetting": False,
    "browser.newtabpage.activity-stream.default.sites": "",
    "nulavio.vault.phone.pairing": True,  # D10 revised 2026-11-10: connecting a phone is offered
}


def branding_prefs() -> dict:
    """pref("name", value[, sticky]); lines of the Track B branding defaults."""
    text = (ROOT / "browser" / "branding" / "nulavio" / "pref" / "firefox-branding.js").read_text(encoding="utf-8")
    out = {}
    for name, raw in re.findall(r'^pref\("([^"]+)",\s*(.+?)(?:,\s*sticky)?\);', text, re.M):
        out[name] = {"true": True, "false": False}.get(raw, raw.strip('"') if raw.startswith('"') else raw)
    return out


class MozillaAiAndAccountTest(unittest.TestCase):
    def test_mozilla_ai_is_off_in_both_tracks_with_the_same_values(self):
        baseline = {p.name: p for p in profile.baseline_prefs()}
        branding = branding_prefs()
        for name, value in MOZILLA_AI_OFF.items():
            with self.subTest(pref=name):
                self.assertIn(name, baseline, "Track A needs it too (baseline.js)")
                self.assertEqual(baseline[name].value, value)
                self.assertEqual(baseline[name].mode, "seed", "a default the person can change, not enforced")
                self.assertEqual(branding.get(name), value, "Track B default (firefox-branding.js)")

    def test_no_region_lookup_in_either_track(self):
        baseline = {p.name: p for p in profile.baseline_prefs()}
        branding = branding_prefs()
        for name, value in NO_REGION_LOOKUP.items():
            with self.subTest(pref=name):
                self.assertEqual(baseline[name].value, value, "Track A (baseline.js)")
                self.assertEqual(baseline[name].mode, "seed")
                self.assertEqual(branding.get(name), value, "Track B default (firefox-branding.js)")

    def test_no_drm_update_probe_in_either_track(self):
        baseline = {p.name: p for p in profile.baseline_prefs()}
        branding = branding_prefs()
        for name, value in NO_DRM_UPDATE_PROBE.items():
            with self.subTest(pref=name):
                self.assertEqual(baseline[name].value, value, "Track A (baseline.js)")
                self.assertEqual(baseline[name].mode, "seed")
                self.assertEqual(branding.get(name), value, "Track B default (firefox-branding.js)")
        for names in (set(baseline), set(branding)):
            self.assertFalse(
                {"media.eme.enabled", "media.gmp-widevinecdm.enabled", "media.gmp-provider.enabled"} & names,
                "DRM itself stays the engine's and the person's switch",
            )

    def test_no_feature_tips_from_mozilla_in_either_track(self):
        baseline = {p.name: p for p in profile.baseline_prefs()}
        branding_text = (ROOT / "browser" / "branding" / "nulavio" / "pref" / "firefox-branding.js").read_text(encoding="utf-8")
        for name, value in NO_FEATURE_TIPS.items():
            with self.subTest(pref=name):
                self.assertEqual(baseline[name].value, value, "Track A (baseline.js)")
                self.assertEqual(baseline[name].mode, "seed", "the switch in Settings must keep working")
                self.assertEqual(branding_prefs().get(name), value, "Track B default (firefox-branding.js)")
                self.assertNotIn(f'lockPref("{name}"', branding_text)
                self.assertNotRegex(branding_text, rf'pref\("{re.escape(name)}",[^)]*sticky')

    def test_the_update_checks_name_neither_the_system_nor_the_distribution(self):
        """The values as written. That they are still the engine's own addresses with only those three fields
        replaced is checked against the engine's files, on the engine (test_mozilla_features 03d)."""
        baseline = {p.name for p in profile.baseline_prefs()}
        branding = branding_prefs()
        for name, product in UPDATE_CHECKS.items():
            with self.subTest(pref=name):
                self.assertEqual(
                    branding.get(name),
                    f"https://aus5.mozilla.org/update/3/{product}/%VERSION%/%BUILD_ID%/%BUILD_TARGET%/%LOCALE%/%CHANNEL%"
                    "/Linux/default/default/update.xml",
                )
                # Track A runs the distribution's engine: a seed would freeze an address that engine may change.
                self.assertNotIn(name, baseline)

    def test_fingerprinting_additions_are_the_same_in_both_tracks_and_watched(self):
        baseline = {p.name: p for p in profile.baseline_prefs()}
        value = branding_prefs()[FINGERPRINTING]
        self.assertEqual(baseline[FINGERPRINTING].value, value, "Track A seeds what the Nulavio build has by default")
        self.assertEqual(baseline[FINGERPRINTING].mode, "seed")
        items = value.split(",")
        self.assertTrue(all(re.fullmatch(r"[+-][A-Za-z0-9]+", item) for item in items), items)
        self.assertEqual(len(items), len(set(items)))
        # The quick canvas mode leaves raw pixel reads alone: it must be off for the full one to apply.
        self.assertIn("-EfficientCanvasRandomization", items)
        self.assertEqual({item[1:] for item in items} & NEVER_BY_DEFAULT, set())
        guard = (ROOT / "browser" / "shell" / "modules" / "NulavioGuard.sys.mjs").read_text(encoding="utf-8")
        watched = guard[guard.index("WATCHED_PREFS = Object.freeze([") : guard.index("]);", guard.index("WATCHED_PREFS"))]
        for entry in ('"privacy.fingerprintingProtection",', '"privacy.fingerprintingProtection.",'):
            self.assertIn(entry, watched, "a change made outside the browser must be reported at the next start")

    def test_account_promos_and_mozilla_tiles_are_off_in_the_nulavio_build(self):
        branding = branding_prefs()
        for name, value in TRACK_B_ONLY.items():
            with self.subTest(pref=name):
                self.assertEqual(branding.get(name), value)

    def test_branding_prefs_weaken_nothing(self):
        for name, value in branding_prefs().items():
            check = FORBIDDEN.get(name)
            if check:
                self.assertFalse(check(value), f"{name}={value!r} weakens a protection")
            self.assertFalse(name.startswith(("security.sandbox.", "marionette.", "remote.")), name)


class GuardTest(unittest.TestCase):
    def audit(self, prefs_js: str = "", user_js: str = ""):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "prefs.js").write_text(prefs_js)
            Path(tmp, "user.js").write_text(user_js)
            return guard.audit(Path(tmp))

    def test_rules_file_is_valid(self):
        rules = guard.load_rules()
        self.assertGreaterEqual(len(rules), 10)

    def test_clean_profile_has_no_findings(self):
        self.assertEqual(self.audit(), [])

    def test_detects_weakened_sandbox_and_automation(self):
        findings = self.audit(
            prefs_js='user_pref("security.sandbox.content.level", 0);\n',
            user_js='user_pref("marionette.port", 2828);\n',
        )
        severities = {f.pref: f.severity for f in findings}
        self.assertEqual(severities["security.sandbox.content.level"], "critical")
        self.assertEqual(severities["marionette.port"], "critical")

    def test_user_js_overrides_prefs_js(self):
        findings = self.audit(
            prefs_js='user_pref("xpinstall.signatures.required", false);\n',
            user_js='user_pref("xpinstall.signatures.required", true);\n',
        )
        self.assertEqual(findings, [])

    def test_user_choices_are_info_only(self):
        findings = self.audit(prefs_js='user_pref("dom.security.https_only_mode", false);\n')
        self.assertEqual([(f.pref, f.severity) for f in findings], [("dom.security.https_only_mode", "info")])

    def test_unsafe_renegotiation_shown_as_secure_is_reported(self):
        # #1319: the seeded default turned off is a user choice, reported as info like HTTPS-Only.
        name = "security.ssl.treat_unsafe_negotiation_as_broken"
        findings = self.audit(prefs_js=f'user_pref("{name}", false);\n')
        self.assertEqual([(f.pref, f.severity) for f in findings], [(name, "info")])
        self.assertEqual(self.audit(prefs_js=f'user_pref("{name}", true);\n'), [])


@requires_node
class GuardLauncherSeedTest(unittest.TestCase):
    """#1319: a seed the baseline adds for a watched setting after profiles were in use. Such a profile's Guard record
    has no value for it, and at the first start after the update the source launcher writes the seed's value into its
    prefs.js, so the Guard took the launcher's write for a change made outside the browser. The Guard now leaves out a
    change of a setting in SEEDS_ADDED_LATER from no value to exactly the seed's (by the setting and the two values,
    whoever wrote it). The engine does not save that value, equal to the build's default, so at the next start it is
    gone: the Guard leaves out a change of a watched setting from a value to none where the default branch holds
    exactly that value, as the value in effect did not change. Anything else about the setting is still reported
    (tests/lib/guard_own_writes_driver.mjs runs the Guard's own check over both starts)."""

    TREAT = "security.ssl.treat_unsafe_negotiation_as_broken"
    # Seeds of watched settings that came in the same change as the watch (725d7924, 24e25136), before
    # the first release (v160.0-0.1). The fingerprinting set is also the Shell's own since #654.
    FROM_THE_START = frozenset(
        {
            "dom.security.https_only_mode",
            "browser.startup.homepage",
            "browser.newtabpage.enabled",
            "browser.contentblocking.category",
            "privacy.fingerprintingProtection.overrides",
        }
    )

    @classmethod
    def setUpClass(cls):
        shell = ROOT / "browser" / "shell" / "modules"
        modules = [str(shell / name) for name in ("NulavioGuard.sys.mjs", "NulavioFingerprinting.sys.mjs")]
        done = subprocess.run(
            ["node", str(ROOT / "tests" / "lib" / "guard_own_writes_driver.mjs"), *modules],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        cls.out = json.loads(done.stdout)["launcherSeed"]
        cls.guard_module = (shell / "NulavioGuard.sys.mjs").read_text(encoding="utf-8")

    def test_the_launchers_seed_is_not_reported(self):
        case = self.out["seeded"]
        self.assertEqual(case["atCheck"]["prefs"], {self.TREAT: True}, "the case the issue is about did not happen")
        self.assertEqual(case["reported"], [])
        self.assertEqual(case["after"]["pending"], [])
        self.assertEqual(case["after"]["prefs"], {self.TREAT: True})  # the record holds it from now on

    def test_the_value_the_engine_did_not_save_is_not_reported_at_the_next_start(self):
        # The start after the launcher's write: prefs.js has no value (the engine saves none equal to the default),
        # the record holds the seed's, and the default branch holds it too.
        case = self.out["dropped"]
        self.assertEqual(self.out["seeded"]["after"]["prefs"], {self.TREAT: True})
        self.assertEqual(case["reported"], [])
        self.assertEqual(case["after"]["pending"], [])
        self.assertEqual(case["after"]["prefs"], {})  # the record follows: no value of the profile's own
        # The same rule, by the value in effect, for the seeds that came with the watch on a profile the launcher made.
        self.assertEqual(self.out["droppedFromTheStart"]["reported"], [])

    def test_anything_else_about_the_setting_is_reported(self):
        self.assertEqual(self.out["off"]["reported"], [[self.TREAT, None, False]])
        self.assertEqual(self.out["fromOff"]["reported"], [[self.TREAT, False, True]])
        # Taken out where the default branch has no value for it, or holds off: what is in effect is not the seed's.
        self.assertEqual(self.out["removed"]["reported"], [[self.TREAT, True, None]])
        self.assertEqual(self.out["removedDefaultOff"]["reported"], [[self.TREAT, True, None]])
        # Turned off, or locked off, after the launcher's write; locked off where the record had no value.
        self.assertEqual(self.out["offAfterSeed"]["reported"], [[self.TREAT, True, False]])
        self.assertEqual(self.out["lockedOff"]["reported"], [[self.TREAT, True, False]])
        self.assertEqual(self.out["lockedOffFromNone"]["reported"], [[self.TREAT, None, False]])
        # A watched setting that is not listed is reported as before, also from none to its seed's value.
        self.assertEqual(self.out["other"]["reported"], [["dom.security.https_only_mode", None, True]])

    def test_the_value_in_effect_goes_by_kind_name_and_the_default(self):
        self.assertEqual(
            self.out["inEffect"],
            {
                "same": 0,
                "defaultOff": 1,
                "defaultOne": 1,
                "noDefault": 1,
                "noDefaults": 1,
                "toFalse": 1,
                "fromNone": 1,
                "otherName": 1,
                "inherited": 1,
                "otherKind": 1,
            },
        )

    def test_the_filter_goes_by_kind_name_and_both_values(self):
        self.assertEqual(
            self.out["filter"],
            {
                "same": 0,
                "fromFalse": 1,
                "toFalse": 1,
                "toOne": 1,
                "toText": 1,
                "otherName": 1,
                "inherited": 1,
                "otherKind": 1,
            },
        )

    def test_the_list_holds_the_baselines_seeds_of_watched_settings(self):
        start = self.guard_module.index("WATCHED_PREFS = Object.freeze([")
        watched = re.findall(r'^\s*"([^"]+)",', self.guard_module[start : self.guard_module.index("]);", start)], re.M)
        self.assertIn(self.TREAT, watched)
        seeds = {p.name: p.value for p in profile.baseline_prefs() if p.mode == "seed"}

        def is_watched(name: str) -> bool:
            return any(name.startswith(entry) if entry.endswith(".") else name == entry for entry in watched)

        listed = self.out["seeds"]
        self.assertEqual(listed, {self.TREAT: True})
        for name, value in listed.items():
            with self.subTest(listed=name):
                self.assertTrue(is_watched(name))
                self.assertIs(seeds.get(name), value, "the value the launcher writes is the baseline's seed")
        # A seed added for a watched setting is listed, or every profile the launcher ran reports it once.
        for name in seeds:
            if is_watched(name):
                with self.subTest(seed=name):
                    self.assertIn(name, set(listed) | self.FROM_THE_START)


class ConfigFilesTest(unittest.TestCase):
    def test_providers_reference_locked_extensions(self):
        from nulavio_launcher import extensions

        lock = extensions.load_lock()
        data = profile.load_providers()
        self.assertIn(data["default"], data["providers"])
        for key, provider in data["providers"].items():
            with self.subTest(provider=key):
                if provider["extension"]:
                    self.assertIn(provider["extension"], lock)
                self.assertIn("signon.rememberSignons", provider["prefs"])
        self.assertTrue(data["providers"]["builtin"]["prefs"]["signon.rememberSignons"])
        for key in ("proton-pass", "keepassxc", "bitwarden", "1password"):
            self.assertFalse(data["providers"][key]["prefs"]["signon.rememberSignons"])

    def test_config_dir_layout(self):
        self.assertTrue((paths.config_dir() / "prefs" / "baseline.js").is_file())
        self.assertTrue((paths.config_dir() / "guard-rules.json").is_file())


if __name__ == "__main__":
    unittest.main()
