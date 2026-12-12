"""The toolbar profile selector's "Always open <site> in this profile", under Node (tests/lib/popup_site_rule_driver.mjs).

The popup's own code (browser/shell/profiles/popup.js: renderSite and act) runs against the real NulavioRouting module
(ruleFor, addRule), and the real decide() (NulavioRouter) says where a link to the site goes afterwards. No
integration test clicks this button in the engine yet.

#1141: routing lets an exact-host rule win over a domain rule. The click always added a rule for the site's registrable
domain, so with a host rule for the site that named another profile, kept the site where it was opened, or named a
profile that is gone (a profile that got its deleted destination's id since #1130), it said "added" and changed nothing
for that host. The click now replaces the site's matching rule, with that rule's own match and value, and the button
and the site line name that scope; with no rule for the site, it adds the domain rule as before.
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "lib"))

from node_tool import requires_node  # noqa: E402

SHELL = ROOT / "browser" / "shell"
POPUP = SHELL / "profiles" / "popup.js"
MODULE = SHELL / "modules" / "NulavioRouting.sys.mjs"
ROUTER = SHELL / "modules" / "NulavioRouter.sys.mjs"
HERE = "/profiles/current"
HOST = "www.bank.example"
DOMAIN = "bank.example"


def here_rule(match: str, value: str) -> dict:
    return {"match": match, "value": value, "action": "open-in", "profileId": 1, "profilePath": HERE}


@requires_node
class AlwaysOpenHereTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        done = subprocess.run(
            ["node", str(ROOT / "tests" / "lib" / "popup_site_rule_driver.mjs"), str(POPUP), str(MODULE), str(ROUTER)],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        cls.cases = json.loads(done.stdout)

    def assertOpensHere(self, case: dict) -> None:
        """A link to the site stays in this profile, and one from another profile is sent to this profile's directory."""
        self.assertEqual(case["here"]["reason"], "already-here", case)
        self.assertEqual(case["fromOther"]["action"], "open-in", case)
        self.assertEqual((case["fromOther"]["profileId"], case["fromOther"]["profilePath"]), (1, HERE), case)

    def test_a_host_rule_for_another_profile_is_replaced_not_shadowed(self):
        case = self.cases["host_elsewhere"]
        self.assertEqual(case["shown"]["line"], f"routingSiteOpensIn({HOST}|Other)", case)
        self.assertEqual(case["shown"]["buttons"], [f"routingAlwaysHere({HOST})", "routingRemoveRule"], case)
        self.assertEqual(case["rules"], [here_rule("host", HOST)], case)
        self.assertEqual(case["said"], [["ok", "doneSaved"]], case)
        self.assertOpensHere(case)

    def test_a_host_rule_whose_profile_is_gone_is_replaced(self):
        """#1141 comment: this profile got the id of the host rule's deleted destination, so the rule reads as missing;
        a link from another profile then stopped on the missing-destination page."""
        case = self.cases["host_missing"]
        self.assertEqual(case["shown"]["line"], "routingTargetMissing", case)
        self.assertTrue(case["shown"]["error"], case)
        self.assertEqual(case["shown"]["buttons"], [f"routingAlwaysHere({HOST})", "routingRemoveRule"], case)
        self.assertEqual(case["rules"], [here_rule("host", HOST)], case)
        self.assertEqual(case["said"], [["ok", "doneSaved"]], case)
        self.assertOpensHere(case)

    def test_a_host_rule_that_keeps_the_site_where_it_opens_is_replaced(self):
        case = self.cases["host_stay"]
        self.assertEqual(case["shown"]["buttons"], [f"routingAlwaysHere({HOST})"], case)
        self.assertEqual(case["rules"], [here_rule("host", HOST)], case)
        self.assertEqual(case["said"], [["ok", "doneSaved"]], case)
        self.assertOpensHere(case)

    def test_a_domain_rule_is_replaced_as_a_domain_rule(self):
        # As before #1141, but said as a change of the rule, not an addition.
        case = self.cases["domain_elsewhere"]
        self.assertEqual(case["shown"]["line"], f"routingSiteOpensIn({DOMAIN}|Other)", case)
        self.assertEqual(case["shown"]["buttons"], [f"routingAlwaysHere({DOMAIN})", "routingRemoveRule"], case)
        self.assertEqual(case["rules"], [here_rule("domain", DOMAIN)], case)
        self.assertEqual(case["said"], [["ok", "doneSaved"]], case)
        self.assertOpensHere(case)

    def test_with_no_rule_for_the_site_the_domain_rule_is_added_as_before(self):
        # Regression guard: passes before and after #1141. Another host's rule of the same domain is left as it was.
        case = self.cases["none"]
        self.assertEqual(case["shown"]["line"], "", case)
        self.assertEqual(case["shown"]["buttons"], [f"routingAlwaysHere({DOMAIN})"], case)
        other = {**here_rule("host", "mail.bank.example"), "profileId": 3, "profilePath": "/profiles/third"}
        self.assertEqual(case["rules"], [other, here_rule("domain", DOMAIN)], case)
        self.assertEqual(case["said"], [["ok", "doneAdded"]], case)
        self.assertOpensHere(case)

    def test_a_host_rule_that_already_names_this_profile_offers_only_its_removal(self):
        # Only its removal, as before #1141; the site line names the host the rule is for since.
        case = self.cases["host_here"]
        self.assertEqual(case["shown"]["line"], f"routingSiteOpensIn({HOST}|Here)", case)
        self.assertEqual(case["shown"]["buttons"], ["routingRemoveRule"], case)
        self.assertFalse(case["clicked"], case)
        self.assertEqual(case["rules"], [here_rule("host", HOST)], case)


if __name__ == "__main__":
    unittest.main()
