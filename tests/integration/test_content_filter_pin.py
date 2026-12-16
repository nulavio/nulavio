"""uBlock Origin's first install in the Nulavio build is bound to the lock's SHA-256 and version (#624, #643).

The build's `distribution/policies.json` installs uBlock Origin on a new profile through `ExtensionSettings`, with
`install_hash` and `install_version` from browser/distribution/extensions.lock.json (scripts/build/make_distribution.py).
Engine patch 0017 hands both to the engine's install, which refuses a file that differs. Each test runs a disposable
copy of the application whose policy names another SHA-256, as a replaced file at addons.mozilla.org would look:

1. on a new profile uBlock Origin is not installed, about:policies records the hash failure under ExtensionSettings,
   and the Shell reports no filter (the new tab's "No filter installed" line);
2. a profile whose uBlock Origin is already installed keeps it when the pin stops matching: the policy's install
   runs again at every start for an add-on whose source is not its address, and a refused download changes nothing.

`tests/integration/test_content_filter.py` covers the other side: with the build's own policy, the pinned file is
installed. `tests/integration/test_settings_policies.py` checks that the policies in effect, the two keys included,
are the build's own (the patch adds them to the policy schema; without it the engine strips them).

It needs the network, as a first start does: the policy downloads the file from addons.mozilla.org. A run without it
is skipped and says so, or fails where the run requires the network (NULAVIO_REQUIRE_NETWORK=1). An engine without
patch 0017 (its policy schema has no `install_hash`) is skipped too, as a development package of an older engine is,
and fails in a build of this tree (NULAVIO_BUILT_FROM_TREE=1).
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

import harness

UBLOCK = "uBlock0@raymondhill.net"
PRIVACY = 'ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioPrivacy.sys.mjs").NulavioPrivacy'
FAILURES = 'ChromeUtils.importESModule("resource://gre/modules/PoliciesHelpers.sys.mjs").PolicyFailures'

STATE = (
    'const {AddonManager} = ChromeUtils.importESModule("resource://gre/modules/AddonManager.sys.mjs");'
    "const addon = await AddonManager.getAddonByID(args[0]);"
    "return {"
    "  installed: Boolean(addon), active: Boolean(addon?.isActive), version: addon?.version ?? null,"
    f"  failures: {FAILURES}.getAll().ExtensionSettings ?? [],"
    f"  shell: {PRIVACY}.filter().installed,"
    "};"
)


def chrome_async(m, body: str, args=()):
    script = (
        "const done = arguments[arguments.length - 1]; const args = Array.from(arguments).slice(0, -1);"
        "(async () => {" + body + "})().then(v => done({ok: v ?? null}), e => done({error: String(e)}));"
    )
    m.set_context("chrome")
    try:
        result = m.execute_async(script, list(args))
    finally:
        m.set_context("content")
    if "error" in result:
        raise AssertionError(result["error"])
    return result["ok"]


def other_hash(value: str) -> str:
    """The same form with another digest: the last hex digit changed."""
    last = value[-1]
    return value[:-1] + ("0" if last != "0" else "1")


def no_network(message: str):
    if os.environ.get("NULAVIO_REQUIRE_NETWORK") == "1":
        raise AssertionError(message)
    raise unittest.SkipTest(message)


@unittest.skipUnless(harness.nulavio_engine(), "the policy and engine patch 0017 come with the Nulavio build (NULAVIO_ENGINE)")
class ContentFilterPinTest(unittest.TestCase):
    def setUp(self):
        self.session = harness.GeckoProfileSession(name="Pessoal")
        self.addCleanup(self.session.cleanup)
        install = Path(self.session.engine.path).resolve().parent
        tmp = Path(tempfile.mkdtemp(prefix="nulavio-filter-pin-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        copy = tmp / "app"
        subprocess.run(["cp", "-a", "--reflink=auto", str(install), str(copy)], check=True, timeout=300)
        self.policies_file = copy / "distribution" / "policies.json"
        self.shipped = json.loads(self.policies_file.read_text(encoding="utf-8"))
        # Engine patch 0017 adds install_hash to the engine's policy schema. A development package (an older engine with
        # this tree's Shell and policy) lacks it and skips; a build of this tree must have it (NULAVIO_BUILT_FROM_TREE=1).
        with zipfile.ZipFile(copy / "browser" / "omni.ja") as omni:
            patched = b'"install_hash"' in omni.read("modules/policies/policies-schema.json")
        if not patched:
            if harness.built_from_this_tree():
                self.fail("the engine's policy schema has no install_hash: engine patch 0017 is missing from this build")
            self.skipTest("this engine predates engine patch 0017 (its policy schema has no install_hash)")
        self.session.engine = dataclasses.replace(self.session.engine, path=copy / Path(self.session.engine.path).name)

    def write_policy(self, **entry) -> dict:
        """The copy's policy with uBlock Origin's entry changed by `entry`."""
        data = json.loads(json.dumps(self.shipped))
        ublock = data["policies"]["ExtensionSettings"][UBLOCK]
        self.assertTrue(ublock["install_hash"].startswith("sha256:"), "the build's policy carries the lock's hash")
        ublock.update(entry)
        self.policies_file.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return ublock

    def state(self, m) -> dict:
        return chrome_async(m, STATE, [UBLOCK])

    def wait_for_failure_or_install(self, m) -> dict:
        """The state once the policy's install ended: a failure recorded, or the add-on installed."""
        harness.wait_until(lambda: (lambda s: s["failures"] or s["installed"])(self.state(m)), timeout=120, interval=1.0)
        return self.state(m)

    def test_01_a_file_other_than_the_pinned_one_is_not_installed(self):
        ublock = self.shipped["policies"]["ExtensionSettings"][UBLOCK]
        self.write_policy(install_hash=other_hash(ublock["install_hash"]))
        m = self.session.start()
        state = self.wait_for_failure_or_install(m)
        # An engine that does not pass install_hash to the install (no patch 0017) installs the file: that fails here,
        # it is not a skip.
        self.assertFalse(state["installed"], f"a file that is not the lock's was installed: {state}")
        failures = state["failures"]
        if not any("ERROR_INCORRECT_HASH" in message for message in failures):
            no_network(f"the policy's download did not complete in two minutes (no network?): {failures}")
        state = self.state(m)
        self.assertFalse(state["installed"], "a file that is not the lock's must not be installed")
        self.assertFalse(state["shell"], "the Shell must report no filter (the new tab's filterMissing line)")
        self.assertTrue(any(ublock["install_url"] in message for message in failures), failures)

    def test_02_an_installed_ublock_stays_when_the_pin_stops_matching(self):
        m = self.session.start()  # the copy still has the build's own policy
        if not harness.wait_until(lambda: self.state(m)["active"], timeout=120, interval=1.0):
            no_network("uBlock Origin was not installed by the policy in two minutes (no network?)")
        installed = self.state(m)["version"]
        ublock = self.shipped["policies"]["ExtensionSettings"][UBLOCK]
        # Another address makes the policy download again, as it does at every start for an updated uBlock Origin;
        # the hash it is given no longer matches the file served there.
        moved = ublock["install_url"] + "?nulavio-pin-test=1"
        self.write_policy(install_url=moved, install_hash=other_hash(ublock["install_hash"]))
        m = self.session.restart()
        # The first start downloaded the file, so the network is there: a download that is not refused for its hash
        # fails, it is not a skip.
        harness.wait_until(lambda: self.state(m)["failures"], timeout=120, interval=1.0)
        failures = self.state(m)["failures"]
        self.assertTrue(any("ERROR_INCORRECT_HASH" in message for message in failures), failures)
        state = self.state(m)
        self.assertTrue(state["active"], "the installed uBlock Origin must stay installed and on")
        self.assertEqual(state["version"], installed)


if __name__ == "__main__":
    unittest.main()
