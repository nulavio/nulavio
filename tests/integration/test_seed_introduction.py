"""A launcher profile that already has values when two preferences first enter the baseline."""

from __future__ import annotations

import json
import unittest

import harness

from nulavio_launcher import prefs, profile


AUTOMATION = ("marionette.port", "remote.prefs.recommended")


class ExistingProfileSession(harness.Session):
    def prepare(self) -> list[str]:
        command = self.nulavio("run", "--dry-run", "--profile", self.profile_name)
        # Pick an unused Marionette port after the launcher's audit, as in Session.prepare.
        user_js = self.profile_dir / "user.js"
        self.launcher_user_js = user_js.read_bytes()
        with user_js.open("a", encoding="utf-8") as file:
            for name in AUTOMATION:
                file.write(prefs.format_pref(name, harness.TEST_PREFS[name]) + "\n")
        return harness.engine_command(command.stdout)


@unittest.skipUnless(harness.engine_available(), "no supported Gecko engine installed")
class SeedIntroductionTest(unittest.TestCase):
    def test_saved_value_and_new_protection_across_two_engine_starts(self):
        session = ExistingProfileSession()
        self.addCleanup(session.cleanup)
        session.nulavio("setup", "--yes", "--no-ublock", "--profile", session.profile_name)
        ordinary = "browser.startup.homepage"
        protection = "privacy.query_stripping.strip_list"
        default = next(p.value for p in profile.baseline_prefs() if p.name == protection)
        extended = default + " extra-local-parameter"
        saved = session.profile_dir / "prefs.js"
        saved.write_text(
            f'user_pref("{ordinary}", "about:blank#first\tsecond");\nuser_pref("{protection}", "earlier\tlist");\n',
            encoding="utf-8",
        )

        def report():
            files = [saved, session.profile_dir / "nulavio" / "settings.json"]
            before = [f.read_bytes() for f in files]
            # doctor also checks the host, whose status is independent of these profile findings.
            rows = json.loads(session.nulavio("doctor", "--json", check=False).stdout)
            self.assertEqual([f.read_bytes() for f in files], before)
            return [r["detail"] for r in rows if r["area"] == "defaults" and r["name"].endswith(protection)]

        (upcoming,) = report()
        self.assertIn("will replace a different saved value", upcoming)
        for expected in (default, extended):
            client = session.start()
            self.assertEqual(
                client.chrome("""
                return [Services.prefs.getBoolPref("remote.prefs.recommended"),
                        Services.prefs.getBoolPref("browser.safebrowsing.phishing.enabled"),
                        Services.prefs.getBoolPref("browser.safebrowsing.malware.enabled"),
                        Services.prefs.getBoolPref("browser.safebrowsing.downloads.enabled"),
                        Services.prefs.getBoolPref("extensions.update.enabled")];
            """),
                [False, True, True, True, True],
            )
            actual = client.chrome(
                "return [Services.prefs.getStringPref(arguments[0]), Services.prefs.getStringPref(arguments[1])];",
                [ordinary, protection],
            )
            self.assertEqual(actual, ["about:blank#first\tsecond", expected])
            client.chrome(
                'Services.prefs.clearUserPref("marionette.port"); Services.prefs.clearUserPref("remote.prefs.recommended");'
                "Services.prefs.setStringPref(arguments[0], arguments[1]);"
                "Services.prefs.savePrefFile(null);",
                [protection, extended],
            )
            session.stop()
            (session.profile_dir / "user.js").write_bytes(session.launcher_user_js)
            persisted = prefs.read_user_prefs(saved)
            self.assertTrue(persisted.keys().isdisjoint(AUTOMATION))
            self.assertEqual(persisted[protection], extended)
            # The port of the old process must not be used to connect to the next one.
            (session.profile_dir / "MarionetteActivePort").unlink(missing_ok=True)
            (historical,) = report()
            self.assertIn("introduced", historical)
            self.assertNotIn("next start", historical)
