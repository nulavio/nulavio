"""kms_setup.sh --check against a stand-in AWS CLI (#1575).

The check runs before a release run, so that a missing OIDC provider, a role whose trust or permission is not the
reviewed file in ci/aws/, or a key that cannot sign is found then, and not at the release's sign job. It must only
read: the stand-in records every call, and any call that is not a get or a describe fails the test.
"""

import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import base64
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "release"))
import apk_sign  # noqa: E402
import openpgp_sign  # noqa: E402

SETUP = ROOT / "scripts" / "release" / "kms_setup.sh"
ACCOUNT = "123456789012"
ROLE = "nulavio-release-signing"
KEYS = {
    "alias/nulavio-release": f"arn:aws:kms:us-east-1:{ACCOUNT}:key/1111aaaa-0000-0000-0000-000000000001",
    "alias/nulavio-companion": f"arn:aws:kms:us-east-1:{ACCOUNT}:key/2222bbbb-0000-0000-0000-000000000002",
}
READ_ONLY = {
    ("sts", "get-caller-identity"),
    ("iam", "get-open-id-connect-provider"),
    ("iam", "get-role"),
    ("iam", "get-role-policy"),
    ("iam", "list-role-policies"),
    ("iam", "list-attached-role-policies"),
    ("kms", "describe-key"),
    ("kms", "get-key-policy"),
    ("kms", "get-public-key"),
    ("variable", "list"),  # gh: the release environment's variables
}

# The stand-in answers the calls kms_setup.sh --check makes from a state file, the way the AWS CLI does with those
# --query and --output options, and fails as the CLI does (exit 254, a message on stderr) for what is missing.
STAND_IN = r"""
import json, os, sys
args = sys.argv[1:]
with open(os.environ["STAND_IN_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
state = json.load(open(os.environ["STAND_IN_STATE"], encoding="utf-8"))
def opt(name):
    return args[args.index(name) + 1]
def asked(query, output):
    # The answers below are what the real CLI prints for exactly this query and output.
    assert (opt("--query"), opt("--output")) == (query, output), args
def missing(what):
    sys.stderr.write(f"An error occurred (NoSuchEntity): {what} not found\n")
    sys.exit(254)
service, op = args[0], args[1]
if (service, op) == ("sts", "get-caller-identity"):
    print(state["account"])
elif (service, op) == ("iam", "get-open-id-connect-provider"):
    provider = state["providers"].get(opt("--open-id-connect-provider-arn"))
    if provider is None:
        missing("OpenIDConnect provider")
    asked("contains(ClientIDList, 'sts.amazonaws.com')", "text")
    print("True" if "sts.amazonaws.com" in provider["ClientIDList"] else "False")
elif (service, op) == ("iam", "get-role"):
    role = state["roles"].get(opt("--role-name"))
    if role is None:
        missing("Role")
    if opt("--query") == "Role.PermissionsBoundary.PermissionsBoundaryArn":
        asked("Role.PermissionsBoundary.PermissionsBoundaryArn", "text")
        print(role.get("boundary", "None"))  # the CLI prints None for a missing field in text output
    else:
        asked("Role.AssumeRolePolicyDocument", "json")
        print(json.dumps(role["trust"]))
elif (service, op) == ("iam", "get-role-policy"):
    role = state["roles"].get(opt("--role-name"))
    if role is None or opt("--policy-name") not in role["policies"]:
        missing("Role policy")
    asked("PolicyDocument", "json")
    print(json.dumps(role["policies"][opt("--policy-name")]))
elif (service, op) == ("iam", "list-role-policies"):
    asked("PolicyNames", "text")
    print("\t".join(state["roles"][opt("--role-name")]["policies"]))
elif (service, op) == ("iam", "list-attached-role-policies"):
    asked("AttachedPolicies[].PolicyArn", "text")
    print("\t".join(state["roles"][opt("--role-name")].get("attached", [])))
elif (service, op) == ("kms", "describe-key"):
    key = state["keys"].get(opt("--key-id"))
    if key is None:
        sys.stderr.write("An error occurred (NotFoundException): Alias not found\n")
        sys.exit(254)
    asked("[KeyMetadata.Arn, KeyMetadata.KeySpec, KeyMetadata.KeyUsage, KeyMetadata.Origin, KeyMetadata.KeyState]", "text")
    print("\t".join([key["arn"], key["spec"], key["usage"], key["origin"], key["state"]]))
elif (service, op) == ("variable", "list"):
    assert args[2:] == ["--env", "release", "-R", "nulavio/nulavio", "--json", "name,value"], args
    if state["variables"] is None:
        sys.stderr.write("HTTP 404: Not Found\n")
        sys.exit(1)
    print(json.dumps([{"name": k, "value": v} for k, v in state["variables"].items()]))
elif (service, op) == ("kms", "get-public-key"):
    key = next(k for k in state["keys"].values() if k["arn"] == opt("--key-id"))
    asked("PublicKey", "text")
    print(key["public"])
elif (service, op) == ("kms", "get-key-policy"):
    key = next(k for k in state["keys"].values() if k["arn"] == opt("--key-id"))
    assert opt("--policy-name") == "default", args
    asked("Policy", "text")
    print(key["policy"])
else:
    sys.stderr.write(f"stand-in: no answer for {args}\n")
    sys.exit(255)
"""


def render(name, **values):
    text = (ROOT / "ci" / "aws" / name).read_text(encoding="utf-8")
    for key, value in {"__ACCOUNT__": ACCOUNT, "__ROLE__": ROLE, **values}.items():
        text = text.replace(key, value)
    return text


def published_spki(alias):
    """The base64 SubjectPublicKeyInfo KMS gives for a key holding the published key material."""
    if alias == "alias/nulavio-release":
        key = openpgp_sign.primary_key((ROOT / "site" / "keys" / "nulavio-packages.asc").read_bytes())
        spki = apk_sign.rsa_spki(key.modulus, key.exponent)
    else:
        spki = apk_sign.certificate_key((ROOT / "site" / "keys" / "nulavio-companion.der").read_bytes())[0]
    return base64.b64encode(spki).decode("ascii")


def ready_state():
    """An account set up as kms_setup.sh leaves it."""
    role_policy = render(
        "release-signing-role-policy.json",
        __KEY_ARN__=KEYS["alias/nulavio-release"],
        __COMPANION_KEY_ARN__=KEYS["alias/nulavio-companion"],
    )
    return {
        "account": ACCOUNT,
        "providers": {
            f"arn:aws:iam::{ACCOUNT}:oidc-provider/token.actions.githubusercontent.com": {"ClientIDList": ["sts.amazonaws.com"]}
        },
        "roles": {
            ROLE: {
                "trust": json.loads(render("release-signing-trust.json")),
                "policies": {"sign-with-release-key": json.loads(role_policy)},
            }
        },
        "variables": {
            "NULAVIO_KMS_KEY_ARN": KEYS["alias/nulavio-release"],
            "NULAVIO_SIGNING_ROLE_ARN": f"arn:aws:iam::{ACCOUNT}:role/{ROLE}",
            "NULAVIO_AWS_REGION": "us-east-1",
        },
        "keys": {
            alias: {
                "arn": arn,
                "spec": "RSA_4096",
                "usage": "SIGN_VERIFY",
                "origin": "EXTERNAL",
                "state": "Enabled",
                "public": published_spki(alias),
                # KMS returns the policy as it was given; key order and spacing do not matter to the check.
                "policy": json.dumps(json.loads(render("release-key-policy.json")), indent=None),
            }
            for alias, arn in KEYS.items()
        },
    }


class KmsSetupCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        stand_in = bin_dir / "stand_in.py"
        stand_in.write_text(STAND_IN, encoding="utf-8")
        aws = bin_dir / "aws"
        aws.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{stand_in}" "$@"\n', encoding="utf-8")
        aws.chmod(aws.stat().st_mode | stat.S_IXUSR)
        gh = bin_dir / "gh"
        gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{stand_in}" "$@"\n', encoding="utf-8")
        gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
        self.log = self.tmp / "calls.jsonl"
        self.state_file = self.tmp / "state.json"
        self.env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(self.tmp),
            "TMPDIR": str(self.tmp),
            "AWS_PROFILE": "stand-in",
            "AWS_REGION": "us-east-1",
            "STAND_IN_LOG": str(self.log),
            "STAND_IN_STATE": str(self.state_file),
        }

    def check(self, state, *args):
        self.state_file.write_text(json.dumps(state), encoding="utf-8")
        self.log.write_text("", encoding="utf-8")
        run = subprocess.run(
            ["bash", str(SETUP), *(args or ("--check",))], env=self.env, capture_output=True, text=True, timeout=60
        )
        calls = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        for call in calls:
            self.assertIn((call[0], call[1]), READ_ONLY, f"--check made a call that is not a read: {call}")
        return run, calls

    def assert_refused(self, state, *said):
        run, _ = self.check(state)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertNotIn("ready to sign", run.stdout)
        for words in said:
            self.assertIn(words, run.stderr)

    def test_an_account_set_up_by_the_script_is_ready(self):
        run, calls = self.check(ready_state())
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("is ready to sign", run.stdout)
        self.assertEqual(run.stderr, "")
        # Every part was read: the provider, the role's trust and permission, and both keys with their policies.
        self.assertEqual(
            sorted({(c[0], c[1]) for c in calls}),
            sorted(READ_ONLY),
        )

    def test_a_missing_oidc_provider_is_named(self):
        # #1521: the provider was removed between releases, and the sign job failed twice before it was found.
        state = ready_state()
        state["providers"] = {}
        self.assert_refused(state, "GitHub's OIDC provider is missing in account 123456789012")

    def test_a_provider_without_the_sts_audience_is_named(self):
        state = ready_state()
        next(iter(state["providers"].values()))["ClientIDList"] = ["sigstore"]
        self.assert_refused(state, "does not accept the audience sts.amazonaws.com")

    def test_a_wider_trust_is_named(self):
        # #326: a subject left in the account that the reviewed file does not have.
        state = ready_state()
        subjects = state["roles"][ROLE]["trust"]["Statement"][0]["Condition"]["StringEquals"][
            "token.actions.githubusercontent.com:sub"
        ]
        subjects.append("repo:nulavio@355057103/nulavio@1433296085:ref:refs/heads/main")
        self.assert_refused(state, "trust policy is not ci/aws/release-signing-trust.json")

    def test_a_missing_role_is_named(self):
        state = ready_state()
        state["roles"] = {}
        self.assert_refused(state, f"role {ROLE} is missing")

    def test_a_wider_permission_is_named(self):
        state = ready_state()
        state["roles"][ROLE]["policies"]["sign-with-release-key"]["Statement"][0]["Resource"].append("*")
        self.assert_refused(state, "permission sign-with-release-key is not ci/aws/release-signing-role-policy.json")

    def test_a_key_that_cannot_sign_is_named(self):
        state = ready_state()
        state["keys"]["alias/nulavio-release"]["state"] = "PendingImport"
        state["keys"]["alias/nulavio-companion"]["origin"] = "AWS_KMS"
        self.assert_refused(
            state,
            "key alias/nulavio-release is PendingImport, not Enabled",
            "key alias/nulavio-companion is RSA_4096 SIGN_VERIFY AWS_KMS, not an RSA_4096 SIGN_VERIFY key",
        )

    def test_another_key_policy_is_named(self):
        state = ready_state()
        policy = json.loads(state["keys"]["alias/nulavio-companion"]["policy"])
        policy["Statement"] = policy["Statement"][:2]  # without the two Deny statements
        state["keys"]["alias/nulavio-companion"]["policy"] = json.dumps(policy)
        self.assert_refused(state, "key alias/nulavio-companion's key policy is not ci/aws/release-key-policy.json")

    def test_a_missing_key_is_named(self):
        state = ready_state()
        del state["keys"]["alias/nulavio-companion"]
        self.assert_refused(state, "key alias/nulavio-companion is missing")

    def test_any_other_policy_on_the_role_is_named(self):
        state = ready_state()
        state["roles"][ROLE]["policies"]["more"] = {"Version": "2012-10-17", "Statement": []}
        state["roles"][ROLE]["attached"] = ["arn:aws:iam::aws:policy/AdministratorAccess"]
        self.assert_refused(
            state,
            "inline policies are 'sign-with-release-key more', not only sign-with-release-key",
            "has attached policies: arn:aws:iam::aws:policy/AdministratorAccess",
        )

    def test_a_permissions_boundary_is_named(self):
        state = ready_state()
        state["roles"][ROLE]["boundary"] = f"arn:aws:iam::{ACCOUNT}:policy/deny-sign"
        self.assert_refused(state, f"role {ROLE} has a permissions boundary: arn:aws:iam::{ACCOUNT}:policy/deny-sign")

    def test_a_missing_permission_is_named_beside_a_missing_key(self):
        state = ready_state()
        del state["keys"]["alias/nulavio-release"]
        state["roles"][ROLE]["policies"] = {}
        self.assert_refused(
            state, "key alias/nulavio-release is missing", "permission sign-with-release-key is missing", "2 problem(s)"
        )

    def test_a_key_made_again_behind_the_alias_is_named_in_the_environment(self):
        # The release workflow signs with the ARN in the environment's variable, not with the alias.
        state = ready_state()
        state["variables"]["NULAVIO_KMS_KEY_ARN"] = f"arn:aws:kms:us-east-1:{ACCOUNT}:key/0000old0-0000-0000-0000-000000000000"
        del state["variables"]["NULAVIO_AWS_REGION"]
        self.assert_refused(
            state,
            f"the release environment's NULAVIO_KMS_KEY_ARN is 'arn:aws:kms:us-east-1:{ACCOUNT}:key/0000old0",
            "the release environment's NULAVIO_AWS_REGION is None, not 'us-east-1'",
        )

    def test_a_value_with_a_trailing_newline_is_named(self):
        # The workflow would pass the newline on with the ARN; a shell comparison would strip it.
        state = ready_state()
        state["variables"]["NULAVIO_KMS_KEY_ARN"] += "\n"
        self.assert_refused(state, f"NULAVIO_KMS_KEY_ARN is '{KEYS['alias/nulavio-release']}\\n', not")

    def test_a_key_with_other_key_material_is_named(self):
        # openpgp_sign.py and apk_sign.py refuse such a key at signing; the check names it before the run.
        state = ready_state()
        release, companion = state["keys"]["alias/nulavio-release"], state["keys"]["alias/nulavio-companion"]
        release["public"], companion["public"] = companion["public"], release["public"]
        self.assert_refused(
            state,
            "key alias/nulavio-release's public key is not the one in site/keys/nulavio-packages.asc",
            "key alias/nulavio-companion's public key is not the one in site/keys/nulavio-companion.der",
        )

    def test_unreadable_environment_variables_are_named(self):
        state = ready_state()
        state["variables"] = None
        self.assert_refused(state, "the release environment's variables of nulavio/nulavio cannot be read with gh")

    def test_every_problem_is_named_in_one_run(self):
        state = ready_state()
        state["providers"] = {}
        state["keys"]["alias/nulavio-release"]["state"] = "Disabled"
        self.assert_refused(state, "OIDC provider is missing", "is Disabled, not Enabled", "2 problem(s)")

    def test_another_argument_is_refused_before_any_call(self):
        for args in (("--chek",), ("--check", "--check"), ("check",)):
            with self.subTest(args=args):
                run, calls = self.check(ready_state(), *args)
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertIn("usage: kms_setup.sh [--check]", run.stderr)
                self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
